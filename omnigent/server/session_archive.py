"""Monthly cold-pack writer, manifest reader, identity guard, and restore engine.

Each expired archived session tree is written as an immutable zstd-compressed
JSONL generation under ``<archive_dir>/w<workspace_id>/<YYYY-MM>/`` with a
per-month ``manifest.jsonl`` ledger. Verification before deletion uses
in-process counters and durability ordering (fsync pack -> rename -> fsync dir
-> append & fsync manifest ``packed``) without a read-back decompress pass.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Literal, cast

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

import zstandard
from sqlalchemy import (
    LargeBinary,
    MetaData,
    Table,
    and_,
    delete,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.types import JSON as SQLAlchemyJSON

from omnigent.db.account_authority import account_registration
from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.compression import CompressedText
from omnigent.db.db_models import (
    SqlAgent,
    SqlConversation,
    SqlConversationLabel,
    SqlPreference,
    SqlProject,
    SqlSessionSearchIndex,
    SqlUser,
    Uuid16,
    uuid_to_bytes,
    workspace_scope,
)
from omnigent.db.envelope import EnvelopedJSON
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import (
    _build_alembic_config,
    insert_fts_bulk,
    make_named_managed_session_maker,
    now_epoch,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.session_archive_tables import (
    PACKED_TABLE_ORDER,
    SESSION_TABLES,
    compute_digests_from_table_rows,
    table_for_name,
    table_match_predicate,
)
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.version import VERSION

_logger = logging.getLogger(__name__)

PACK_FORMAT = "omnigent.cold-tree/1"
MARKER_FILENAME = ".omnigent-cold-archive"
MANIFEST_FILENAME = "manifest.jsonl"
MIN_FREE_BYTES = 1024**3  # 1 GiB

_PREF_USER_ID = "__session_archive__"
_PREF_ARCHIVE_ID_KEY = "archive_id"
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")

ArchiveStatus = Literal["ready", "blocked"]
ManifestEventKind = Literal["packed", "deleted", "interrupted", "restored"]


class ColdArchiveError(RuntimeError):
    """Base error for cold-archive pack/manifest failures."""


class ColdArchiveVerificationError(ColdArchiveError):
    """Raised when in-process pack counters or checksum checks fail."""


@dataclass(frozen=True)
class ArchiveState:
    """Readiness of the configured cold-archive folder and database."""

    status: ArchiveStatus
    reason: str | None = None
    detail: str | None = None
    archive_id: str | None = None
    free_bytes: int | None = None
    can_initialize: bool = False


@dataclass(frozen=True)
class MemberFence:
    """Per-member snapshot checked before deleting each session."""

    id: str
    next_position: int | None
    archive_revision: int


@dataclass
class TreeRows:
    """Single-transaction extraction of one session tree and its blobs."""

    workspace_id: int
    root_id: str
    title: str
    members: list[MemberFence]
    last_activity: int
    archived_at: int
    alembic_revision: str
    table_rows: dict[str, list[dict[str, Any]]]
    blobs: list[tuple[str, bytes | None]]  # (blob_key, raw_bytes_or_None_if_missing)
    expected_table_counts: dict[str, int] = field(default_factory=dict)
    member_owned_digests: dict[str, str] = field(default_factory=dict)
    packed_row_hashes: frozenset[str] = field(default_factory=frozenset)
    member_index_snapshots: dict[str, Any] = field(default_factory=dict)
    grant_registrations: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PackRecord:
    """Immutable generation recorded in a month manifest."""

    workspace_id: int
    root_id: str
    month: str
    generation: str
    path: Path
    sha256: str
    size_bytes: int
    title: str
    member_ids: tuple[str, ...]
    member_fences: dict[str, tuple[int | None, int]]
    last_activity: int
    archived_at: int
    packed_at: int
    alembic_revision: str
    table_counts: dict[str, int]
    blob_count: int
    missing_blob_count: int
    status: ManifestEventKind = "packed"
    deleted_member_ids: tuple[str, ...] = ()
    surviving_member_ids: tuple[str, ...] = ()
    member_owned_digests: dict[str, str] = field(default_factory=dict)
    packed_row_hashes: frozenset[str] = field(default_factory=frozenset)
    member_index_snapshots: dict[str, Any] = field(default_factory=dict)
    grant_registrations: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MonthSummary:
    """Cold-archive summary for one workspace month."""

    month: str
    tree_count: int
    session_count: int
    size_bytes: int
    restorable_tree_count: int
    restored_tree_count: int


@dataclass(frozen=True)
class ColdTreeSummary:
    """Cold-archive entry for one session tree in a month."""

    root_id: str
    title: str
    month: str
    member_count: int
    last_activity: int
    archived_at: int
    packed_at: int
    size_bytes: int
    status: str
    generations_count: int
    missing_blob_count: int
    live_member_count: int = 0


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of restoring a cold session tree."""

    workspace_id: int
    root_id: str
    inserted: list[str] = field(default_factory=list)
    skipped_live: list[str] = field(default_factory=list)
    missing_blobs: list[str] = field(default_factory=list)
    generations_used: list[str] = field(default_factory=list)
    upgraded_from_revision: str | None = None


def day_cutoff_epoch(days: int, *, now: int | None = None) -> int:
    """Return rolling UTC epoch ``now - days * 86400``."""
    if days < 0:
        raise ValueError("days must be non-negative")
    ts = now_epoch() if now is None else now
    return ts - days * 86400


def month_key_for_epoch(epoch: int) -> str:
    """Format an epoch timestamp as its UTC ``YYYY-MM`` month key."""
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m")


def normalize_root_id(root_id: str) -> str:
    """Normalize a session id to 32-char lowercase hex, rejecting unsafe strings."""
    try:
        normalized = uuid_to_bytes(root_id).hex()
    except ValueError as exc:
        raise OmnigentError(
            f"Invalid session id: {root_id!r}", code=ErrorCode.INVALID_INPUT
        ) from exc
    if not _HEX32_RE.fullmatch(normalized):
        raise OmnigentError(f"Invalid session id: {root_id!r}", code=ErrorCode.INVALID_INPUT)
    return normalized


def validate_month_key(month: str) -> str:
    """Validate a ``YYYY-MM`` month key against path traversal."""
    if not _MONTH_RE.fullmatch(month):
        raise OmnigentError(f"Invalid month format: {month!r}", code=ErrorCode.INVALID_INPUT)
    return month


def _open_nofollow(path: Path, flags: int, mode: int = 0o600) -> int:
    """Open *path* refusing symlinks on POSIX (``O_NOFOLLOW``)."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if path.is_symlink():
        raise ColdArchiveError(f"Refusing symlink inside cold archive: {path}")
    return os.open(str(path), flags | nofollow, mode)


def _fsync_file(path: Path) -> None:
    """Flush file data and metadata to disk without following symlinks."""
    fd = _open_nofollow(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    """Flush directory metadata to disk, propagating I/O failures on POSIX."""
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_durable_dir(root: Path, target: Path) -> None:
    """Create every missing directory from *root* down to *target* and fsync each parent."""
    rel = target.relative_to(root)
    current = root
    for part in rel.parts:
        parent = current
        current = current / part
        if current.is_symlink():
            raise ColdArchiveError(f"Refusing to traverse symlink inside cold archive: {current}")
        if not current.exists():
            try:
                current.mkdir()
            except FileExistsError as exc:
                if current.is_symlink() or not current.is_dir():
                    raise ColdArchiveError(
                        f"Archive path is not a regular directory: {current}"
                    ) from exc
            else:
                _fsync_dir(current)
                _fsync_dir(parent)
        elif not current.is_dir():
            raise ColdArchiveError(f"Archive path is not a directory: {current}")


def _encode_value(value: Any) -> Any:
    """Encode a Python column value for JSONL serialization."""
    if value is None:
        return None
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return {"$b": bytes(value).hex()}
    return value


def _decode_value(value: Any, *, is_binary: bool) -> Any:
    """Decode a JSONL column value back to its Python type."""
    if value is None:
        return None
    if (
        is_binary
        and isinstance(value, dict)
        and len(value) == 1
        and "$b" in value
        and isinstance(value["$b"], str)
    ):
        return bytes.fromhex(value["$b"])
    return value


def _column_is_binary(column: Any) -> bool:
    """Whether a SQLAlchemy column accepts raw ``bytes`` from ``{"$b": hex}``."""
    col_type = column.type
    if isinstance(col_type, (CompressedText, EnvelopedJSON, Uuid16)):
        return False
    return isinstance(col_type, (LargeBinary, BoundedBinary))


def _encode_row(table: Table, row_mapping: Any) -> dict[str, Any]:
    """Serialize one SQLAlchemy row mapping into a JSON-safe dict."""
    encoded: dict[str, Any] = {}
    for col in table.columns:
        encoded[col.name] = _encode_value(row_mapping[col.name])
    return encoded


def _decode_row_for_live_table(table: Table, raw_row: dict[str, Any]) -> dict[str, Any]:
    """Convert a JSONL row dict into values ready for a live SQLAlchemy ``Table``."""
    decoded: dict[str, Any] = {}
    for col in table.columns:
        if col.name in raw_row:
            decoded[col.name] = _decode_value(raw_row[col.name], is_binary=_column_is_binary(col))
    return decoded


class _HashingWriter(io.RawIOBase):
    """File wrapper computing SHA-256 and byte count while writing compressed bytes."""

    def __init__(self, wrapped: Any) -> None:
        self._wrapped = wrapped
        self._hasher = hashlib.sha256()
        self.bytes_written = 0

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        view = memoryview(b)
        written = self._wrapped.write(view)
        if written is None:
            written = len(view)
        chunk = view[:written]
        self._hasher.update(chunk)
        self.bytes_written += written
        return written

    def flush(self) -> None:
        self._wrapped.flush()

    @property
    def sha256(self) -> str:
        return self._hasher.hexdigest()


def _sha256_file(path: Path) -> str:
    """Stream-hash *path* and return its lowercase SHA-256 hex digest."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(256 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def _current_alembic_revision(engine: Engine) -> str:
    """Return the database's current Alembic revision (falling back to script head)."""
    with engine.connect() as conn:
        try:
            row = conn.execute(text("SELECT version_num FROM alembic_version")).first()
            if row is not None and isinstance(row[0], str) and row[0]:
                return row[0]
        except SQLAlchemyError:
            pass
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_build_alembic_config("sqlite:///:memory:"))
    heads = script.get_heads()
    if len(heads) != 1:
        raise ColdArchiveError(f"Expected single Alembic head, found {heads!r}")
    return heads[0]


