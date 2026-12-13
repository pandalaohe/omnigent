"""File-backed session-sharing settings for the OSS server.

Server-wide sharing policies default from env vars at boot but can be
overridden at runtime from the Settings → Sharing admin panel, each persisted to
a plaintext file in :func:`resolve_data_dir` (next to the ``admins`` roster) so
it survives restarts without a database migration and takes effect without a
redeploy:

- the sharing *mode* — ``OMNIGENT_SHARING_MODE`` → ``<data_dir>/sharing_mode``
  (``on`` / ``read_only`` / ``restricted_read_only`` / ``off``);
- whether *public* (anyone-with-the-link) read access may be granted —
  ``OMNIGENT_PUBLIC_SHARING`` → ``<data_dir>/public_sharing`` (``on`` / ``off``);
- the public permission ceiling: ``OMNIGENT_PUBLIC_SHARING_MAX_LEVEL`` →
  ``<data_dir>/public_sharing_max_level`` (``read`` / ``edit``, default read);
- which *new* sessions start public: ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` →
  ``<data_dir>/default_public_sessions`` (``off`` / ``sandbox`` / ``all``).
- peer messaging: ``<data_dir>/peer_session_messaging`` (``on`` / ``off``,
  default on), limited by the deployment's orchestration and messaging flags.
- where **Add nested agent** may run → ``<data_dir>/sibling_session_destinations``
  (``current_host`` / ``current_host_or_new_sandbox`` / ``any_host``).

Missing sharing overrides fall back to the env-var default, as do empty,
unreadable, or unrecognized sharing values. Nested agent destinations use the
default only for an absent file; invalid or unreadable overrides restrict
creation to the current host. Sharing reads are mtime-cached; destination
restrictions are read fresh so cached permissions cannot outlive a read failure.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.server.admin_list import resolve_data_dir
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, SharingMode, workspace_sharing_blocked
from omnigent.server.feature_flags import Feature, FeatureFlags

logger = logging.getLogger(__name__)

_SHARING_MODE_FILE = "sharing_mode"
_PUBLIC_SHARING_FILE = "public_sharing"
_PUBLIC_SHARING_MAX_LEVEL_FILE = "public_sharing_max_level"
_DEFAULT_PUBLIC_SESSIONS_FILE = "default_public_sessions"
_PEER_SESSION_MESSAGING_FILE = "peer_session_messaging"
_SIBLING_SESSION_DESTINATIONS_FILE = "sibling_session_destinations"
_ATTACHMENT_MAX_FILE_BYTES_FILE = "attachment_max_file_bytes"
_SESSION_RETENTION_MONTHS_FILE = "session_retention_months"
_SESSION_AUTO_ARCHIVE_DAYS_FILE = "session_auto_archive_days"
_SESSION_AUTO_ARCHIVE_CHILD_DAYS_FILE = "session_auto_archive_child_days"


class _UnsetType:
    """Sentinel distinguishing an absent override file from an explicit ``None`` (unlimited)."""


ATTACHMENT_LIMIT_UNSET = _UnsetType()
# Public sharing is enabled unless a value explicitly says otherwise, so a typo
# or a stray value fails OPEN (never silently disables a working feature).
_PUBLIC_FALSY = ("0", "false", "no", "off")

# mtime cache keyed by absolute path → (mtime, stripped text). Keyed by path so a
# data-dir change (e.g. across tests) never reads through a stale entry.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by filesystem path
_cache: dict[str, tuple[float, str]] = {}


def resolve_sharing_mode_path() -> Path:
    """Path of the file holding the admin sharing-mode override."""
    return resolve_data_dir() / _SHARING_MODE_FILE


def resolve_public_sharing_path() -> Path:
    """Path of the file holding the admin public-sharing override."""
    return resolve_data_dir() / _PUBLIC_SHARING_FILE


class PublicSharingMaxLevel(str, Enum):
    """Maximum effective public permission, independent of the sign-in provider."""

    READ = "read"
    EDIT = "edit"

    @property
    def level(self) -> int:
        return LEVEL_EDIT if self is PublicSharingMaxLevel.EDIT else LEVEL_READ

    @classmethod
    def coerce(cls, value: object) -> PublicSharingMaxLevel:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.READ


_public_sharing_max_level: ContextVar[Callable[[], PublicSharingMaxLevel]] = ContextVar(
    "public_sharing_max_level", default=lambda: PublicSharingMaxLevel.READ
)


def effective_public_level(level: int | None) -> int | None:
    """Apply the live ceiling outside the raw grant cache, including on open streams."""
    if level is None:
        return None
    return min(level, _public_sharing_max_level.get()().level)


@contextlib.contextmanager
def public_sharing_policy_scope(max_level: Callable[[], PublicSharingMaxLevel]) -> Iterator[None]:
    token = _public_sharing_max_level.set(max_level)
    try:
        yield
    finally:
        _public_sharing_max_level.reset(token)


class PublicSharingPolicyMiddleware:
    """Keep each application's live public policy in its request/task context."""

    def __init__(self, app: ASGIApp, max_level: Callable[[], PublicSharingMaxLevel]) -> None:
        self._app = app
        self._max_level = max_level

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with public_sharing_policy_scope(self._max_level):
            await self._app(scope, receive, send)


