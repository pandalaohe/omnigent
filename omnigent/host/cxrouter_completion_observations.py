"""Bounded, fail-closed reader and matcher for ``collab.cx-completion/1`` snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeGuard

COMPLETION_OBSERVATIONS_PATH = Path(".cxrouter") / "completion-observations.json"
COMPLETION_ROUTES_CONFIG_PATH = Path(".cxrouter") / "routes.toml"
_MAX_ROUTES_CONFIG_BYTES = 65536
COMPLETION_OBSERVATIONS_SCHEMA = "collab.cx-completion/1"
COMPLETION_OBSERVATIONS_VERSION = 1
COMPLETION_OBSERVATIONS_TTL = 86400
COMPLETION_OBSERVATIONS_CLOCK_SKEW_SECONDS = 120
COMPLETION_OBSERVATIONS_MAX_ROWS = 256
COMPLETION_OBSERVATIONS_MAX_BYTES = 262144
_MAX_SAFE_INT = (1 << 53) - 1

COMPLETION_UNKNOWN_REASONS: frozenset[str] = frozenset(
    {
        "host_unverified",
        "identity_unwitnessed",
        "identity_unavailable",
        "identity_mismatch",
        "identity_changed",
        "missing_pool",
        "missing_served_model",
        "unverified_model_mapping",
        "revision_mismatch",
    }
)

_HOST_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REVISION_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_PUB_REV_RE = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{32}")
_PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_THREAD_KEY_RE = re.compile(r"[0-9a-f]{64}")
_IDGEN_RE = re.compile(r"idgen_[0-9a-f]{24}")
_MODEL_RE = re.compile(r"[^/\s\x00-\x1f\x7f]+")

_TOP_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "version",
        "host",
        "policy_revision",
        "publication_revision",
        "configured_primary_count",
        "sequence",
        "attempt_sequence",
        "route_identities",
        "rows",
    }
)
_ROW_KEYS: frozenset[str] = frozenset(
    {
        "thread_key",
        "provider_id",
        "pool_id",
        "served_model",
        "canonical_model",
        "identity_generation",
        "policy_revision",
        "publication_revision",
        "attribution_state",
        "unknown_reason",
        "attempt_order",
        "request_order",
        "accepted_at",
        "expires_at",
        "sequence",
    }
)


def _is_safe_int(value: object, minimum: int = 0) -> TypeGuard[int]:
    return type(value) is int and minimum <= value <= _MAX_SAFE_INT


def _is_valid_pool(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and all(ch.isprintable() and not ch.isspace() for ch in value)
    )


def _is_valid_model(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) <= 256 and _MODEL_RE.fullmatch(value) is not None


def reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate completion observations field")
        obj[key] = value
    return obj


def _canonical_json_bytes(obj: dict[str, Any]) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


@dataclass(frozen=True)
class CompletionObservationRow:
    """One thread's latest accepted primary completion record."""

    thread_key: str
    provider_id: str
    pool_id: str | None
    served_model: str | None
    canonical_model: str | None
    identity_generation: str | None
    policy_revision: str
    publication_revision: str
    attribution_state: Literal["verified", "unknown"]
    unknown_reason: str | None
    attempt_order: int
    request_order: int
    accepted_at: int
    expires_at: int
    sequence: int


@dataclass(frozen=True)
class CompletionObservationSnapshot:
    """Validated ``collab.cx-completion/1`` host snapshot."""

    schema: str
    version: int
    host: str | None
    policy_revision: str
    publication_revision: str
    configured_primary_count: int
    sequence: int
    attempt_sequence: int
    route_identities: dict[str, str | None]
    rows: tuple[CompletionObservationRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "version": self.version,
            "host": self.host,
            "policy_revision": self.policy_revision,
            "publication_revision": self.publication_revision,
            "configured_primary_count": self.configured_primary_count,
            "sequence": self.sequence,
            "attempt_sequence": self.attempt_sequence,
            "route_identities": dict(self.route_identities),
            "rows": [
                {
                    "thread_key": row.thread_key,
                    "provider_id": row.provider_id,
                    "pool_id": row.pool_id,
                    "served_model": row.served_model,
                    "canonical_model": row.canonical_model,
                    "identity_generation": row.identity_generation,
                    "policy_revision": row.policy_revision,
                    "publication_revision": row.publication_revision,
                    "attribution_state": row.attribution_state,
                    "unknown_reason": row.unknown_reason,
                    "attempt_order": row.attempt_order,
                    "request_order": row.request_order,
                    "accepted_at": row.accepted_at,
                    "expires_at": row.expires_at,
                    "sequence": row.sequence,
                }
                for row in self.rows
            ],
        }