def _revision_relationship(
    pack_rev: str, current_rev: str
) -> Literal["same", "older", "unsupported"]:
    """Compare *pack_rev* against *current_rev* along the Alembic script graph."""
    if pack_rev == current_rev:
        return "same"
    from alembic.script import ScriptDirectory
    from alembic.util.exc import CommandError

    script = ScriptDirectory.from_config(_build_alembic_config("sqlite:///:memory:"))
    try:
        ancestors = {rev.revision for rev in script.iterate_revisions(current_rev, "base")}
    except (CommandError, KeyError, ValueError):
        return "unsupported"
    return "older" if pack_rev in ancestors else "unsupported"


def _upgrade_rows_via_scratch_sqlite(
    pack_rev: str,
    current_rev: str,
    raw_table_rows: dict[str, list[dict[str, Any]]],
    *,
    scratch_parent: Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Upgrade packed rows from an older Alembic revision to *current_rev* via scratch SQLite."""
    from alembic import command
    from sqlalchemy import create_engine

    if scratch_parent is not None:
        scratch_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(scratch_parent) if scratch_parent else None) as tmp:
        scratch_db = Path(tmp) / "scratch.db"
        scratch_uri = f"sqlite:///{scratch_db}"
        cfg = _build_alembic_config(scratch_uri)
        command.upgrade(cfg, pack_rev)

        scratch_engine = create_engine(scratch_uri)
        try:
            reflected = MetaData()
            reflected.reflect(bind=scratch_engine)
            dialect = scratch_engine.dialect

            with scratch_engine.begin() as conn:
                for table_name, rows in raw_table_rows.items():
                    if not rows or table_name not in reflected.tables:
                        continue
                    ref_table = reflected.tables[table_name]
                    live_table = (
                        table_for_name(table_name) if table_name in SESSION_TABLES else None
                    )
                    for raw_row in rows:
                        insert_values: dict[str, Any] = {}
                        for col in ref_table.columns:
                            if col.name not in raw_row:
                                continue
                            val = raw_row[col.name]
                            live_col = (
                                live_table.c[col.name]
                                if live_table is not None and col.name in live_table.c
                                else None
                            )
                            if live_col is not None:
                                py_val = _decode_value(val, is_binary=_column_is_binary(live_col))
                                if py_val is None:
                                    insert_values[col.name] = None
                                elif isinstance(
                                    live_col.type,
                                    (Uuid16, CompressedText, EnvelopedJSON, BoundedBinary),
                                ):
                                    insert_values[col.name] = live_col.type.process_bind_param(
                                        py_val, dialect
                                    )
                                elif isinstance(col.type, SQLAlchemyJSON):
                                    # Reflected SQLite JSON columns apply json.dumps on bind.
                                    insert_values[col.name] = py_val
                                elif isinstance(live_col.type, SQLAlchemyJSON):
                                    insert_values[col.name] = json.dumps(py_val)
                                else:
                                    insert_values[col.name] = py_val
                            else:
                                # Column dropped or renamed before head.
                                if (
                                    isinstance(val, dict)
                                    and len(val) == 1
                                    and "$b" in val
                                    and isinstance(val["$b"], str)
                                ):
                                    insert_values[col.name] = bytes.fromhex(val["$b"])
                                elif isinstance(val, str) and isinstance(col.type, LargeBinary):
                                    # A retired table's uuid column packs as hex text.
                                    insert_values[col.name] = Uuid16().process_bind_param(
                                        val, dialect
                                    )
                                elif isinstance(col.type, SQLAlchemyJSON):
                                    insert_values[col.name] = val
                                elif isinstance(val, (dict, list)):
                                    insert_values[col.name] = json.dumps(val)
                                else:
                                    insert_values[col.name] = val
                        conn.execute(insert(ref_table).values(insert_values))

            command.upgrade(cfg, current_rev)

            upgraded: dict[str, list[dict[str, Any]]] = {}
            with scratch_engine.connect() as conn:
                for table_name in PACKED_TABLE_ORDER:
                    live_table = table_for_name(table_name)
                    result_rows = conn.execute(select(live_table)).mappings().all()
                    if result_rows:
                        upgraded[table_name] = [dict(r) for r in result_rows]
            return upgraded
        finally:
            scratch_engine.dispose()


def _parse_pack_file(
    path: Path, expected_sha256: str | None = None
) -> tuple[
    dict[str, Any], dict[str, list[dict[str, Any]]], dict[str, bytes | None], dict[str, Any]
]:
    """Verify checksums and read a ``.jsonl.zst`` pack into header, rows, blobs, trailer."""
    if not path.is_file():
        raise ColdArchiveError(f"Pack file missing: {path.name}")
    if expected_sha256 is not None:
        actual = _sha256_file(path)
        if actual != expected_sha256:
            raise ColdArchiveVerificationError(
                f"Pack checksum mismatch for {path.name}: expected {expected_sha256}, got {actual}"
            )
    dctx = zstandard.ZstdDecompressor()
    header: dict[str, Any] | None = None
    trailer: dict[str, Any] | None = None
    table_rows: dict[str, list[dict[str, Any]]] = {}
    blobs: dict[str, bytes | None] = {}
    try:
        with path.open("rb") as raw_fh, dctx.stream_reader(raw_fh) as zreader:
            text_stream = io.TextIOWrapper(zreader, encoding="utf-8")
            for line_no, raw_line in enumerate(text_stream, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                record = json.loads(line)
                if line_no == 1:
                    if not isinstance(record, dict) or record.get("format") != PACK_FORMAT:
                        fmt = record.get("format") if isinstance(record, dict) else None
                        raise ColdArchiveVerificationError(
                            f"Unsupported pack format in {path.name}: {fmt!r}"
                        )
                    header = record
                    continue
                if not isinstance(record, dict):
                    raise ColdArchiveVerificationError(f"Malformed record at line {line_no}")
                kind = record.get("t")
                if kind == "$trailer":
                    trailer = record
                elif kind == "$blob":
                    key = record.get("key")
                    if not isinstance(key, str) or not key:
                        raise ColdArchiveVerificationError(f"Malformed blob key at line {line_no}")
                    if record.get("missing") is True:
                        blobs.setdefault(key, None)
                    else:
                        b64 = record.get("b64")
                        if not isinstance(b64, str):
                            raise ColdArchiveVerificationError(
                                f"Malformed blob payload at line {line_no}"
                            )
                        blobs[key] = base64.b64decode(b64)
                elif isinstance(kind, str):
                    row = record.get("row")
                    if not isinstance(row, dict):
                        raise ColdArchiveVerificationError(f"Malformed row at line {line_no}")
                    table_rows.setdefault(kind, []).append(row)
                else:
                    raise ColdArchiveVerificationError(f"Unknown record kind at line {line_no}")
    except (zstandard.ZstdError, json.JSONDecodeError, ValueError, OSError) as exc:
        if isinstance(exc, ColdArchiveError):
            raise
        raise ColdArchiveVerificationError(f"Failed to read pack {path.name}: {exc}") from exc

    if header is None or trailer is None:
        raise ColdArchiveVerificationError(
            f"Truncated pack {path.name}: missing header or trailer"
        )
    expected_counts = trailer.get("table_counts", {})
    if isinstance(expected_counts, dict):
        for tname, expected in expected_counts.items():
            actual_count = len(table_rows.get(tname, ()))
            if actual_count != expected:
                raise ColdArchiveVerificationError(
                    f"Row count mismatch for {tname} in {path.name}: "
                    f"trailer={expected}, actual={actual_count}"
                )
    return header, table_rows, blobs, trailer


# Provenance the idle auto-archive stamps on the rows it retires. A cold restore
# of such a root is an unarchive, so the restore clears it and restarts the idle
# clock instead of re-archiving the restored session on the next sweep.
_AUTO_ARCHIVE_REASON_KEY = "omnigent.archive_reason"
_AUTO_ARCHIVE_ARCHIVED_BY_KEY = "omnigent.archived_by"
_AUTO_ARCHIVE_REASON = "idle_auto_archive"


class ColdArchive:
    """Manages the cold-archive directory, marker identity, packs, manifests, and restores."""

    def __init__(
        self,
        root: Path | None,
        store: SqlAlchemyConversationStore,
        *,
        artifact_store: ArtifactStore | None = None,
        min_free_bytes: int = MIN_FREE_BYTES,
        scratch_parent: Path | None = None,
        row_serializer: Callable[[Table, Any], dict[str, Any] | None] | None = None,
    ) -> None:
        self._root = root
        self._store = store
        self._artifact_store = artifact_store
        self._min_free_bytes = min_free_bytes
        self._scratch_parent = scratch_parent
        self._row_serializer = row_serializer or _encode_row
        self._session_maker = make_named_managed_session_maker(
            store.engine, query_name_prefix="omnigent.session_archive"
        )
        self._local_io_lock = threading.RLock()

    @property
    def root(self) -> Path | None:
        return self._root

    def _read_stored_archive_id(self) -> str | None:
        with self._session_maker("cold_archive_read_identity") as session:
            row = session.get(SqlPreference, (0, _PREF_USER_ID, _PREF_ARCHIVE_ID_KEY))
            if row is None or not row.value:
                return None
            return row.value.strip() or None

    def _write_stored_archive_id(self, archive_id: str) -> None:
        with workspace_scope(0), self._session_maker("cold_archive_write_identity") as session:
            upsert_preference_row(
                session,
                user_id=_PREF_USER_ID,
                key=_PREF_ARCHIVE_ID_KEY,
                value=archive_id,
            )

    def _read_marker_id(self) -> str | None:
        if self._root is None:
            return None
        marker = self._root / MARKER_FILENAME
        if marker.is_symlink() or not marker.is_file():
            return None
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        aid = payload.get("archive_id")
        return aid.strip() if isinstance(aid, str) and aid.strip() else None

    def verify_identity_for_read(self) -> str:
        """Verify archive folder identity matches the DB-pinned id for browse/restore.

        Deliberately independent of free space and writability so a read-only
        or full disk with matching identity can still be browsed and restored.
        """
        if self._store.is_split_conversation_db:
            raise OmnigentError(
                "Cold archive is not supported with a separate conversation database.",
                code=ErrorCode.CONFLICT,
            )
        if self._root is None:
            raise OmnigentError("Cold archive is not configured.", code=ErrorCode.NOT_FOUND)
        if not self._root.exists() or not self._root.is_dir():
            raise OmnigentError(
                "Configured archive directory does not exist.", code=ErrorCode.CONFLICT
            )
        stored_id = self._read_stored_archive_id()
        if stored_id is None:
            raise OmnigentError(
                "Archive folder has not been initialized yet.", code=ErrorCode.CONFLICT
            )
        marker_id = self._read_marker_id()
        if marker_id is None:
            raise OmnigentError(
                "Archive folder marker is missing; check that the expected disk is mounted.",
                code=ErrorCode.CONFLICT,
            )
        if marker_id != stored_id:
            raise OmnigentError(
                "Archive folder identity does not match the database; check the mounted disk.",
                code=ErrorCode.CONFLICT,
            )
        return stored_id

    def identity_matches_for_read(self) -> bool:
        """Return ``True`` when the configured archive folder matches the DB-pinned id."""
        try:
            self.verify_identity_for_read()
        except OmnigentError:
            return False
        return True

    @contextlib.contextmanager
    def _publish_lock(self) -> Iterator[None]:
        """Serialize generation publication and manifest appends across workers."""
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        lock_path = self._root / ".publish.lock"
        if lock_path.is_symlink():
            raise ColdArchiveError(f"Refusing symlink lock file: {lock_path}")
        if _fcntl is None:
            yield
            return
        fd = _open_nofollow(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def io_lock(self) -> Iterator[None]:
        """Serialize restore blob/DB writes against retention blob cleanup across workers."""
        with self._local_io_lock:
            if self._root is None or _fcntl is None:
                yield
                return
            lock_path = self._root / ".io.lock"
            if lock_path.is_symlink():
                raise ColdArchiveError(f"Refusing symlink lock file: {lock_path}")
            try:
                fd = _open_nofollow(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError:
                # Read-only archive mount: no writer can be active on the same disk.
                yield
                return
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _free_bytes_and_writable(self, path: Path) -> tuple[int | None, bool]:
        try:
            st = os.statvfs(path)
        except OSError:
            return None, False
        free = int(st.f_bavail) * int(st.f_frsize)
        rdonly_flag = getattr(os, "ST_RDONLY", 0)
        if rdonly_flag and (st.f_flag & rdonly_flag):
            return free, False
        if not os.access(path, os.W_OK | os.X_OK):
            return free, False
        return free, True

    def state(self) -> ArchiveState:
        """Evaluate whether the archive folder and database are ready for sweeps."""
        if self._store.is_split_conversation_db:
            return ArchiveState(
                status="blocked",
                reason="split_database",
                detail="Cold archiving is not supported with a separate conversation database.",
            )
        if self._root is None:
            return ArchiveState(
                status="blocked",
                reason="archive_dir_unset",
                detail="session_archive_dir is not set in server config.yaml.",
            )
        if not self._root.exists() or not self._root.is_dir():
            return ArchiveState(
                status="blocked",
                reason="archive_dir_missing",
                detail="Configured archive directory does not exist.",
            )
        free_bytes, writable = self._free_bytes_and_writable(self._root)
        if not writable:
            return ArchiveState(
                status="blocked",
                reason="archive_dir_unwritable",
                detail="Configured archive directory is not writable.",
                free_bytes=free_bytes,
            )
        if free_bytes is None or free_bytes < self._min_free_bytes:
            return ArchiveState(
                status="blocked",
                reason="insufficient_free_space",
                detail="Archive directory has less than 1 GiB free.",
                free_bytes=free_bytes,
            )
        marker_id = self._read_marker_id()
        stored_id = self._read_stored_archive_id()
        if stored_id is None:
            return ArchiveState(
                status="blocked",
                reason="not_initialized",
                detail="Archive folder has not been initialized yet.",
                archive_id=marker_id,
                free_bytes=free_bytes,
                can_initialize=True,
            )
        if marker_id is None:
            return ArchiveState(
                status="blocked",
                reason="marker_missing",
                detail=(
                    "Archive folder marker is missing; check that the expected disk is mounted."
                ),
                archive_id=stored_id,
                free_bytes=free_bytes,
                can_initialize=False,
            )
        if marker_id != stored_id:
            return ArchiveState(
                status="blocked",
                reason="archive_id_mismatch",
                detail=(
                    "Archive folder identity does not match the database; check the mounted disk."
                ),
                archive_id=stored_id,
                free_bytes=free_bytes,
                can_initialize=False,
            )
        return ArchiveState(
            status="ready",
            archive_id=stored_id,
            free_bytes=free_bytes,
            can_initialize=False,
        )

    def initialize(self) -> str:
        """Write ``.omnigent-cold-archive`` and pin its id in the database."""
        if self._store.is_split_conversation_db:
            raise OmnigentError(
                "Cold archiving is not supported with a separate conversation database.",
                code=ErrorCode.CONFLICT,
            )
        if self._root is None:
            raise OmnigentError(
                "session_archive_dir is not set in server config.yaml.",
                code=ErrorCode.INVALID_INPUT,
            )
        if not self._root.exists() or not self._root.is_dir():
            raise OmnigentError(
                "Configured archive directory does not exist.",
                code=ErrorCode.INVALID_INPUT,
            )
        free_bytes, writable = self._free_bytes_and_writable(self._root)
        if not writable:
            raise OmnigentError(
                "Configured archive directory is not writable.",
                code=ErrorCode.CONFLICT,
            )
        if free_bytes is None or free_bytes < self._min_free_bytes:
            raise OmnigentError(
                "Archive directory has less than 1 GiB free.",
                code=ErrorCode.CONFLICT,
            )
        marker_id = self._read_marker_id()
        stored_id = self._read_stored_archive_id()
        if stored_id is not None:
            if marker_id == stored_id:
                return stored_id
            raise OmnigentError(
                "Database is already pinned to a different cold archive identity; "
                "mount the matching folder instead of re-initializing.",
                code=ErrorCode.CONFLICT,
            )
        # If the folder already carries a valid marker (e.g. reconnecting a DB), adopt its id.
        archive_id = marker_id or uuid.uuid4().hex
        if marker_id is None:
            marker_path = self._root / MARKER_FILENAME
            payload = {
                "archive_id": archive_id,
                "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }
            fd, tmp_name = tempfile.mkstemp(dir=str(self._root), prefix=f".{MARKER_FILENAME}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, marker_path)
                _fsync_dir(self._root)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise OmnigentError(
                    f"Could not write archive marker: {exc}",
                    code=ErrorCode.CONFLICT,
                ) from exc
        self._write_stored_archive_id(archive_id)
        return archive_id

    def extract_tree_rows(
        self,
        workspace_id: int,
        root_id: str,
        member_ids: Sequence[str],
    ) -> TreeRows:
        """Read every packed table row for *member_ids* in one consistent snapshot plus blobs."""
        if not member_ids:
            raise ColdArchiveError("Cannot extract an empty session tree")
        norm_root = normalize_root_id(root_id)
        ordered_members = [normalize_root_id(sid) for sid in member_ids]
        table_rows: dict[str, list[dict[str, Any]]] = {}
        expected_table_counts: dict[str, int] = {}
        raw_rows_by_table: dict[str, list[dict[str, Any]]] = {}
        members: list[MemberFence] = []
        title = ""
        last_activity = 0
        archived_at = 0

        alembic_rev = _current_alembic_revision(self._store.engine)
        dialect_name = self._store.engine.dialect.name
        iso_level: str | None = None
        if dialect_name == "cockroachdb":
            iso_level = "SERIALIZABLE"
        elif dialect_name in ("postgresql", "mysql", "mariadb"):
            iso_level = "REPEATABLE READ"

        with self._session_maker("cold_archive_extract_tree") as session:
            if dialect_name == "sqlite":
                # pysqlite does not start a transaction on SELECT; begin explicitly so
                # all 30 table reads share one consistent snapshot.
                session.execute(text("BEGIN DEFERRED"))
            elif iso_level is not None:
                session.connection(execution_options={"isolation_level": iso_level})
            for table_name in PACKED_TABLE_ORDER:
                rule = SESSION_TABLES[table_name]
                table = table_for_name(table_name)
                predicate = table_match_predicate(table, rule, workspace_id, ordered_members)
                rows = session.execute(select(table).where(predicate)).mappings().all()
                if rows:
                    expected_table_counts[table_name] = len(rows)
                    raw_rows_by_table[table_name] = [dict(r) for r in rows]
                serialized: list[dict[str, Any]] = []
                for row in rows:
                    encoded = self._row_serializer(table, row)
                    if encoded is not None:
                        serialized.append(encoded)
                table_rows[table_name] = serialized

            conv_by_id = {
                normalize_root_id(str(row["id"])): row
                for row in raw_rows_by_table.get("conversations", ())
            }
            if set(conv_by_id.keys()) != set(ordered_members):
                raise ColdArchiveVerificationError(
                    f"Tree {norm_root} members changed during extraction"
                )
            for sid in ordered_members:
                crow = conv_by_id[sid]
                members.append(
                    MemberFence(
                        id=sid,
                        next_position=crow.get("next_position"),
                        archive_revision=int(crow.get("archive_revision") or 0),
                    )
                )
            root_row = conv_by_id[norm_root]
            title = str(root_row.get("title") or "")
            last_activity = max(int(row.get("updated_at") or 0) for row in conv_by_id.values())
            archived_at = int(root_row.get("archived_at") or last_activity)

            project_ids = sorted(
                {
                    normalize_root_id(str(row["project_id"]))
                    for row in raw_rows_by_table.get("omnigent_conversation_metadata", ())
                    if row.get("project_id")
                }
            )
            project_names: dict[str, str] = {}
            if project_ids:
                for pid, pname in session.execute(
                    select(SqlProject.id, SqlProject.name).where(
                        SqlProject.workspace_id == workspace_id,
                        SqlProject.id.in_(project_ids),
                    )
                ):
                    project_names[normalize_root_id(str(pid))] = str(pname)
            agent_ids = sorted(
                {
                    normalize_root_id(str(row["agent_id"]))
                    for row in raw_rows_by_table.get("conversations", ())
                    if row.get("agent_id")
                }
            )
            agent_names: dict[str, str] = {}
            if agent_ids:
                for aid, aname in session.execute(
                    select(SqlAgent.id, SqlAgent.name).where(
                        SqlAgent.workspace_id == workspace_id,
                        SqlAgent.id.in_(agent_ids),
                    )
                ):
                    agent_names[normalize_root_id(str(aid))] = str(aname)
            perm_uids = sorted(
                {
                    str(row.get("user_id"))
                    for row in raw_rows_by_table.get("session_permissions", ())
                    if row.get("user_id")
                }
            )
            grant_registrations: dict[str, str] = {}
            if perm_uids:
                for uid, created_at in session.execute(
                    select(SqlUser.id, SqlUser.created_at).where(
                        SqlUser.workspace_id == workspace_id,
                        SqlUser.id.in_(perm_uids),
                        SqlUser.created_at.is_not(None),
                    )
                ):
                    reg = account_registration(created_at)
                    if reg is not None:
                        grant_registrations[str(uid)] = reg

        from omnigent.stores.conversation_store.search_index import (
            build_member_index_snapshots_from_raw_rows,
        )

        member_index_snapshots = build_member_index_snapshots_from_raw_rows(
            workspace_id,
            raw_rows_by_table,
            ordered_members,
            archive_month=month_key_for_epoch(last_activity),
            packed_at=0,
            decode_batch=self._store._decode_item_data_batch,
            project_names=project_names,
            agent_names=agent_names,
        )

        member_owned_digests, packed_row_hashes = compute_digests_from_table_rows(
            raw_rows_by_table, ordered_members
        )

        # Read referenced blobs outside the DB transaction.
        disc_ev_keys = {
            str(row["full_artifact_key"])
            for row in raw_rows_by_table.get("discussion_evidence", ())
            if row.get("full_artifact_key") and row.get("artifact_state") == 2
        }
        disc_contrib_keys = {
            str(row["text_artifact_key"])
            for row in raw_rows_by_table.get("discussion_contributions", ())
            if row.get("text_artifact_key") and row.get("artifact_state") == 2
        }
        blob_keys = sorted(
            {
                str(row.get("blob_key") or row.get("id"))
                for row in raw_rows_by_table.get("files", ())
                if row.get("blob_key") or row.get("id")
            }
            | disc_ev_keys
            | disc_contrib_keys
        )
        blobs: list[tuple[str, bytes | None]] = []
        for key in blob_keys:
            if self._artifact_store is None:
                blobs.append((key, None))
                continue
            try:
                if not self._artifact_store.exists(key):
                    blobs.append((key, None))
                else:
                    blobs.append((key, self._artifact_store.get(key)))
            except (FileNotFoundError, KeyError):
                blobs.append((key, None))

        return TreeRows(
            workspace_id=workspace_id,
            root_id=norm_root,
            title=title,
            members=members,
            last_activity=last_activity,
            archived_at=archived_at,
            alembic_revision=alembic_rev,
            table_rows=table_rows,
            blobs=blobs,
            expected_table_counts=expected_table_counts,
            member_owned_digests=member_owned_digests,
            packed_row_hashes=packed_row_hashes,
            member_index_snapshots=member_index_snapshots,
            grant_registrations=grant_registrations,
        )

    def _safe_ws_dir(self, workspace_id: int) -> Path | None:
        if self._root is None:
            return None
        root_resolved = self._root.resolve()
        ws_dir = self._root / f"w{workspace_id}"
        if ws_dir.is_symlink() or not ws_dir.is_dir():
            return None
        ws_resolved = ws_dir.resolve()
        if not ws_resolved.is_relative_to(root_resolved):
            return None
        return ws_dir

    def _month_dir(self, workspace_id: int, month: str) -> Path:
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        validate_month_key(month)
        return self._root / f"w{workspace_id}" / month

    def _publish_generation_no_replace(
        self, month_dir: Path, tmp_path: Path, root_hex: str, packed_at: int
    ) -> Path:
        """Atomically publish *tmp_path* to an unused generation name without overwriting."""
        stamp = datetime.fromtimestamp(packed_at, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        candidates: list[Path] = [month_dir / f"{root_hex}-{stamp}.jsonl.zst"]
        candidates.extend(
            month_dir / f"{root_hex}-{stamp}-{suffix}.jsonl.zst" for suffix in range(1, 1000)
        )
        for candidate in candidates:
            try:
                os.link(tmp_path, candidate)
            except FileExistsError:
                continue
            else:
                os.unlink(tmp_path)
                return candidate
        for _ in range(16):
            fallback = month_dir / f"{root_hex}-{stamp}-{secrets.token_hex(6)}.jsonl.zst"
            try:
                os.link(tmp_path, fallback)
            except FileExistsError:
                continue
            else:
                os.unlink(tmp_path)
                return fallback
        raise ColdArchiveError(f"Could not allocate unique generation name for {root_hex}")

    def write_pack(
        self,
        workspace_id: int,
        rows: TreeRows,
        *,
        packed_at: int | None = None,
    ) -> PackRecord:
        """Stream one tree into an immutable ``.jsonl.zst`` pack and record ``packed``.

        Verifies in-process row, blob, and member counters before publishing
        without replace and fsyncing the manifest ``packed`` line. Raises on
        any I/O or verification mismatch without leaving a partial file or
        manifest line.
        """
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        now_ts = now_epoch() if packed_at is None else packed_at
        month = month_key_for_epoch(rows.last_activity)
        month_dir = self._month_dir(workspace_id, month)
        _ensure_durable_dir(self._root, month_dir)

        expected_table_counts = (
            dict(rows.expected_table_counts)
            if rows.expected_table_counts
            else {tname: len(trows) for tname, trows in rows.table_rows.items() if trows}
        )
        expected_member_ids = [m.id for m in rows.members]
        expected_blob_count = sum(1 for _k, data in rows.blobs if data is not None)
        expected_missing_blobs = sum(1 for _k, data in rows.blobs if data is None)
        archive_id = self._read_stored_archive_id()

        emitted_table_counts: dict[str, int] = {}
        emitted_member_ids: list[str] = []
        emitted_blob_count = 0
        emitted_missing_blobs = 0

        fd, tmp_name = tempfile.mkstemp(
            dir=str(month_dir), prefix=f".{rows.root_id}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as raw_file:
                hashing = _HashingWriter(raw_file)
                cctx = zstandard.ZstdCompressor(write_checksum=True)
                with cctx.stream_writer(cast(IO[bytes], hashing), closefd=False) as zstream:

                    def _emit(obj: dict[str, Any]) -> None:
                        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n"
                        zstream.write(line.encode("utf-8"))

                    header_obj: dict[str, Any] = {
                        "format": PACK_FORMAT,
                        "workspace_id": workspace_id,
                        "root_id": rows.root_id,
                        "title": rows.title,
                        "members": [asdict(m) for m in rows.members],
                        "last_activity": rows.last_activity,
                        "archived_at": rows.archived_at,
                        "packed_at": now_ts,
                        "server_version": VERSION,
                        "alembic_revision": rows.alembic_revision,
                    }
                    if archive_id is not None:
                        header_obj["archive_id"] = archive_id
                    _emit(header_obj)
                    for table_name in PACKED_TABLE_ORDER:
                        trows = rows.table_rows.get(table_name, ())
                        if not trows:
                            continue
                        count = 0
                        for row_dict in trows:
                            _emit({"t": table_name, "row": row_dict})
                            count += 1
                            if table_name == "conversations":
                                emitted_member_ids.append(normalize_root_id(str(row_dict["id"])))
                        emitted_table_counts[table_name] = count

                    for key, blob_bytes in rows.blobs:
                        if blob_bytes is None:
                            _emit({"t": "$blob", "key": key, "missing": True})
                            emitted_missing_blobs += 1
                        else:
                            _emit(
                                {
                                    "t": "$blob",
                                    "key": key,
                                    "b64": base64.b64encode(blob_bytes).decode("ascii"),
                                }
                            )
                            emitted_blob_count += 1

                    _emit(
                        {
                            "t": "$trailer",
                            "table_counts": emitted_table_counts,
                            "blob_count": emitted_blob_count,
                            "missing_blob_count": emitted_missing_blobs,
                            "member_count": len(emitted_member_ids),
                        }
                    )

                raw_file.flush()
                os.fsync(raw_file.fileno())

            # In-process verification before publishing / manifest append.
            if emitted_table_counts != expected_table_counts:
                raise ColdArchiveVerificationError(
                    f"Emitted table counts {emitted_table_counts} != "
                    f"extracted {expected_table_counts}"
                )
            if (
                emitted_blob_count != expected_blob_count
                or emitted_missing_blobs != expected_missing_blobs
            ):
                raise ColdArchiveVerificationError(
                    "Emitted blob counters did not match extracted blobs"
                )
            if set(emitted_member_ids) != set(expected_member_ids) or len(
                emitted_member_ids
            ) != len(expected_member_ids):
                raise ColdArchiveVerificationError(
                    "Emitted member ids did not match selected tree"
                )

            member_fences = {m.id: (m.next_position, m.archive_revision) for m in rows.members}
            with self._publish_lock():
                final_path = self._publish_generation_no_replace(
                    month_dir, tmp_path, rows.root_id, now_ts
                )
                _fsync_dir(month_dir)
                record = PackRecord(
                    workspace_id=workspace_id,
                    root_id=rows.root_id,
                    month=month,
                    generation=final_path.name,
                    path=final_path,
                    sha256=hashing.sha256,
                    size_bytes=hashing.bytes_written,
                    title=rows.title,
                    member_ids=tuple(expected_member_ids),
                    member_fences=member_fences,
                    last_activity=rows.last_activity,
                    archived_at=rows.archived_at,
                    packed_at=now_ts,
                    alembic_revision=rows.alembic_revision,
                    table_counts=emitted_table_counts,
                    blob_count=emitted_blob_count,
                    missing_blob_count=emitted_missing_blobs,
                    status="packed",
                    member_owned_digests=dict(rows.member_owned_digests),
                    packed_row_hashes=rows.packed_row_hashes,
                    member_index_snapshots={
                        sid: replace(snap, archive_month=month, packed_at=now_ts)
                        for sid, snap in rows.member_index_snapshots.items()
                    },
                    grant_registrations=dict(rows.grant_registrations),
                )
                self._append_event_locked(record, "packed", {})
                return record
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    @staticmethod
    def _sanitize_manifest_tail(manifest_path: Path) -> None:
        """Ensure an existing manifest ends cleanly on a newline before appending.

        Checks symlink status *before* existence so dangling symlinks cannot
        bypass containment. If a prior crash left an unterminated trailing
        fragment, truncate back to the last LF when invalid JSON, or append LF
        when the fragment is a complete JSON object.
        """
        if manifest_path.is_symlink():
            raise ColdArchiveError(f"Refusing symlink manifest: {manifest_path}")
        if not manifest_path.exists():
            return
        fd = _open_nofollow(manifest_path, os.O_RDWR)
        with os.fdopen(fd, "r+b") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size == 0:
                return
            handle.seek(size - 1)
            if handle.read(1) == b"\n":
                return
            handle.seek(0)
            raw = handle.read()
            last_nl = raw.rfind(b"\n")
            tail_start = last_nl + 1
            tail = raw[tail_start:]
            tail_valid = False
            try:
                parsed = json.loads(tail.decode("utf-8"))
                tail_valid = isinstance(parsed, dict)
            except (UnicodeDecodeError, ValueError):
                tail_valid = False
            if tail_valid:
                handle.seek(0, os.SEEK_END)
                handle.write(b"\n")
            else:
                handle.truncate(tail_start)
            handle.flush()
            os.fsync(handle.fileno())

    def _append_event_locked(
        self,
        record: PackRecord,
        kind: ManifestEventKind,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        month_dir = self._month_dir(record.workspace_id, record.month)
        _ensure_durable_dir(self._root, month_dir)
        manifest_path = month_dir / MANIFEST_FILENAME
        self._sanitize_manifest_tail(manifest_path)
        event: dict[str, Any] = {
            "event": kind,
            "ts": now_epoch(),
            "workspace_id": record.workspace_id,
            "root_id": record.root_id,
            "month": record.month,
            "generation": record.generation,
        }
        if kind == "packed":
            event.update(
                {
                    "sha256": record.sha256,
                    "size_bytes": record.size_bytes,
                    "title": record.title,
                    "member_ids": list(record.member_ids),
                    "member_fences": {
                        sid: {"next_position": pos, "archive_revision": rev}
                        for sid, (pos, rev) in record.member_fences.items()
                    },
                    "member_owned_digests": dict(record.member_owned_digests),
                    "grant_registrations": dict(record.grant_registrations),
                    "last_activity": record.last_activity,
                    "archived_at": record.archived_at,
                    "packed_at": record.packed_at,
                    "alembic_revision": record.alembic_revision,
                    "table_counts": record.table_counts,
                    "blob_count": record.blob_count,
                    "missing_blob_count": record.missing_blob_count,
                }
            )
        if detail:
            event.update(detail)
        line = (json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        fd = _open_nofollow(manifest_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(month_dir)

    def append_event(
        self,
        record: PackRecord,
        kind: ManifestEventKind,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append and fsync one authoritative event line to the month manifest."""
        with self._publish_lock():
            self._append_event_locked(record, kind, detail)

    def load_pack_digests_and_snapshots(
        self, record: PackRecord
    ) -> tuple[dict[str, str], frozenset[str], dict[str, Any]]:
        """Compute owned-row digests, row hashes, and search index snapshots from a pack file."""
        _header, raw_rows, _blobs, _trailer = _parse_pack_file(
            record.path, expected_sha256=record.sha256
        )
        digests, row_hashes = compute_digests_from_table_rows(raw_rows, record.member_ids)
        project_ids = sorted(
            {
                normalize_root_id(str(row["project_id"]))
                for row in raw_rows.get("omnigent_conversation_metadata", ())
                if row.get("project_id")
            }
        )
        agent_ids = sorted(
            {
                normalize_root_id(str(row["agent_id"]))
                for row in raw_rows.get("conversations", ())
                if row.get("agent_id")
            }
        )
        project_names: dict[str, str] = {}
        agent_names: dict[str, str] = {}
        if project_ids or agent_ids:
            with self._session_maker("cold_archive_pack_snapshot_names") as sess:
                if project_ids:
                    for pid, pname in sess.execute(
                        select(SqlProject.id, SqlProject.name).where(
                            SqlProject.workspace_id == record.workspace_id,
                            SqlProject.id.in_(project_ids),
                        )
                    ):
                        project_names[normalize_root_id(str(pid))] = str(pname)
                if agent_ids:
                    for aid, aname in sess.execute(
                        select(SqlAgent.id, SqlAgent.name).where(
                            SqlAgent.workspace_id == record.workspace_id,
                            SqlAgent.id.in_(agent_ids),
                        )
                    ):
                        agent_names[normalize_root_id(str(aid))] = str(aname)
        from omnigent.stores.conversation_store.search_index import (
            build_member_index_snapshots_from_raw_rows,
        )

        snapshots = build_member_index_snapshots_from_raw_rows(
            record.workspace_id,
            raw_rows,
            record.member_ids,
            archive_month=record.month,
            packed_at=record.packed_at,
            decode_batch=self._store._decode_item_data_batch,
            project_names=project_names,
            agent_names=agent_names,
        )
        return digests, row_hashes, snapshots

    def reconcile_search_index(self, workspace_id: int) -> dict[str, Any]:
        """Retire cold ``session_search_index`` rows whose member/month packs are gone on disk.

        Strictly requires ``self.state().status == "ready"`` (verified archive marker UUID)
        and fails closed if any month directory or manifest cannot be read safely.
        """
        current_state = self.state()
        if current_state.status != "ready":
            return {
                "status": "blocked",
                "reason": current_state.reason,
                "detail": current_state.detail,
                "retired_count": 0,
            }
        live_cold_members: set[tuple[str, str]] = set()
        live_roots: set[str] = set()
        try:
            with self._publish_lock():
                scan_started_at = now_epoch()
                for month, month_dir in self._iter_month_dirs(workspace_id, strict_errors=True):
                    for rec in self._read_manifest_records(
                        workspace_id, month, month_dir, strict_errors=True
                    ):
                        if rec.path.is_symlink() or not rec.path.is_file():
                            continue
                        if rec.status in ("deleted", "interrupted", "packed", "restored"):
                            live_roots.add(rec.root_id)
                            for mid in rec.member_ids:
                                live_cold_members.add((normalize_root_id(mid), rec.month))
                retired = self._store.search_index.reconcile_cold_rows(
                    workspace_id,
                    frozenset(live_cold_members),
                    max_packed_at=scan_started_at,
                )
        except (OSError, ColdArchiveError) as exc:
            return {
                "status": "blocked",
                "reason": "manifest_read_error",
                "detail": str(exc),
                "retired_count": 0,
            }
        return {
            "status": "ok",
            "retired_count": retired,
            "live_root_count": len(live_roots),
        }

    def _iter_month_dirs(
        self, workspace_id: int, *, strict_errors: bool = False
    ) -> list[tuple[str, Path]]:
        if self._root is None:
            if strict_errors:
                raise ColdArchiveError("session_archive_dir is unset")
            return []
        root_resolved = self._root.resolve()
        raw_ws_dir = self._root / f"w{workspace_id}"
        if not os.path.lexists(raw_ws_dir):
            return []
        ws_dir = self._safe_ws_dir(workspace_id)
        if ws_dir is None:
            if strict_errors:
                raise ColdArchiveError("Archive workspace directory missing or unsafe")
            return []
        ws_resolved = ws_dir.resolve()
        if not ws_resolved.is_relative_to(root_resolved):
            if strict_errors:
                raise ColdArchiveError("Archive workspace directory escapes archive root")
            return []
        found: list[tuple[str, Path]] = []
        for entry in ws_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not _MONTH_RE.fullmatch(entry.name):
                continue
            if not entry.resolve().is_relative_to(ws_resolved):
                continue
            found.append((entry.name, entry))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return found

    def _read_manifest_records(
        self,
        workspace_id: int,
        month: str,
        month_dir: Path,
        *,
        strict_errors: bool = False,
    ) -> list[PackRecord]:
        ws_dir = self._safe_ws_dir(workspace_id)
        if ws_dir is None:
            if strict_errors:
                raise ColdArchiveError("Archive workspace directory missing or unsafe")
            return []
        ws_resolved = ws_dir.resolve()
        if month_dir.is_symlink() or not month_dir.is_dir():
            if strict_errors:
                raise ColdArchiveError(f"Month directory {month_dir} is invalid")
            return []
        month_resolved = month_dir.resolve()
        if not month_resolved.is_relative_to(ws_resolved):
            if strict_errors:
                raise ColdArchiveError(f"Month directory {month_dir} escapes workspace root")
            return []
        manifest_path = month_dir / MANIFEST_FILENAME
        if not os.path.lexists(manifest_path):
            return []
        if manifest_path.is_symlink() or not manifest_path.is_file():
            if strict_errors:
                raise ColdArchiveError(f"Manifest {manifest_path} is a symlink or non-file")
            return []
        if not manifest_path.resolve().is_relative_to(month_resolved):
            if strict_errors:
                raise ColdArchiveError(f"Manifest {manifest_path} escapes month directory")
            return []
        by_gen: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        try:
            rfd = _open_nofollow(manifest_path, os.O_RDONLY)
            with os.fdopen(rfd, "rb") as handle:
                raw_bytes = handle.read()
        except (OSError, ColdArchiveError) as exc:
            if strict_errors:
                raise ColdArchiveError(f"Failed reading manifest {manifest_path}: {exc}") from exc
            return []
        for raw_line in raw_bytes.split(b"\n"):
            stripped = raw_line.strip(b" \t\r")
            if not stripped:
                continue
            try:
                ev = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if strict_errors:
                    raise ColdArchiveError(f"Corrupt manifest line in {manifest_path}") from exc
                _logger.warning("Skipping corrupt manifest line in %s", manifest_path)
                continue
            if not isinstance(ev, dict):
                if strict_errors:
                    raise ColdArchiveError(f"Invalid manifest record object in {manifest_path}")
                continue
            # Reject records whose embedded scope does not match the directory scope.
            ev_ws = ev.get("workspace_id")
            if isinstance(ev_ws, bool) or not isinstance(ev_ws, int) or ev_ws != workspace_id:
                if strict_errors:
                    raise ColdArchiveError(
                        f"Manifest record workspace mismatch in {manifest_path}: {ev_ws!r}"
                    )
                continue
            ev_month = ev.get("month")
            if ev_month is not None and ev_month != month:
                if strict_errors:
                    raise ColdArchiveError(
                        f"Manifest record month mismatch in {manifest_path}: {ev_month!r}"
                    )
                continue
            kind = ev.get("event")
            gen = ev.get("generation")
            if isinstance(gen, str):
                if (
                    not gen
                    or "/" in gen
                    or "\\" in gen
                    or gen in (".", "..")
                    or Path(gen).name != gen
                ):
                    if strict_errors:
                        raise ColdArchiveError(
                            f"Invalid generation path in manifest {manifest_path}: {gen!r}"
                        )
                    continue
            if kind == "packed" and isinstance(gen, str):
                gen_path = month_dir / gen
                if gen_path.is_symlink():
                    if strict_errors:
                        raise ColdArchiveError(f"Symlink pack path in {manifest_path}: {gen_path}")
                    continue
                if gen_path.exists() and not gen_path.resolve().is_relative_to(month_resolved):
                    if strict_errors:
                        raise ColdArchiveError(
                            f"Pack path escapes month dir in {manifest_path}: {gen_path}"
                        )
                    continue
                fences_raw = ev.get("member_fences") or {}
                fences: dict[str, tuple[int | None, int]] = {}
                if isinstance(fences_raw, dict):
                    for sid, fval in fences_raw.items():
                        if isinstance(fval, dict):
                            fences[sid] = (
                                fval.get("next_position"),
                                int(fval.get("archive_revision") or 0),
                            )
                digests_raw = ev.get("member_owned_digests") or {}
                digests: dict[str, str] = (
                    {str(k): str(v) for k, v in digests_raw.items() if isinstance(v, str)}
                    if isinstance(digests_raw, dict)
                    else {}
                )
                grant_regs_raw = ev.get("grant_registrations") or {}
                grant_regs: dict[str, str] = (
                    {str(k): str(v) for k, v in grant_regs_raw.items() if isinstance(v, str)}
                    if isinstance(grant_regs_raw, dict)
                    else {}
                )
                by_gen[gen] = {
                    "workspace_id": workspace_id,
                    "root_id": str(ev.get("root_id", "")),
                    "month": month,
                    "generation": gen,
                    "path": gen_path,
                    "sha256": str(ev.get("sha256", "")),
                    "size_bytes": int(ev.get("size_bytes", 0)),
                    "title": str(ev.get("title", "")),
                    "member_ids": tuple(ev.get("member_ids") or ()),
                    "member_fences": fences,
                    "last_activity": int(ev.get("last_activity", 0)),
                    "archived_at": int(ev.get("archived_at", 0)),
                    "packed_at": int(ev.get("packed_at", 0)),
                    "alembic_revision": str(ev.get("alembic_revision", "")),
                    "table_counts": dict(ev.get("table_counts") or {}),
                    "blob_count": int(ev.get("blob_count", 0)),
                    "missing_blob_count": int(ev.get("missing_blob_count", 0)),
                    "status": "packed",
                    "deleted_member_ids": (),
                    "surviving_member_ids": (),
                    "member_owned_digests": digests,
                    "packed_row_hashes": frozenset(),
                    "grant_registrations": grant_regs,
                }
                if gen not in order:
                    order.append(gen)
            elif kind in ("deleted", "interrupted") and isinstance(gen, str) and gen in by_gen:
                by_gen[gen]["status"] = kind
                if isinstance(ev.get("deleted_member_ids"), list):
                    by_gen[gen]["deleted_member_ids"] = tuple(ev["deleted_member_ids"])
                if isinstance(ev.get("surviving_member_ids"), list):
                    by_gen[gen]["surviving_member_ids"] = tuple(ev["surviving_member_ids"])
            elif kind == "restored":
                gens = ev.get("generations")
                targets = (
                    gens if isinstance(gens, list) else ([gen] if isinstance(gen, str) else [])
                )
                for target_gen in targets:
                    if isinstance(target_gen, str) and target_gen in by_gen:
                        by_gen[target_gen]["status"] = "restored"
        return [PackRecord(**by_gen[g]) for g in order]

    def generations(self, workspace_id: int, root_id: str) -> list[PackRecord]:
        """Return every generation for *root_id* in *workspace_id*, newest first."""
        norm_root = normalize_root_id(root_id)
        found: list[PackRecord] = []
        for month, month_dir in self._iter_month_dirs(workspace_id):
            for rec in self._read_manifest_records(workspace_id, month, month_dir):
                if rec.root_id == norm_root:
                    found.append(rec)
        found.sort(key=lambda r: (r.packed_at, r.generation), reverse=True)
        return found

    def open_packed_generation(self, workspace_id: int, root_id: str) -> PackRecord | None:
        """Return an open ``packed`` generation under the publish lock."""
        with self._publish_lock():
            for rec in self.generations(workspace_id, root_id):
                if rec.status == "packed":
                    return rec
        return None

    def ensure_pack_durable(self, record: PackRecord) -> None:
        """Fsync the pack file, manifest, and directory chain before resuming deletion."""
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        month_dir = self._month_dir(record.workspace_id, record.month)
        ws_dir = self._root / f"w{record.workspace_id}"
        manifest_path = month_dir / MANIFEST_FILENAME
        with self._publish_lock():
            _fsync_file(record.path)
            _fsync_file(manifest_path)
            _fsync_dir(month_dir)
            _fsync_dir(ws_dir)
            _fsync_dir(self._root)

    def verify_generation_checksum(self, record: PackRecord) -> bool:
        """Verify *record*'s compressed file SHA-256 against its manifest entry."""
        if not record.path.is_file():
            return False
        try:
            return _sha256_file(record.path) == record.sha256
        except OSError:
            return False

    def months(self, workspace_id: int) -> list[MonthSummary]:
        """List every cold-archive month present for *workspace_id*, newest first."""
        self.verify_identity_for_read()
        summaries: list[MonthSummary] = []
        for month, month_dir in self._iter_month_dirs(workspace_id):
            records = self._read_manifest_records(workspace_id, month, month_dir)
            if not records:
                continue
            by_root: dict[str, list[PackRecord]] = {}
            for rec in records:
                by_root.setdefault(rec.root_id, []).append(rec)
            total_sessions = 0
            total_bytes = 0
            restorable = 0
            restored = 0
            for root_recs in by_root.values():
                latest = max(root_recs, key=lambda r: (r.packed_at, r.generation))
                all_members = {m for r in root_recs for m in r.member_ids}
                total_sessions += len(all_members)
                total_bytes += sum(r.size_bytes for r in root_recs)
                if latest.status == "restored":
                    restored += 1
                elif any(
                    r.status == "deleted"
                    or (r.status == "interrupted" and len(r.deleted_member_ids) > 0)
                    for r in root_recs
                ):
                    restorable += 1
            summaries.append(
                MonthSummary(
                    month=month,
                    tree_count=len(by_root),
                    session_count=total_sessions,
                    size_bytes=total_bytes,
                    restorable_tree_count=restorable,
                    restored_tree_count=restored,
                )
            )
        return summaries

    def month_trees(self, workspace_id: int, month: str) -> list[ColdTreeSummary]:
        """List cold trees stored in *month* for *workspace_id*."""
        self.verify_identity_for_read()
        validate_month_key(month)
        month_dir = self._month_dir(workspace_id, month)
        records = self._read_manifest_records(workspace_id, month, month_dir)
        if not records:
            return []
        by_root: dict[str, list[PackRecord]] = {}
        for rec in records:
            by_root.setdefault(rec.root_id, []).append(rec)
        all_member_ids = sorted({m for r in records for m in r.member_ids})
        live_ids: set[str] = set()
        if all_member_ids:
            with workspace_scope(workspace_id):
                live_map = self._store.get_conversations(all_member_ids)
                live_ids = {normalize_root_id(sid) for sid in live_map}

        trees: list[ColdTreeSummary] = []
        for root_id, root_recs in by_root.items():
            latest = max(root_recs, key=lambda r: (r.packed_at, r.generation))
            all_members = {m for r in root_recs for m in r.member_ids}
            live_count = sum(1 for m in all_members if m in live_ids)
            trees.append(
                ColdTreeSummary(
                    root_id=root_id,
                    title=latest.title,
                    month=month,
                    member_count=len(all_members),
                    last_activity=max(r.last_activity for r in root_recs),
                    archived_at=max(r.archived_at for r in root_recs),
                    packed_at=latest.packed_at,
                    size_bytes=sum(r.size_bytes for r in root_recs),
                    status=latest.status,
                    generations_count=len(root_recs),
                    missing_blob_count=sum(r.missing_blob_count for r in root_recs),
                    live_member_count=live_count,
                )
            )
        trees.sort(key=lambda t: (t.last_activity, t.root_id), reverse=True)
        return trees

    @staticmethod
    def _row_belongs_to_restore_plan(
        table_name: str,
        row: Mapping[str, Any],
        supplied_members: set[str],
    ) -> bool:
        """Return whether *row* belongs to an absent member supplied by this generation."""
        rule = SESSION_TABLES[table_name]
        if len(rule.selectors) == 1:
            raw_sid = row.get(rule.selectors[0])
            if not isinstance(raw_sid, str) or not raw_sid:
                return False
            return normalize_root_id(raw_sid) in supplied_members
        # Multi-selector owned (cli_release_intents) and shared tables: restore only
        # rows referencing at least one member actually restored from this generation.
        for col_name in rule.selectors:
            raw_sid = row.get(col_name)
            if isinstance(raw_sid, str) and raw_sid:
                if normalize_root_id(raw_sid) in supplied_members:
                    return True
        return False

    def restore_tree(self, workspace_id: int, root_id: str) -> RestoreResult:
        """Restore absent members of *root_id* in *workspace_id* from its cold packs."""
        pinned_archive_id = self.verify_identity_for_read()
        norm_root = normalize_root_id(root_id)
        all_gens = self.generations(workspace_id, norm_root)
        if not all_gens:
            raise OmnigentError(
                f"Cold archive entry not found for session {norm_root}.",
                code=ErrorCode.NOT_FOUND,
            )

        # Collect generations that can supply deleted members (newest first so latest state wins).
        relevant_gens = [
            rec
            for rec in all_gens
            if rec.status in ("deleted", "restored")
            or (rec.status == "interrupted" and len(rec.deleted_member_ids) > 0)
            or rec.status == "packed"
        ]
        if not relevant_gens:
            raise OmnigentError(
                f"No restorable pack generations found for session {norm_root}.",
                code=ErrorCode.NOT_FOUND,
            )

        all_packed_members = sorted({m for rec in relevant_gens for m in rec.member_ids})
        with workspace_scope(workspace_id):
            existing_convs = self._store.get_conversations(all_packed_members)
        live_members = {normalize_root_id(sid) for sid in existing_convs}
        absent_members = [m for m in all_packed_members if m not in live_members]
        if not absent_members:
            raise OmnigentError(
                "Session tree is already restored.",
                code=ErrorCode.CONFLICT,
            )

        # Choose one supplying generation per absent member: prefer the newest generation
        # that actually deleted the member, falling back to the newest generation containing it.
        member_supplier: dict[str, PackRecord] = {}
        for mid in absent_members:
            for rec in relevant_gens:
                if (rec.status in ("deleted", "restored") and mid in rec.member_ids) or (
                    rec.status == "interrupted" and mid in rec.deleted_member_ids
                ):
                    member_supplier[mid] = rec
                    break
            if mid not in member_supplier:
                for rec in relevant_gens:
                    if mid in rec.member_ids:
                        member_supplier[mid] = rec
                        break

        needed_gen_names = {rec.generation for rec in member_supplier.values()}
        selected_gens = [rec for rec in relevant_gens if rec.generation in needed_gen_names]
        if not selected_gens:
            raise OmnigentError(
                f"No restorable pack generations found for absent members of {norm_root}.",
                code=ErrorCode.NOT_FOUND,
            )

        current_rev = _current_alembic_revision(self._store.engine)
        parsed_generations: list[
            tuple[PackRecord, dict[str, list[dict[str, Any]]], dict[str, bytes | None]]
        ] = []
        upgraded_from: str | None = None

        # Verify every selected generation's checksum, scope, and Alembic compatibility first.
        for rec in selected_gens:
            if rec.path.is_symlink():
                raise OmnigentError(
                    f"Refusing symlink pack file: {rec.generation}", code=ErrorCode.CONFLICT
                )
            try:
                header, raw_rows, blobs, _trailer = _parse_pack_file(
                    rec.path, expected_sha256=rec.sha256
                )
            except ColdArchiveError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
            if int(header.get("workspace_id", -1)) != workspace_id:
                raise OmnigentError(
                    "Pack workspace mismatch.",
                    code=ErrorCode.CONFLICT,
                )
            header_root = header.get("root_id")
            if not isinstance(header_root, str) or normalize_root_id(header_root) != norm_root:
                raise OmnigentError(
                    "Pack root session mismatch.",
                    code=ErrorCode.CONFLICT,
                )
            header_archive_id = header.get("archive_id")
            if isinstance(header_archive_id, str) and header_archive_id != pinned_archive_id:
                raise OmnigentError(
                    "Pack archive identity does not match this database.",
                    code=ErrorCode.CONFLICT,
                )
            pack_rev = str(header.get("alembic_revision") or "")
            rel = _revision_relationship(pack_rev, current_rev)
            if rel == "unsupported":
                raise OmnigentError(
                    f"Pack revision {pack_rev!r} is newer than or incompatible with "
                    f"server revision {current_rev!r}.",
                    code=ErrorCode.CONFLICT,
                )
            if rel == "older":
                upgraded_from = pack_rev
                typed_rows = _upgrade_rows_via_scratch_sqlite(
                    pack_rev,
                    current_rev,
                    raw_rows,
                    scratch_parent=self._scratch_parent,
                )
            else:
                typed_rows = {}
                for tname, rows_list in raw_rows.items():
                    if tname not in SESSION_TABLES:
                        continue
                    live_table = table_for_name(tname)
                    typed_rows[tname] = [
                        _decode_row_for_live_table(live_table, r) for r in rows_list
                    ]
            parsed_generations.append((rec, typed_rows, blobs))

        # Serialize blob writes + DB insert against in-flight retention blob cleanup.
        missing_blobs: set[str] = set()
        written_blobs: set[str] = set()
        inserted_members: list[str] = []
        restored_auto_archive = False
        fts_rows: list[tuple[str, str, str]] = []
        skipped_live_members: list[str] = []

        with self.io_lock():
            for rec, typed_rows, blobs in parsed_generations:
                supplied_for_rec = {
                    mid
                    for mid, supplier in member_supplier.items()
                    if supplier.generation == rec.generation
                }
                needed_blob_keys = {
                    str(row.get("blob_key") or row.get("id"))
                    for row in typed_rows.get("files", ())
                    if (row.get("blob_key") or row.get("id"))
                    and self._row_belongs_to_restore_plan("files", row, supplied_for_rec)
                }
                for tbl_name, key_field in (
                    ("discussion_evidence", "full_artifact_key"),
                    ("discussion_contributions", "text_artifact_key"),
                ):
                    for row in typed_rows.get(tbl_name, ()):
                        key_val = row.get(key_field)
                        if (
                            isinstance(key_val, str)
                            and key_val
                            and int(row.get("artifact_state") or 0) == 2
                            and self._row_belongs_to_restore_plan(tbl_name, row, supplied_for_rec)
                        ):
                            needed_blob_keys.add(key_val)
                for key in sorted(needed_blob_keys):
                    blob_bytes = blobs.get(key)
                    if blob_bytes is None:
                        missing_blobs.add(key)
                        continue
                    if key in written_blobs:
                        continue
                    if self._artifact_store is not None and not self._artifact_store.exists(key):
                        self._artifact_store.put(key, blob_bytes)
                    written_blobs.add(key)

            # Insert planned absent rows across selected generations in ONE database transaction,
            # rechecking live membership at write time so concurrent restores cannot collide.
            with (
                workspace_scope(workspace_id),
                self._session_maker("cold_archive_restore_tree") as session,
            ):
                live_now_rows = session.scalars(
                    select(SqlConversation.id).where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id.in_(all_packed_members),
                    )
                ).all()
                live_now = {normalize_root_id(sid) for sid in live_now_rows}
                to_restore_now = {m for m in absent_members if m not in live_now}
                if not to_restore_now:
                    raise OmnigentError(
                        "Session tree is already restored.",
                        code=ErrorCode.CONFLICT,
                    )
                skipped_live_members = sorted(live_now)
                existing_cold_owners: dict[str, str | None] = {
                    normalize_root_id(sid): oid
                    for sid, oid in session.execute(
                        select(
                            SqlSessionSearchIndex.session_id,
                            SqlSessionSearchIndex.owner_id,
                        ).where(
                            SqlSessionSearchIndex.workspace_id == workspace_id,
                            SqlSessionSearchIndex.session_id.in_(sorted(to_restore_now)),
                        )
                    ).all()
                }
                perm_uids = sorted(
                    {
                        str(row_dict.get("user_id"))
                        for _rec, typed_rows, _blobs in parsed_generations
                        for row_dict in typed_rows.get("session_permissions") or ()
                        if row_dict.get("user_id")
                    }
                )
                deleted_users: set[str] = set()
                active_user_created_at: dict[str, int] = {}
                if perm_uids:
                    for uid, u_created, u_deleted in session.execute(
                        select(SqlUser.id, SqlUser.created_at, SqlUser.deleted_at).where(
                            SqlUser.workspace_id == workspace_id,
                            SqlUser.id.in_(perm_uids),
                        )
                    ).all():
                        if u_deleted is not None:
                            deleted_users.add(str(uid))
                        elif u_created is not None:
                            active_user_created_at[str(uid)] = int(u_created)

                for rec, typed_rows, _blobs in parsed_generations:
                    supplied_now = {
                        mid
                        for mid in to_restore_now
                        if member_supplier.get(mid) is not None
                        and member_supplier[mid].generation == rec.generation
                    }
                    if not supplied_now:
                        continue
                    for table_name in PACKED_TABLE_ORDER:
                        rows_list = typed_rows.get(table_name)
                        if not rows_list:
                            continue
                        table = table_for_name(table_name)
                        pk_cols = list(table.primary_key.columns)
                        for row_dict in rows_list:
                            if not self._row_belongs_to_restore_plan(
                                table_name, row_dict, supplied_now
                            ):
                                continue
                            row_to_insert = dict(row_dict)
                            # Enforce caller workspace scope on every restored row.
                            if "workspace_id" in table.c:
                                row_to_insert["workspace_id"] = workspace_id
                            pk_clause = and_(*(col == row_to_insert[col.name] for col in pk_cols))
                            exists = session.execute(
                                select(pk_cols[0]).where(pk_clause).limit(1)
                            ).first()
                            if exists is not None:
                                continue
                            if table_name == "session_permissions":
                                perm_uid = str(row_to_insert.get("user_id") or "")
                                perm_sid = normalize_root_id(
                                    str(row_to_insert.get("conversation_id") or "")
                                )
                                perm_level = int(row_to_insert.get("level") or 0)
                                if perm_uid in deleted_users:
                                    continue
                                if perm_uid in active_user_created_at:
                                    expected_reg = rec.grant_registrations.get(perm_uid)
                                    actual_reg = account_registration(
                                        active_user_created_at[perm_uid]
                                    )
                                    if expected_reg is None or expected_reg != actual_reg:
                                        continue
                                if (
                                    perm_level >= LEVEL_OWNER
                                    and perm_sid in existing_cold_owners
                                    and existing_cold_owners[perm_sid] is None
                                ):
                                    continue
                            if table_name == "conversations":
                                sid = normalize_root_id(str(row_to_insert["id"]))
                                row_to_insert["deletion_claim_token"] = None
                                row_to_insert["deletion_claimed_at"] = None
                                row_to_insert["archive_close_claim_token"] = None
                                row_to_insert["archive_close_claimed_at"] = None
                                if sid == norm_root:
                                    row_to_insert["archived"] = False
                                    row_to_insert["archived_at"] = None
                                    row_to_insert["archive_revision"] = (
                                        int(row_to_insert.get("archive_revision") or 0) + 1
                                    )
                                inserted_members.append(sid)
                            elif table_name == "conversation_labels":
                                if (
                                    normalize_root_id(str(row_to_insert["conversation_id"]))
                                    == norm_root
                                    and row_to_insert.get("key") == _AUTO_ARCHIVE_REASON_KEY
                                    and row_to_insert.get("value") == _AUTO_ARCHIVE_REASON
                                ):
                                    restored_auto_archive = True
                            session.execute(insert(table).values(row_to_insert))
                            if table_name == "conversation_items":
                                search_text = row_to_insert.get("search_text")
                                if isinstance(search_text, str) and search_text:
                                    fts_rows.append(
                                        (
                                            normalize_root_id(str(row_to_insert["id"])),
                                            normalize_root_id(
                                                str(row_to_insert["conversation_id"])
                                            ),
                                            search_text,
                                        )
                                    )
                if fts_rows:
                    insert_fts_bulk(session, fts_rows)
                # Restoring the root is an unarchive, so its idle clock restarts
                # from now: the packed timestamp is exactly the age that retired
                # it, and any idle-window sweep would reclaim it immediately.
                if normalize_root_id(norm_root) in inserted_members:
                    session.execute(
                        update(SqlConversation)
                        .where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id == norm_root,
                        )
                        .values(updated_at=now_epoch())
                    )
                if restored_auto_archive:
                    session.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == workspace_id,
                            SqlConversationLabel.conversation_id == norm_root,
                            SqlConversationLabel.key.in_(
                                (_AUTO_ARCHIVE_REASON_KEY, _AUTO_ARCHIVE_ARCHIVED_BY_KEY)
                            ),
                        )
                    )
                if inserted_members:
                    session.flush()
                    restored_convs = list(
                        session.scalars(
                            select(SqlConversation).where(
                                SqlConversation.workspace_id == workspace_id,
                                SqlConversation.id.in_(inserted_members),
                            )
                        ).all()
                    )
                    self._store.search_index.mark_members_hot_in_tx(
                        session, workspace_id, restored_convs
                    )

        used_gens = [rec.generation for rec, _, _ in parsed_generations]
        latest_record = selected_gens[0]
        try:
            self.append_event(
                latest_record,
                "restored",
                {
                    "generations": used_gens,
                    "inserted_member_ids": inserted_members,
                    "skipped_live_member_ids": skipped_live_members,
                },
            )
        except OSError:
            _logger.warning(
                "Restored tree %s from read-only or unwritable archive; skipping manifest event",
                norm_root,
                exc_info=True,
            )
        return RestoreResult(
            workspace_id=workspace_id,
            root_id=norm_root,
            inserted=inserted_members,
            skipped_live=skipped_live_members,
            missing_blobs=sorted(missing_blobs),
            generations_used=used_gens,
            upgraded_from_revision=upgraded_from,
        )