def resolve_default_public_sessions_path() -> Path:
    """Path of the file holding the admin default-public-sessions override."""
    return resolve_data_dir() / _DEFAULT_PUBLIC_SESSIONS_FILE


class DefaultPublicSessions(str, Enum):
    """Which newly created sessions get a public (anyone-with-the-link) read grant.

    - ``OFF``: every session starts private (the default).
    - ``SANDBOX``: sessions running in a server-managed cloud sandbox start
      public; sessions on a user's own machine stay private.
    - ``ALL``: every new session starts public.

    Only the creation default: owners can still revoke the public grant.
    """

    OFF = "off"
    SANDBOX = "sandbox"
    ALL = "all"

    @classmethod
    def coerce(cls, value: object) -> DefaultPublicSessions:
        """Map a value to a policy, failing closed to ``OFF`` (private) for
        anything unset or unrecognized so a typo never exposes sessions."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.OFF


class SiblingSessionDestinations(str, Enum):
    """Hosts a nested agent may target."""

    CURRENT_HOST = "current_host"
    CURRENT_HOST_OR_NEW_SANDBOX = "current_host_or_new_sandbox"
    ANY_HOST = "any_host"

    @classmethod
    def coerce(cls, value: object) -> SiblingSessionDestinations:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.CURRENT_HOST


def _read_override_text(
    path: Path, *, raise_errors: bool = False, use_cache: bool = True
) -> str | None:
    """mtime-cached read of an override file's stripped contents.

    Missing files return ``None``. Other storage errors also return ``None``
    unless ``raise_errors`` is set.
    """
    key = str(path)
    try:
        mtime = path.stat().st_mtime
        cached = _cache.get(key)
        if use_cache and cached is not None and cached[0] == mtime:
            return cached[1]
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        if raise_errors:
            raise
        return None
    if use_cache:
        _cache[key] = (mtime, raw)
    return raw


def _write_override_text(path: Path, value: str) -> None:
    """Persist an override atomically.

    Writes to a temp file in the data dir and ``os.replace``s it into place so a
    concurrent read never sees a half-written file. Invalidates the cache entry
    so the next read reflects the change.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _cache.pop(str(path), None)


def read_sharing_mode_override() -> SharingMode | None:
    """Return the admin-set sharing-mode override, or ``None`` when unset.

    A missing/empty/unreadable file or an unrecognized value yields ``None`` —
    the caller then falls back to the env-var default rather than silently
    changing behavior.
    """
    raw = _read_override_text(resolve_sharing_mode_path())
    if not raw:
        return None
    try:
        return SharingMode(raw.lower())
    except ValueError:
        logger.warning("Ignoring unrecognized sharing_mode override %r", raw)
        return None


def write_sharing_mode_override(mode: SharingMode) -> None:
    """Persist the admin sharing-mode override atomically."""
    _write_override_text(resolve_sharing_mode_path(), mode.value)


def public_sharing_env_default() -> bool:
    """Boot default for public sharing from ``OMNIGENT_PUBLIC_SHARING``.

    Enabled unless the value is explicitly falsy (``0``/``false``/``no``/``off``,
    case-insensitive); unset or unrecognized fails open to enabled.
    """
    raw = os.environ.get("OMNIGENT_PUBLIC_SHARING")
    if not raw or not raw.strip():
        return True
    return raw.strip().lower() not in _PUBLIC_FALSY