def parse_completion_observations_snapshot(raw: object) -> CompletionObservationSnapshot | None:
    """Validate a decoded JSON object strictly against ``collab.cx-completion/1``."""
    if not isinstance(raw, dict) or raw.keys() != _TOP_KEYS:
        return None
    if (
        raw.get("schema") != COMPLETION_OBSERVATIONS_SCHEMA
        or type(raw.get("version")) is not int
        or raw["version"] != COMPLETION_OBSERVATIONS_VERSION
    ):
        return None
    try:
        if len(_canonical_json_bytes(raw)) > COMPLETION_OBSERVATIONS_MAX_BYTES:
            return None
    except (TypeError, ValueError):
        return None

    host = raw["host"]
    policy_revision = raw["policy_revision"]
    publication_revision = raw["publication_revision"]
    count = raw["configured_primary_count"]
    sequence = raw["sequence"]
    attempt_sequence = raw["attempt_sequence"]
    route_identities = raw["route_identities"]
    raw_rows = raw["rows"]

    if (
        (host is not None and (not isinstance(host, str) or _HOST_RE.fullmatch(host) is None))
        or not isinstance(policy_revision, str)
        or _REVISION_RE.fullmatch(policy_revision) is None
        or not isinstance(publication_revision, str)
        or _PUB_REV_RE.fullmatch(publication_revision) is None
        or not _is_safe_int(count)
        or not _is_safe_int(sequence, 1)
        or not _is_safe_int(attempt_sequence, 0)
        or not isinstance(route_identities, dict)
        or len(route_identities) != count
        or not isinstance(raw_rows, list)
        or len(raw_rows) > COMPLETION_OBSERVATIONS_MAX_ROWS
    ):
        return None

    clean_identities: dict[str, str | None] = {}
    for route_name, idgen in route_identities.items():
        if (
            not isinstance(route_name, str)
            or _PROVIDER_RE.fullmatch(route_name) is None
            or (
                idgen is not None
                and (not isinstance(idgen, str) or _IDGEN_RE.fullmatch(idgen) is None)
            )
            or (host is None and idgen is not None)
        ):
            return None
        clean_identities[route_name] = idgen

    rows: list[CompletionObservationRow] = []
    seen_threads: set[str] = set()
    seen_attempts: set[int] = set()
    last_order_pair = (_MAX_SAFE_INT + 1, _MAX_SAFE_INT + 1)
    for item in raw_rows:
        if not isinstance(item, dict) or item.keys() != _ROW_KEYS:
            return None
        key = item["thread_key"]
        provider = item["provider_id"]
        pool = item["pool_id"]
        served = item["served_model"]
        canonical = item["canonical_model"]
        idgen = item["identity_generation"]
        row_policy = item["policy_revision"]
        row_pub = item["publication_revision"]
        state = item["attribution_state"]
        reason = item["unknown_reason"]
        attempt_order = item["attempt_order"]
        request_order = item["request_order"]
        accepted_at = item["accepted_at"]
        expires_at = item["expires_at"]
        row_sequence = item["sequence"]
        if (
            not isinstance(key, str)
            or _THREAD_KEY_RE.fullmatch(key) is None
            or key in seen_threads
            or not isinstance(provider, str)
            or _PROVIDER_RE.fullmatch(provider) is None
            or provider not in clean_identities
            or (pool is not None and not _is_valid_pool(pool))
            or (served is not None and not _is_valid_model(served))
            or (canonical is not None and not _is_valid_model(canonical))
            or (
                idgen is not None
                and (not isinstance(idgen, str) or _IDGEN_RE.fullmatch(idgen) is None)
            )
            or row_policy != policy_revision
            or row_pub != publication_revision
            or state not in ("verified", "unknown")
            or not _is_safe_int(attempt_order, 1)
            or attempt_order > attempt_sequence
            or attempt_order in seen_attempts
            or not _is_safe_int(request_order, 1)
            or not _is_safe_int(accepted_at)
            or not _is_safe_int(expires_at)
            or expires_at != accepted_at + COMPLETION_OBSERVATIONS_TTL
            or not _is_safe_int(row_sequence, 1)
            or row_sequence > sequence
        ):
            return None
        if state == "verified":
            if (
                reason is not None
                or host is None
                or pool is None
                or served is None
                or canonical is None
                or idgen is None
                or clean_identities.get(provider) != idgen
            ):
                return None
        elif not isinstance(reason, str) or reason not in COMPLETION_UNKNOWN_REASONS:
            return None
        order_pair = (accepted_at, attempt_order)
        if order_pair >= last_order_pair:
            return None
        last_order_pair = order_pair
        seen_threads.add(key)
        seen_attempts.add(attempt_order)
        rows.append(
            CompletionObservationRow(
                thread_key=key,
                provider_id=provider,
                pool_id=pool,
                served_model=served,
                canonical_model=canonical,
                identity_generation=idgen,
                policy_revision=row_policy,
                publication_revision=row_pub,
                attribution_state=state,
                unknown_reason=reason,
                attempt_order=attempt_order,
                request_order=request_order,
                accepted_at=accepted_at,
                expires_at=expires_at,
                sequence=row_sequence,
            )
        )

    return CompletionObservationSnapshot(
        schema=COMPLETION_OBSERVATIONS_SCHEMA,
        version=COMPLETION_OBSERVATIONS_VERSION,
        host=host,
        policy_revision=policy_revision,
        publication_revision=publication_revision,
        configured_primary_count=count,
        sequence=sequence,
        attempt_sequence=attempt_sequence,
        route_identities=clean_identities,
        rows=tuple(rows),
    )


