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
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Literal, cast

import zstandard
from sqlalchemy import LargeBinary, MetaData, Table, and_, insert, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.types import JSON as SQLAlchemyJSON

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.compression import CompressedText
from omnigent.db.db_models import (
    SqlPreference,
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
from omnigent.server.session_archive_tables import (
    PACKED_TABLE_ORDER,
    SESSION_TABLES,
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


def month_cutoff_epoch(months: int, *, now: int | None = None) -> int:
    """Return 00:00 UTC on the first day of ``(current UTC month - months)``."""
    if months < 0:
        raise ValueError("months must be non-negative")
    ts = now_epoch() if now is None else now
    dt = datetime.fromtimestamp(ts, tz=UTC)
    total_months = dt.year * 12 + (dt.month - 1) - months
    year, month0 = divmod(total_months, 12)
    return int(datetime(year, month0 + 1, 1, tzinfo=UTC).timestamp())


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


def _fsync_dir(path: Path) -> None:
    """Flush directory metadata to disk (best-effort on platforms without dir fsync)."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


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
        row_serializer: Callable[[Table, Any], dict[str, Any]] | None = None,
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
        if not marker.is_file():
            return None
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        aid = payload.get("archive_id")
        return aid.strip() if isinstance(aid, str) and aid.strip() else None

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
        """Read every packed table row for *member_ids* in one transaction plus blobs."""
        if not member_ids:
            raise ColdArchiveError("Cannot extract an empty session tree")
        norm_root = normalize_root_id(root_id)
        ordered_members = [normalize_root_id(sid) for sid in member_ids]
        table_rows: dict[str, list[dict[str, Any]]] = {}
        members: list[MemberFence] = []
        title = ""
        last_activity = 0
        archived_at = 0

        alembic_rev = _current_alembic_revision(self._store.engine)
        with self._session_maker("cold_archive_extract_tree") as session:
            for table_name in PACKED_TABLE_ORDER:
                rule = SESSION_TABLES[table_name]
                table = table_for_name(table_name)
                predicate = table_match_predicate(table, rule, workspace_id, ordered_members)
                rows = session.execute(select(table).where(predicate)).mappings().all()
                table_rows[table_name] = [self._row_serializer(table, row) for row in rows]

            conv_by_id = {
                normalize_root_id(str(row["id"])): row
                for row in table_rows.get("conversations", ())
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

        # Read referenced blobs outside the DB transaction.
        blob_keys = sorted(
            {
                str(row.get("blob_key") or row.get("id"))
                for row in table_rows.get("files", ())
                if row.get("blob_key") or row.get("id")
            }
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
        )

    def _month_dir(self, workspace_id: int, month: str) -> Path:
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        validate_month_key(month)
        return self._root / f"w{workspace_id}" / month

    def _unique_generation_path(self, month_dir: Path, root_hex: str, packed_at: int) -> Path:
        stamp = datetime.fromtimestamp(packed_at, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        candidate = month_dir / f"{root_hex}-{stamp}.jsonl.zst"
        if not candidate.exists():
            return candidate
        for suffix in range(1, 1000):
            alt = month_dir / f"{root_hex}-{stamp}-{suffix}.jsonl.zst"
            if not alt.exists():
                return alt
        return month_dir / f"{root_hex}-{stamp}-{secrets.token_hex(4)}.jsonl.zst"

    def write_pack(
        self,
        workspace_id: int,
        rows: TreeRows,
        *,
        packed_at: int | None = None,
    ) -> PackRecord:
        """Stream one tree into an immutable ``.jsonl.zst`` pack and record ``packed``.

        Verifies in-process row, blob, and member counters before renaming into
        place and fsyncing the manifest ``packed`` line. Raises on any I/O or
        verification mismatch without leaving a partial file or manifest line.
        """
        if self._root is None:
            raise ColdArchiveError("session_archive_dir is unset")
        now_ts = now_epoch() if packed_at is None else packed_at
        month = month_key_for_epoch(rows.last_activity)
        month_dir = self._month_dir(workspace_id, month)
        month_dir.mkdir(parents=True, exist_ok=True)
        final_path = self._unique_generation_path(month_dir, rows.root_id, now_ts)

        expected_table_counts = {
            tname: len(trows) for tname, trows in rows.table_rows.items() if trows
        }
        expected_member_ids = [m.id for m in rows.members]
        expected_blob_count = sum(1 for _k, data in rows.blobs if data is not None)
        expected_missing_blobs = sum(1 for _k, data in rows.blobs if data is None)

        emitted_table_counts: dict[str, int] = {}
        emitted_member_ids: list[str] = []
        emitted_blob_count = 0
        emitted_missing_blobs = 0

        fd, tmp_name = tempfile.mkstemp(
            dir=str(month_dir), prefix=f".{final_path.name}.", suffix=".tmp"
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

                    _emit(
                        {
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
                    )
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

            # In-process verification before rename/manifest.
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

            os.replace(tmp_path, final_path)
            _fsync_dir(month_dir)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

        member_fences = {m.id: (m.next_position, m.archive_revision) for m in rows.members}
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
        )
        self.append_event(record, "packed", {})
        return record

    def append_event(
        self,
        record: PackRecord,
        kind: ManifestEventKind,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append and fsync one authoritative event line to the month manifest."""
        month_dir = self._month_dir(record.workspace_id, record.month)
        month_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = month_dir / MANIFEST_FILENAME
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
        with manifest_path.open("ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(month_dir)

    def _iter_month_dirs(self, workspace_id: int) -> list[tuple[str, Path]]:
        if self._root is None:
            return []
        ws_dir = self._root / f"w{workspace_id}"
        if not ws_dir.is_dir():
            return []
        found: list[tuple[str, Path]] = []
        for entry in ws_dir.iterdir():
            if entry.is_dir() and _MONTH_RE.fullmatch(entry.name):
                found.append((entry.name, entry))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return found

    def _read_manifest_records(
        self, workspace_id: int, month: str, month_dir: Path
    ) -> list[PackRecord]:
        manifest_path = month_dir / MANIFEST_FILENAME
        if not manifest_path.is_file():
            return []
        by_gen: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                _logger.warning("Skipping corrupt manifest line in %s", manifest_path)
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("event")
            gen = ev.get("generation")
            if kind == "packed" and isinstance(gen, str):
                fences_raw = ev.get("member_fences") or {}
                fences: dict[str, tuple[int | None, int]] = {}
                if isinstance(fences_raw, dict):
                    for sid, fval in fences_raw.items():
                        if isinstance(fval, dict):
                            fences[sid] = (
                                fval.get("next_position"),
                                int(fval.get("archive_revision") or 0),
                            )
                by_gen[gen] = {
                    "workspace_id": int(ev.get("workspace_id", workspace_id)),
                    "root_id": str(ev.get("root_id", "")),
                    "month": month,
                    "generation": gen,
                    "path": month_dir / gen,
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
        """Return an open ``packed`` generation (neither ``deleted`` nor ``interrupted``)."""
        for rec in self.generations(workspace_id, root_id):
            if rec.status == "packed":
                return rec
        return None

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

    def restore_tree(self, workspace_id: int, root_id: str) -> RestoreResult:
        """Restore absent members of *root_id* in *workspace_id* from its cold packs."""
        if self._store.is_split_conversation_db:
            raise OmnigentError(
                "Cold archive restore is not supported with a separate conversation database.",
                code=ErrorCode.CONFLICT,
            )
        if self._root is None:
            raise OmnigentError("Cold archive is not configured.", code=ErrorCode.NOT_FOUND)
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

        current_rev = _current_alembic_revision(self._store.engine)
        parsed_generations: list[
            tuple[PackRecord, dict[str, list[dict[str, Any]]], dict[str, bytes | None]]
        ] = []
        upgraded_from: str | None = None

        # Verify every generation's checksum and Alembic compatibility BEFORE any write.
        for rec in relevant_gens:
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

        # Write blobs first (harmless if DB commit later fails).
        missing_blobs: set[str] = set()
        written_blobs: set[str] = set()
        for _rec, _typed_rows, blobs in parsed_generations:
            for key, blob_bytes in blobs.items():
                if blob_bytes is None:
                    missing_blobs.add(key)
                    continue
                if key in written_blobs:
                    continue
                if self._artifact_store is not None and not self._artifact_store.exists(key):
                    self._artifact_store.put(key, blob_bytes)
                written_blobs.add(key)

        # Insert absent rows across all generations in ONE database transaction.
        inserted_members: list[str] = []
        skipped_live_members = sorted(live_members)
        fts_rows: list[tuple[str, str, str]] = []

        with (
            workspace_scope(workspace_id),
            self._session_maker("cold_archive_restore_tree") as session,
        ):
            for _rec, typed_rows, _blobs in parsed_generations:
                for table_name in PACKED_TABLE_ORDER:
                    rows_list = typed_rows.get(table_name)
                    if not rows_list:
                        continue
                    table = table_for_name(table_name)
                    pk_cols = list(table.primary_key.columns)
                    for row_dict in rows_list:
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
                        session.execute(insert(table).values(row_to_insert))
                        if table_name == "conversation_items":
                            search_text = row_to_insert.get("search_text")
                            if isinstance(search_text, str) and search_text:
                                fts_rows.append(
                                    (
                                        normalize_root_id(str(row_to_insert["id"])),
                                        normalize_root_id(str(row_to_insert["conversation_id"])),
                                        search_text,
                                    )
                                )
            if fts_rows:
                insert_fts_bulk(session, fts_rows)

        used_gens = [rec.generation for rec, _, _ in parsed_generations]
        latest_record = relevant_gens[0]
        self.append_event(
            latest_record,
            "restored",
            {
                "generations": used_gens,
                "inserted_member_ids": inserted_members,
                "skipped_live_member_ids": skipped_live_members,
            },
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


def serialize_pack_record(record: PackRecord) -> dict[str, Any]:
    """Serialize *record* for JSON APIs."""
    return {
        "workspace_id": record.workspace_id,
        "root_id": record.root_id,
        "month": record.month,
        "generation": record.generation,
        "sha256": record.sha256,
        "size_bytes": record.size_bytes,
        "title": record.title,
        "member_ids": list(record.member_ids),
        "last_activity": record.last_activity,
        "archived_at": record.archived_at,
        "packed_at": record.packed_at,
        "alembic_revision": record.alembic_revision,
        "table_counts": record.table_counts,
        "blob_count": record.blob_count,
        "missing_blob_count": record.missing_blob_count,
        "status": record.status,
    }


def iterate_pack_records(archive: ColdArchive, workspace_id: int) -> Iterable[PackRecord]:
    """Yield every manifest record in *workspace_id* across all months."""
    for month, month_dir in archive._iter_month_dirs(workspace_id):
        yield from archive._read_manifest_records(workspace_id, month, month_dir)