def read_public_sharing_override() -> bool | None:
    """Return the admin-set public-sharing override, or ``None`` when unset.

    ``True``/``False`` reflect a recorded ``on``/``off``; a missing/empty file
    yields ``None`` so the caller falls back to the env-var default.
    """
    raw = _read_override_text(resolve_public_sharing_path())
    if raw is None or raw == "":
        return None
    return raw.lower() not in _PUBLIC_FALSY


def write_public_sharing_override(enabled: bool) -> None:
    """Persist the admin public-sharing override atomically."""
    _write_override_text(resolve_public_sharing_path(), "on" if enabled else "off")


def peer_session_messaging_available(flags: FeatureFlags) -> bool:
    """Whether the deployment permits admins to enable peer messaging."""
    return flags.enabled(Feature.SESSION_ORCHESTRATION) and flags.enabled(
        Feature.PEER_SESSION_MESSAGING
    )


def peer_session_messaging_enabled(flags: FeatureFlags) -> bool:
    """Apply the live admin setting within the deployment's limits."""
    if not peer_session_messaging_available(flags):
        return False
    try:
        raw = _read_override_text(
            resolve_data_dir() / _PEER_SESSION_MESSAGING_FILE, raise_errors=True
        )
    except OSError:
        logger.warning("Cannot read peer messaging setting; refusing messages", exc_info=True)
        return False
    # Invalid stored values must not restore messaging after an admin disabled it.
    return raw is None or raw.lower() == "on"


def write_peer_session_messaging_override(enabled: bool) -> None:
    """Persist the admin messaging setting atomically."""
    _write_override_text(
        resolve_data_dir() / _PEER_SESSION_MESSAGING_FILE, "on" if enabled else "off"
    )


def public_sharing_max_level_env_default() -> PublicSharingMaxLevel:
    return PublicSharingMaxLevel.coerce(os.environ.get("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL"))


def read_public_sharing_max_level_override() -> PublicSharingMaxLevel | None:
    raw = _read_override_text(resolve_data_dir() / _PUBLIC_SHARING_MAX_LEVEL_FILE)
    # Invalid overrides must not restore a more permissive boot default.
    return PublicSharingMaxLevel.coerce(raw) if raw is not None else None


def write_public_sharing_max_level_override(level: PublicSharingMaxLevel) -> None:
    _write_override_text(resolve_data_dir() / _PUBLIC_SHARING_MAX_LEVEL_FILE, level.value)


def default_public_sessions_env_default() -> DefaultPublicSessions:
    """Boot default from ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` (``off`` if unset)."""
    return DefaultPublicSessions.coerce(os.environ.get("OMNIGENT_DEFAULT_PUBLIC_SESSIONS"))


def read_default_public_sessions_override() -> DefaultPublicSessions | None:
    """Return the admin-set default-public-sessions override, or ``None`` when unset.

    Unlike the other overrides, an unrecognized value resolves to ``OFF`` rather
    than falling back to the env-var default: a corrupted or hand-edited file
    must never restore a more permissive boot default.
    """
    raw = _read_override_text(resolve_default_public_sessions_path())
    if not raw:
        return None
    try:
        return DefaultPublicSessions(raw.lower())
    except ValueError:
        logger.warning("Unrecognized default_public_sessions override %r; using off", raw)
        return DefaultPublicSessions.OFF


def write_default_public_sessions_override(policy: DefaultPublicSessions) -> None:
    """Persist the admin default-public-sessions override atomically."""
    _write_override_text(resolve_default_public_sessions_path(), policy.value)


def resolve_telemetry_enabled_path() -> Path:
    """Resolve ``telemetry_enabled`` inside the instance data directory.

    Honors ``OMNIGENT_ADMIN_CREDENTIALS_PATH``'s parent first (the Docker
    volume anchor), then ``OMNIGENT_DATA_DIR`` for isolated local instances,
    else :func:`resolve_data_dir`.
    """
    explicit_creds = os.environ.get("OMNIGENT_ADMIN_CREDENTIALS_PATH", "").strip()
    if explicit_creds:
        return Path(explicit_creds).parent / "telemetry_enabled"
    explicit_data_dir = os.environ.get("OMNIGENT_DATA_DIR", "").strip()
    if explicit_data_dir:
        return Path(explicit_data_dir).expanduser() / "telemetry_enabled"
    return resolve_data_dir() / "telemetry_enabled"