def parse_completion_observations(raw: object) -> dict[str, Any]:
    """Return a validated snapshot dict, or ``{}`` sentinel when invalid."""
    snapshot = parse_completion_observations_snapshot(raw)
    return snapshot.to_dict() if snapshot is not None else {}


def has_completion_observations_file(path: Path | None = None) -> bool:
    """Return ``True`` unless the local snapshot path is definitively absent."""
    target = path if path is not None else Path.home() / COMPLETION_OBSERVATIONS_PATH
    try:
        target.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, RuntimeError):
        return True
    return True


def _single_link_regular_ok(info: os.stat_result) -> bool:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not (getattr(info, "st_file_attributes", 0) & reparse)
    )


def completion_observations_enabled(path: Path | None = None) -> bool:
    """Return ``True`` only when local ``routes.toml`` explicitly sets opt-in boolean ``true``."""
    target = path if path is not None else Path.home() / COMPLETION_ROUTES_CONFIG_PATH
    try:
        info = target.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, RuntimeError):
        return False
    if not _single_link_regular_ok(info) or info.st_size > _MAX_ROUTES_CONFIG_BYTES:
        return False
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        with os.fdopen(os.open(target, flags), "rb") as handle:
            opened = os.fstat(handle.fileno())
            current = target.lstat()
            if (
                not os.path.samestat(info, opened)
                or not os.path.samestat(info, current)
                or not _single_link_regular_ok(opened)
                or not _single_link_regular_ok(current)
            ):
                return False
            raw = handle.read(_MAX_ROUTES_CONFIG_BYTES + 1)
    except (OSError, RuntimeError):
        return False
    if len(raw) > _MAX_ROUTES_CONFIG_BYTES:
        return False
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    return parsed.get("completion_observations") is True


def _private_file_ok(info: os.stat_result) -> bool:
    if not _single_link_regular_ok(info):
        return False
    if os.name == "nt":
        # Windows owner/protected-DACL verification is unavailable here; fail closed.
        return False
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        return False
    return True


def read_completion_observations(path: Path | None = None) -> dict[str, Any] | None:
    """Read and validate the private local snapshot.

    Returns ``None`` only when the file is absent (legacy / opt-off host), and
    ``{}`` fail-closed sentinel for any present file that fails checks.
    """
    target = path if path is not None else Path.home() / COMPLETION_OBSERVATIONS_PATH
    try:
        info = target.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, RuntimeError):
        return {}
    if not _private_file_ok(info) or info.st_size > COMPLETION_OBSERVATIONS_MAX_BYTES:
        return {}
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        with os.fdopen(os.open(target, flags), "rb") as handle:
            opened = os.fstat(handle.fileno())
            current = target.lstat()
            if (
                not os.path.samestat(info, opened)
                or not os.path.samestat(info, current)
                or not _private_file_ok(opened)
                or not _private_file_ok(current)
            ):
                return {}
            contents = handle.read(COMPLETION_OBSERVATIONS_MAX_BYTES + 1)
    except (OSError, RuntimeError):
        return {}
    if len(contents) > COMPLETION_OBSERVATIONS_MAX_BYTES:
        return {}
    try:
        decoded = json.loads(
            contents.decode("utf-8"),
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return parse_completion_observations(decoded)


def snapshot_digest(raw: dict[str, Any]) -> bytes:
    """Return a stable SHA-256 digest for monotonic sequence deduplication."""
    return hashlib.sha256(_canonical_json_bytes(raw)).digest()


class CompletionObservationIndex:
    """Immutable per-publication index stored on a live host connection."""

    def __init__(
        self,
        snapshot: CompletionObservationSnapshot | None,
        received: float,
        *,
        digest: bytes = b"",
        owner: str | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.received = received
        self.digest = digest
        self.owner = owner
        self.sequence = snapshot.sequence if snapshot is not None else 0
        self.multiple = snapshot is not None and snapshot.configured_primary_count > 1
        self.rows = (
            {row.thread_key: row for row in snapshot.rows}
            if snapshot is not None and snapshot.configured_primary_count > 0
            else {}
        )

    def __repr__(self) -> str:
        return (
            f"CompletionObservationIndex(sequence={self.sequence}, "
            f"multiple={self.multiple!r}, rows={len(self.rows)})"
        )

    def with_received(self, received: float) -> CompletionObservationIndex:
        """Refresh receipt timestamp for an identical keepalive on the same connection."""
        return CompletionObservationIndex(
            self.snapshot, received, digest=self.digest, owner=self.owner
        )

    def lookup(
        self,
        thread_id: str | None,
        *,
        now: float,
        expected_host: str | None = None,
        expected_canonical_model: str | None = None,
    ) -> tuple[CompletionObservationRow | None, str | None]:
        """Resolve one thread row from this indexed publication."""
        if self.snapshot is None:
            return None, "bad_schema"
        if self.snapshot.host is None:
            return None, "host_unverified"
        if expected_host is not None and self.snapshot.host != expected_host:
            return None, "host_mismatch"
        if not isinstance(thread_id, str) or not thread_id:
            return None, "row_missing"
        try:
            thread_key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            return None, "row_missing"
        row = self.rows.get(thread_key)
        if row is None:
            return None, "row_missing"
        if (
            row.policy_revision != self.snapshot.policy_revision
            or row.publication_revision != self.snapshot.publication_revision
        ):
            return None, "revision_mismatch"
        if (
            row.expires_at <= now
            or row.accepted_at > now + COMPLETION_OBSERVATIONS_CLOCK_SKEW_SECONDS
        ):
            return None, "expired_or_future"
        if row.attribution_state != "verified" or row.unknown_reason is not None:
            return None, row.unknown_reason or "not_verified"
        if (
            row.identity_generation is None
            or self.snapshot.route_identities.get(row.provider_id) != row.identity_generation
        ):
            return None, "identity_mismatch"
        if not isinstance(expected_canonical_model, str) or not expected_canonical_model:
            return None, "model_mismatch"
        if row.canonical_model != expected_canonical_model:
            return None, "model_mismatch"
        return row, None

    def binding(
        self,
        thread_id: str | None,
        *,
        now: float,
        expected_host: str | None = None,
        expected_canonical_model: str | None = None,
    ) -> tuple[
        str | None,
        str | None,
        int,
        bool,
        CompletionObservationRow | None,
        str | None,
    ]:
        row, reason = self.lookup(
            thread_id,
            now=now,
            expected_host=expected_host,
            expected_canonical_model=expected_canonical_model,
        )
        if self.snapshot is None:
            return None, None, 0, False, None, reason
        return (
            self.snapshot.publication_revision,
            self.snapshot.policy_revision,
            self.snapshot.sequence,
            self.multiple,
            row,
            reason,
        )