def read_telemetry_enabled_override() -> bool | None:
    """Read the server setting fresh so a revoked opt-in cannot stay cached."""
    try:
        raw = _read_override_text(resolve_telemetry_enabled_path(), use_cache=False)
    except UnicodeError:
        return None
    if raw in ("on", "off"):
        return raw == "on"
    return None


def write_telemetry_enabled_override(enabled: bool) -> None:
    _write_override_text(resolve_telemetry_enabled_path(), "on" if enabled else "off")


def read_sibling_session_destinations_override() -> SiblingSessionDestinations | None:
    try:
        raw = _read_override_text(
            resolve_data_dir() / _SIBLING_SESSION_DESTINATIONS_FILE,
            raise_errors=True,
            use_cache=False,
        )
    except (OSError, UnicodeError):
        logger.warning(
            "Could not read nested agent destinations; using current_host", exc_info=True
        )
        return SiblingSessionDestinations.CURRENT_HOST
    if raw is None:
        return None
    try:
        return SiblingSessionDestinations(raw.lower())
    except ValueError:
        logger.warning(
            "Unrecognized sibling_session_destinations override %r; using current_host", raw
        )
        return SiblingSessionDestinations.CURRENT_HOST


def write_sibling_session_destinations_override(policy: SiblingSessionDestinations) -> None:
    _write_override_text(resolve_data_dir() / _SIBLING_SESSION_DESTINATIONS_FILE, policy.value)


def read_attachment_max_file_bytes_override() -> int | _UnsetType | None:
    """Return the admin-set per-file attachment byte limit override.

    Returns :data:`ATTACHMENT_LIMIT_UNSET` when no override file is present or
    its contents are empty/invalid (caller falls back to ``config.yaml``),
    ``None`` for an explicit ``0`` (unlimited), or a positive byte count.
    """
    try:
        raw = _read_override_text(
            resolve_data_dir() / _ATTACHMENT_MAX_FILE_BYTES_FILE,
            use_cache=False,
        )
    except UnicodeError:
        logger.warning("Ignoring non-UTF-8 attachment_max_file_bytes override")
        return ATTACHMENT_LIMIT_UNSET
    if not raw:
        return ATTACHMENT_LIMIT_UNSET
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring invalid attachment_max_file_bytes override %r", raw)
        return ATTACHMENT_LIMIT_UNSET
    if value < 0:
        logger.warning("Ignoring negative attachment_max_file_bytes override %r", raw)
        return ATTACHMENT_LIMIT_UNSET
    return None if value == 0 else value


def write_attachment_max_file_bytes_override(max_bytes: int | None) -> None:
    """Persist the admin per-file attachment byte limit atomically.

    ``None`` or ``0`` records ``0`` (unlimited); positive integers record the
    exact byte cap.
    """
    if max_bytes is not None and (
        isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0
    ):
        raise ValueError("attachment_max_file_bytes must be a non-negative integer or None")
    stored = 0 if max_bytes is None else max_bytes
    _write_override_text(resolve_data_dir() / _ATTACHMENT_MAX_FILE_BYTES_FILE, str(stored))


def read_session_retention_months_override() -> int | None:
    """Return the admin-set cold-archive retention months override, or ``None`` when unset.

    ``0`` means explicitly disabled (overrides a positive config default); positive
    integers record the whole-month window. Missing, empty, or malformed files
    yield ``None`` so the caller falls back to ``config.yaml``.
    """
    try:
        raw = _read_override_text(
            resolve_data_dir() / _SESSION_RETENTION_MONTHS_FILE,
            use_cache=False,
        )
    except UnicodeError:
        logger.warning("Ignoring non-UTF-8 session_retention_months override")
        return None
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring invalid session_retention_months override %r", raw)
        return None
    if value < 0:
        logger.warning("Ignoring negative session_retention_months override %r", raw)
        return None
    return value


def write_session_retention_months_override(months: int) -> None:
    """Persist the admin cold-archive retention window atomically."""
    if isinstance(months, bool) or not isinstance(months, int) or months < 0:
        raise ValueError("session_retention_months must be a non-negative integer")
    _write_override_text(resolve_data_dir() / _SESSION_RETENTION_MONTHS_FILE, str(months))


def _read_auto_archive_days_override(path: Path, label: str) -> int | None:
    """Read one idle auto-archive day override, or ``None`` when it is unset.

    ``0`` means explicitly disabled (overriding a positive config default).
    Missing, empty, or malformed files yield ``None`` so the caller falls back
    to ``config.yaml``.
    """
    try:
        raw = _read_override_text(path, use_cache=False)
    except UnicodeError:
        logger.warning("Ignoring non-UTF-8 %s override", label)
        return None
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s override %r", label, raw)
        return None
    if value < 0:
        logger.warning("Ignoring negative %s override %r", label, raw)
        return None
    return value


def read_session_auto_archive_days_override() -> int | None:
    """Return the admin top-level idle auto-archive day override, or ``None`` when unset."""
    return _read_auto_archive_days_override(
        resolve_data_dir() / _SESSION_AUTO_ARCHIVE_DAYS_FILE,
        _SESSION_AUTO_ARCHIVE_DAYS_FILE,
    )


def write_session_auto_archive_days_override(days: int) -> None:
    """Persist the admin top-level idle auto-archive window atomically."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("session_auto_archive_days must be a non-negative integer")
    _write_override_text(resolve_data_dir() / _SESSION_AUTO_ARCHIVE_DAYS_FILE, str(days))


def read_session_auto_archive_child_days_override() -> int | None:
    """Return the admin child idle auto-archive day override, or ``None`` when unset."""
    return _read_auto_archive_days_override(
        resolve_data_dir() / _SESSION_AUTO_ARCHIVE_CHILD_DAYS_FILE,
        _SESSION_AUTO_ARCHIVE_CHILD_DAYS_FILE,
    )


def write_session_auto_archive_child_days_override(days: int) -> None:
    """Persist the admin child idle auto-archive window atomically."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("session_auto_archive_child_days must be a non-negative integer")
    _write_override_text(resolve_data_dir() / _SESSION_AUTO_ARCHIVE_CHILD_DAYS_FILE, str(days))


def default_public_policy(state: Any) -> DefaultPublicSessions:
    """The live default-public policy off ``app.state`` (``OFF`` when unwired)."""
    return DefaultPublicSessions.coerce(
        getattr(state, "default_public_sessions", lambda: DefaultPublicSessions.OFF)()
    )


def host_is_managed_sandbox(host_registry: Any, host_id: str | None) -> bool:
    """Whether ``host_id`` is currently connected as a server-provisioned sandbox.

    Keys on the live connection's launch-token provenance, not a persisted
    ``sandbox_provider`` marker: an owner can reconnect their own machine on a
    managed host's id under ordinary login, which keeps the marker but is not a
    sandbox. A genuine sandbox proves itself with its launch token on every
    connect. Lets a session started on an already-running sandbox count as a
    sandbox session, not just one that requested a fresh sandbox.
    """
    if host_registry is None or host_id is None:
        return False
    conn = host_registry.get(host_id)
    return conn is not None and bool(getattr(conn, "registered_with_managed_token", False))


def new_session_starts_public(state: Any, *, managed: bool, workspace: str | None) -> bool:
    """Whether a just-created session should get the default ``__public__`` grant.

    Combines the default-public policy with the grant gates a manual share would
    hit (sharing mode, public-access switch, restricted workspaces), so the
    default never creates a grant an owner could not create by hand. ``state``
    is ``app.state``; ``getattr`` defaults cover hand-built test apps.
    """
    policy = default_public_policy(state)
    if policy is DefaultPublicSessions.OFF:
        return False
    if policy is DefaultPublicSessions.SANDBOX and not managed:
        return False
    mode = getattr(state, "sharing_mode", lambda: SharingMode.ON)()
    if mode == SharingMode.OFF or not getattr(state, "public_sharing", lambda: True)():
        return False
    if mode != SharingMode.RESTRICTED_READ_ONLY:
        return True
    if workspace:
        return not workspace_sharing_blocked(workspace)
    # Unknown cwd (a fork, or a create that binds later): nothing re-checks the
    # grant at bind time, so fail closed. Server-provisioned sandboxes are exempt;
    # the server picks their cwd inside a disposable container.
    return managed
