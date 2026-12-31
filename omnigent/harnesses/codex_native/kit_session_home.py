"""Protocol 1 private session-home integration for ``collab.cx-session-switch/1``.

Handles Kit session-home locking, config sanitization, redacted binding and
pending-pick persistence, managed ``launch-stdio`` lifecycle, and verified
post-turn compaction refresh without copying credentials or exposing secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import stat
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urljoin, urlsplit

import httpx
import tomlkit
from tomlkit.exceptions import TOMLKitError

from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    CodexSettingsMirrorError,
    _bridge_state_lock,
    codex_home_for_bridge_dir,
    mirror_applied_codex_settings,
    read_bridge_state,
    read_codex_config_model,
    read_unmirrored_codex_settings,
    write_codex_context_catalog,
)
from omnigent.harnesses.codex_native.session_switch import (
    CompletionScope,
    PickerIntent,
    ProviderSwitch,
    SwitchRefused,
)
from omnigent.inner import _proc
from omnigent.native import native_bridge_common

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.app_server import CodexAppServerClient

if os.name == "posix":
    import fcntl

_logger = logging.getLogger(__name__)

BINDING_SCHEMA = "omnigent.codex_native.cx_session_binding/1"
PENDING_PICK_SCHEMA = "omnigent.codex_native.pending_model_pick/1"
LAUNCH_EVENT_SCHEMA = "collab.cx-launch-event/1"
SESSION_HOME_PROTOCOL = 1

_BINDING_FILE = "cx_session_binding.json"
_PENDING_PICK_FILE = "pending_model_pick.json"
_SESSION_HOME_KEY_RE = re.compile(r"^[0-9a-f]{32}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_INSTANCE_ID_RE = re.compile(r"^inst_[0-9a-f]{32}\Z")
_LAUNCH_BINDING_REF_RE = re.compile(r"^home_[0-9a-f]{24}\Z")
_SESSION_HOME_REF_RE = re.compile(r"^session_[0-9a-f]{24}\Z")
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}\Z")
_MODEL_NAME_RE = re.compile(r"^[^/\s\x00-\x1f\x7f]+\Z")
_MAX_CONFIG_BYTES = 4 * 1024 * 1024
_DEFAULT_CLOSE_TIMEOUT_S = 5.0
_EVENT_POLL_S = 0.05

_FORBIDDEN_PRIVATE_CONFIG_KEYS = frozenset(
    {
        "profile",
        "profiles",
        "model_providers",
        "chatgpt_base_url",
        "auth",
        "codex_home",
        "openai_base_url",
        "sqlite_home",
    }
)
_FORBIDDEN_EXTRA_CONFIG_KEYS = _FORBIDDEN_PRIVATE_CONFIG_KEYS | frozenset(
    {
        "model_provider",
        "model",
        "model_reasoning_effort",
        "model_auto_compact_token_limit",
    }
)
_FORBIDDEN_PERSISTED_KEYS = frozenset(
    {
        "codex_home",
        "openai_base_url",
        "launch_args",
        "expected_account_id",
        "expected_auth_stat",
        "control_file",
        "auth.json",
        "keys.toml",
        "identity_ref",
        "account_id",
    }
)
_POSIX_SYSTEM_PATH_ENTRIES = ("/usr/sbin", "/usr/bin", "/bin")
_KIT_SAFE_ENV_KEYS = frozenset(
    {
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "PATH",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "COLLAB_STATE_DIR",
        "COLLAB_CONFIG_DIR",
        "COLLAB_HOST",
        "COLLAB_ROOT",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "OMNIGENT_DATA_DIR",
        "OMNIGENT_CODEX_PATH",
    }
)
_COMPACTION_MODEL_KEYS = (
    "slug",
    "context_window",
    "max_context_window",
    "auto_compact_token_limit",
    "effective_context_window_percent",
)


class KitSessionHomeRefused(RuntimeError):
    """Redacted protocol 1 refusal; leaves the original thread intact."""

    def __init__(
        self,
        reason: str,
        *,
        refusal_class: str | None = None,
        cleanup_confirmed: bool = True,
        thread_preserved: bool = True,
    ) -> None:
        self.reason = reason
        self.refusal_class = refusal_class
        self.cleanup_confirmed = cleanup_confirmed
        self.thread_preserved = thread_preserved
        super().__init__(f"Kit session-home refused: {reason}")


@dataclass(frozen=True)
class KitSessionHomeConfig:
    """Opt-in configuration for isolated or host-managed Kit protocol 1 launches."""

    kit_command: tuple[str, ...] = ("collab",)
    env: Mapping[str, str] = field(default_factory=dict)
    ready_timeout_s: float = 30.0
    cleanup_slack_s: float = 5.0
    completion_observations_path: Path | None = None
    relay_models_url: str | None = None
    route_home: Path | None = None
    expected_host: str | None = None
    expected_publication_revision: str | None = None
    registered_pools: Mapping[str, str] | None = None
    codex_bin: str | None = None
    invoke_cli: Callable[..., Awaitable[object]] | None = None
    fetch_models: Callable[[str, dict[str, str]], Awaitable[object]] | None = None


def _parse_optional_json_dict(raw: str | None) -> dict[str, str] | None:
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise KitSessionHomeRefused("invalid_kit_session_home_config") from None
    if not isinstance(parsed, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in parsed.items()
    ):
        raise KitSessionHomeRefused("invalid_kit_session_home_config")
    return dict(parsed)


def kit_session_home_config_from_env(
    environ: Mapping[str, str] | None = None,
) -> KitSessionHomeConfig | None:
    """Return an opt-in protocol 1 config from environment, or ``None`` when disabled."""
    env = os.environ if environ is None else environ
    if env.get("OMNIGENT_KIT_SESSION_HOME_PROTOCOL") != str(SESSION_HOME_PROTOCOL):
        return None
    kit_command: tuple[str, ...] = ("collab",)
    raw_command = env.get("OMNIGENT_KIT_COMMAND_JSON")
    if raw_command is not None and raw_command.strip():
        try:
            parsed_command = json.loads(raw_command)
        except json.JSONDecodeError:
            raise KitSessionHomeRefused("invalid_kit_session_home_config") from None
        if (
            not isinstance(parsed_command, list)
            or not parsed_command
            or not all(isinstance(part, str) and part for part in parsed_command)
        ):
            raise KitSessionHomeRefused("invalid_kit_session_home_config")
        kit_command = tuple(parsed_command)
    kit_env = _parse_optional_json_dict(env.get("OMNIGENT_KIT_ENV_JSON")) or {}
    raw_route_home = env.get("OMNIGENT_KIT_ROUTE_HOME", "").strip()
    route_home = Path(raw_route_home) if raw_route_home else None
    raw_obs = env.get("OMNIGENT_KIT_COMPLETION_OBSERVATIONS", "").strip()
    obs_path = (
        Path(raw_obs)
        if raw_obs
        else (route_home / "completion-observations.json" if route_home is not None else None)
    )
    relay_models_url = env.get("OMNIGENT_KIT_RELAY_MODELS_URL", "").strip() or None
    expected_host = env.get("OMNIGENT_KIT_HOST", "").strip() or None
    expected_pub = env.get("OMNIGENT_KIT_PUBLICATION_REVISION", "").strip() or None
    registered_pools = _parse_optional_json_dict(env.get("OMNIGENT_KIT_REGISTERED_POOLS_JSON"))
    codex_bin = env.get("OMNIGENT_KIT_CODEX_BIN", "").strip() or None
    return KitSessionHomeConfig(
        kit_command=kit_command,
        env=kit_env,
        completion_observations_path=obs_path,
        relay_models_url=relay_models_url,
        route_home=route_home,
        expected_host=expected_host,
        expected_publication_revision=expected_pub,
        registered_pools=registered_pools,
        codex_bin=codex_bin,
    )


@dataclass(frozen=True)
class KitLaunchPlan:
    """Validated result from ``collab router cx resolve`` for protocol 1."""

    host: str
    policy_revision: str
    readiness_generation: str
    launch_binding_ref: str
    provider: str
    kind: str
    isolated_official: bool
    model: str | None
    explicit: bool
    effective_limits: dict[str, object]
    session_home_protocols: tuple[int, ...]
    transition_required: bool
    transition_kind: str | None


@dataclass(frozen=True)
class KitSessionBinding:
    """Redacted per-bridge binding persisted beside ``state.json``."""

    session_id: str
    bridge_key: str
    launch_binding_ref: str
    session_home_protocol: int
    session_home_ref: str
    instance_id: str
    provider: str
    kind: str
    isolated_official: bool
    policy_revision: str
    readiness_generation: str
    host: str | None = None
    publication_revision: str | None = None
    thread_id: str | None = None
    last_completed_turn_id: str | None = None
    last_completion_sequence: int = 0
    effective_compaction: dict[str, int] | None = None
    compaction_models: list[dict[str, object]] | None = None
    schema: str = BINDING_SCHEMA

    def to_record(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema": self.schema,
            "session_id": self.session_id,
            "bridge_key": self.bridge_key,
            "launch_binding_ref": self.launch_binding_ref,
            "session_home_protocol": self.session_home_protocol,
            "session_home_ref": self.session_home_ref,
            "instance_id": self.instance_id,
            "provider": self.provider,
            "kind": self.kind,
            "isolated_official": self.isolated_official,
            "policy_revision": self.policy_revision,
            "readiness_generation": self.readiness_generation,
            "host": self.host,
            "publication_revision": self.publication_revision,
            "thread_id": self.thread_id,
            "last_completed_turn_id": self.last_completed_turn_id,
            "last_completion_sequence": self.last_completion_sequence,
            "effective_compaction": (
                dict(self.effective_compaction) if self.effective_compaction is not None else None
            ),
            "compaction_models": (
                [dict(entry) for entry in self.compaction_models]
                if self.compaction_models is not None
                else None
            ),
        }
        _assert_redacted(payload)
        return payload


@dataclass(frozen=True)
class LivePickerOwner:
    """Local continuity only. Never usable as a launch or private-home receipt."""

    session_id: str
    thread_id: str
    bridge_key: str
    instance_id: str
    launch_binding_ref: None = None
    session_home_ref: None = None


def legacy_picker_config(bridge_dir: Path) -> KitSessionHomeConfig | None:
    """Recognize the existing local Omnigent relay without enabling private launches."""
    config = _read_private_config_toml(codex_home_for_bridge_dir(bridge_dir))
    endpoint = config.get("openai_base_url")
    if (
        config.get("model_provider", "openai") == "openai"
        and isinstance(endpoint, str)
        and re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/codex/omnigent/?", endpoint)
    ):
        return KitSessionHomeConfig()
    return None


def live_picker_owner(bridge_dir: Path, state: CodexNativeBridgeState) -> LivePickerOwner | None:
    home = codex_home_for_bridge_dir(bridge_dir)
    if (
        has_kit_session_binding_marker(bridge_dir)
        or not _SESSION_HOME_KEY_RE.fullmatch(bridge_dir.name)
        or not _ordinary_directory(bridge_dir)
        or not _ordinary_directory(home)
        or Path(state.codex_home) != home
        or not state.socket_path
        or not state.thread_id
    ):
        return None
    try:
        info = home.stat()
        if not state.socket_path.startswith(("ws://", "wss://")):
            sock = Path(state.socket_path).lstat()
            if not stat.S_ISSOCK(sock.st_mode):
                return None
            transport = (state.socket_path, sock.st_dev, sock.st_ino)
        elif re.fullmatch(
            r"wss?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]+(?:/.*)?", state.socket_path
        ):
            transport = (state.socket_path, 0, 0)
        else:
            return None
    except OSError:
        return None
    key = (
        state.session_id,
        state.thread_id,
        transport,
        str(home),
        info.st_dev,
        info.st_ino,
    )
    return LivePickerOwner(
        state.session_id,
        state.thread_id,
        bridge_dir.name,
        "live_" + hashlib.sha256(repr(key).encode()).hexdigest(),
    )


@dataclass(frozen=True)
class PendingModelPickRecord:
    """Disk-backed explicit picker handoff. Never stores ``cxrouter_choice_id``."""

    pick_id: str
    session_id: str
    thread_id: str
    bridge_key: str
    instance_id: str
    launch_binding_ref: str | None
    session_home_ref: str | None
    source_provider: str
    previous_model: str
    model: str
    effort: str | None = None
    state: Literal["staged", "settings", "delivery", "rollback"] = "staged"
    input_id: str | None = None
    attempt_id: str | None = None
    turn_id: str | None = None
    previous_seen: float | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    schema: str = PENDING_PICK_SCHEMA
    wire_model: str | None = None
    previous_effort: str | None = None
    confirmed: bool = False
    reset_effort: bool = False

    def to_record(self) -> dict[str, object]:
        if "cxrouter_choice_id" in self.metadata:
            raise KitSessionHomeRefused("choice_marker_persistence_forbidden")
        payload: dict[str, object] = {
            "schema": self.schema,
            "pick_id": self.pick_id,
            "session_id": self.session_id,
            "thread_id": self.thread_id,
            "bridge_key": self.bridge_key,
            "instance_id": self.instance_id,
            "launch_binding_ref": self.launch_binding_ref,
            "session_home_ref": self.session_home_ref,
            "source_provider": self.source_provider,
            "previous_model": self.previous_model,
            "model": self.model,
            "effort": self.effort,
            "wire_model": self.wire_model,
            "previous_effort": self.previous_effort,
            "confirmed": self.confirmed,
            "reset_effort": self.reset_effort,
            "state": self.state,
            "input_id": self.input_id,
            "attempt_id": self.attempt_id,
            "turn_id": self.turn_id,
            "previous_seen": self.previous_seen,
            "metadata": dict(self.metadata),
        }
        _assert_redacted(payload)
        return payload


def _assert_redacted(payload: Mapping[str, object]) -> None:
    forbidden = _FORBIDDEN_PERSISTED_KEYS & set(payload.keys())
    if forbidden:
        raise KitSessionHomeRefused("forbidden_persisted_field")


def _atomic_write_private_json(path: Path, payload: Mapping[str, object]) -> None:
    _assert_redacted(payload)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _ordinary_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _merged_kit_env(
    config: KitSessionHomeConfig, *, codex_path: str | None = None
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _KIT_SAFE_ENV_KEYS}
    env.update(config.env)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    path_parts = [part for part in env.get("PATH", "").split(os.pathsep) if part]
    if os.name == "posix":
        for entry in _POSIX_SYSTEM_PATH_ENTRIES:
            if entry not in path_parts:
                path_parts.append(entry)
    env["PATH"] = os.pathsep.join(path_parts)
    if config.codex_bin is not None:
        env["CODEX_BIN"] = config.codex_bin
    elif codex_path is not None and "CODEX_BIN" not in config.env:
        env["CODEX_BIN"] = codex_path
    return env


def session_home_key_for_bridge_dir(bridge_dir: Path) -> str:
    """Validate that *bridge_dir* is an ordinary 32-hex bridge directory."""
    key = bridge_dir.name
    if not _SESSION_HOME_KEY_RE.fullmatch(key) or not _ordinary_directory(bridge_dir):
        raise KitSessionHomeRefused("session_home_mismatch")
    return key


def provision_session_home_lock(bridge_dir: Path) -> Path:
    """Provision the persistent empty owner-only ``KEY.cx-home.lock`` file."""
    if os.name != "posix":
        raise KitSessionHomeRefused("unsupported_session_home_protocol")
    key = session_home_key_for_bridge_dir(bridge_dir)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        locks_dir = bridge_dir.parent / ".locks"
        locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(locks_dir, 0o700)
        if not _ordinary_directory(locks_dir):
            raise KitSessionHomeRefused("session_home_mismatch")
        locks_stat = locks_dir.lstat()
        if locks_stat.st_uid != os.geteuid() or (locks_stat.st_mode & 0o077) != 0:
            raise KitSessionHomeRefused("session_home_mismatch")
        lock_path = locks_dir / f"{key}.cx-home.lock"
        fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size != 0
                or info.st_uid != os.geteuid()
                or (info.st_mode & 0o077) != 0
            ):
                raise KitSessionHomeRefused("session_home_mismatch")
        finally:
            os.close(fd)
        return lock_path


@contextlib.contextmanager
def session_home_preparation_lease(bridge_dir: Path) -> Iterator[Path]:
    """Hold a nonblocking exclusive flock on ``KEY.cx-home.lock`` during config writes."""
    if os.name != "posix":
        raise KitSessionHomeRefused("unsupported_session_home_protocol")
    lock_path = provision_session_home_lock(bridge_dir)
    fd = os.open(
        lock_path,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK,
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise KitSessionHomeRefused(
                "session_home_busy", refusal_class="conflict_or_mismatch"
            ) from None
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != 0
            or info.st_uid != os.geteuid()
            or (info.st_mode & 0o077) != 0
        ):
            raise KitSessionHomeRefused("session_home_mismatch")
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def sanitize_private_session_config(codex_home: Path) -> str:
    """Strip Kit-owned routing/auth keys, enforce ``0600``, and return final SHA-256."""
    if not _ordinary_directory(codex_home):
        raise KitSessionHomeRefused("session_home_mismatch")
    os.chmod(codex_home, 0o700)
    home_stat = codex_home.lstat()
    if home_stat.st_uid != os.geteuid() or (home_stat.st_mode & 0o077) != 0:
        raise KitSessionHomeRefused("session_home_mismatch")
    profile_journal = codex_home / ".omnigent-config-profile.toml"
    if profile_journal.exists() or profile_journal.is_symlink():
        try:
            profile_journal.unlink()
        except OSError:
            raise KitSessionHomeRefused("session_config_mismatch") from None
    config_path = codex_home / "config.toml"
    existing_text = ""
    if config_path.exists() or config_path.is_symlink():
        try:
            info = config_path.lstat()
        except OSError:
            raise KitSessionHomeRefused("session_config_mismatch") from None
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_size > _MAX_CONFIG_BYTES
        ):
            raise KitSessionHomeRefused("session_config_mismatch")
        try:
            existing_text = config_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise KitSessionHomeRefused("session_config_mismatch") from None
    try:
        doc = tomlkit.parse(existing_text)
    except TOMLKitError:
        raise KitSessionHomeRefused("session_config_mismatch") from None
    for key in list(doc.keys()):
        lowered = key.strip().lower()
        if (
            lowered in _FORBIDDEN_PRIVATE_CONFIG_KEYS
            or (lowered == "model_provider" and doc[key] != "openai")
            or (lowered == "cli_auth_credentials_store" and doc[key] != "file")
        ):
            del doc[key]
    raw = tomlkit.dumps(doc).encode("utf-8")
    if len(raw) > _MAX_CONFIG_BYTES:
        raise KitSessionHomeRefused("session_config_mismatch")
    fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(codex_home))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    final_info = config_path.lstat()
    if (
        not stat.S_ISREG(final_info.st_mode)
        or final_info.st_nlink != 1
        or final_info.st_uid != os.geteuid()
        or (final_info.st_mode & 0o077) != 0
        or final_info.st_size > _MAX_CONFIG_BYTES
    ):
        raise KitSessionHomeRefused("session_config_mismatch")
    digest = hashlib.sha256(raw).hexdigest()
    if not _SHA256_RE.fullmatch(digest):
        raise KitSessionHomeRefused("session_config_mismatch")
    return digest


def _is_forbidden_config_assignment(assignment: str) -> bool:
    key, _, _ = assignment.partition("=")
    cleaned = key.strip()
    if not cleaned:
        return False
    try:
        parsed = tomlkit.parse(f"{cleaned} = 1")
    except TOMLKitError:
        top = cleaned.split(".", 1)[0].strip().strip('"').strip("'").lower()
        return top in _FORBIDDEN_EXTRA_CONFIG_KEYS
    return any(str(top_key).strip().lower() in _FORBIDDEN_EXTRA_CONFIG_KEYS for top_key in parsed)


def sanitize_private_launch_extra_args(args: Sequence[str]) -> list[str]:
    """Strip model, profile, routing, auth, and ``sqlite_home`` overrides."""
    cleaned: list[str] = []
    index = 0
    total = len(args)
    while index < total:
        token = args[index]
        if token in {"-m", "--model", "-p", "--profile"}:
            index += 2
            continue
        if token.startswith(("--model=", "--profile=")) or (
            token.startswith(("-m", "-p")) and len(token) > 2
        ):
            index += 1
            continue
        if token in {"-c", "--config"}:
            if index + 1 < total:
                assignment = args[index + 1]
                if not _is_forbidden_config_assignment(assignment):
                    cleaned.extend((token, assignment))
                index += 2
                continue
            index += 1
            continue
        if token.startswith("--config="):
            assignment = token.split("=", 1)[1]
            if not _is_forbidden_config_assignment(assignment):
                cleaned.append(token)
            index += 1
            continue
        if token.startswith("-c") and len(token) > 2:
            assignment = token[3:] if token.startswith("-c=") else token[2:]
            if not _is_forbidden_config_assignment(assignment):
                cleaned.append(token)
            index += 1
            continue
        cleaned.append(token)
        index += 1
    return cleaned


def _extract_envelope_result(
    envelope: object, *, fallback_reason: str = "kit_cli_refused"
) -> dict[str, object]:
    if (
        not isinstance(envelope, dict)
        or envelope.get("ok") is not True
        or envelope.get("error") is not None
    ):
        err = envelope.get("error") if isinstance(envelope, dict) else None
        detail = err.get("detail") if isinstance(err, dict) else None
        reason = detail.get("reason") if isinstance(detail, dict) else None
        refusal_class = detail.get("refusal_class") if isinstance(detail, dict) else None
        raise KitSessionHomeRefused(
            reason if isinstance(reason, str) and reason else fallback_reason,
            refusal_class=refusal_class if isinstance(refusal_class, str) else None,
        )
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise KitSessionHomeRefused(fallback_reason)
    return result


async def invoke_kit_cli(
    config: KitSessionHomeConfig,
    *args: str,
    timeout_s: float = 15.0,
) -> dict[str, object]:
    """Run one Kit CLI subcommand in *config*'s environment and return its envelope."""
    if config.invoke_cli is not None:
        reply = await config.invoke_cli(*args)
        if not isinstance(reply, dict):
            raise KitSessionHomeRefused("kit_cli_invalid_response")
        return reply
    proc = await asyncio.create_subprocess_exec(
        *config.kit_command,
        *args,
        env=_merged_kit_env(config),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **_proc.spawn_kwargs(),
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(OSError):
                _proc.kill_tree(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise
    try:
        parsed = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise KitSessionHomeRefused("kit_cli_invalid_response") from None
    if not isinstance(parsed, dict):
        raise KitSessionHomeRefused("kit_cli_invalid_response")
    return parsed


def _parse_valid_binding(raw: object) -> KitSessionBinding | None:
    if not isinstance(raw, dict) or raw.get("schema") != BINDING_SCHEMA:
        return None
    session_id = raw.get("session_id")
    bridge_key = raw.get("bridge_key")
    launch_binding_ref = raw.get("launch_binding_ref")
    protocol = raw.get("session_home_protocol")
    session_home_ref = raw.get("session_home_ref")
    instance_id = raw.get("instance_id")
    provider = raw.get("provider")
    kind = raw.get("kind")
    isolated_official = raw.get("isolated_official")
    policy_revision = raw.get("policy_revision")
    readiness_generation = raw.get("readiness_generation")
    seq = raw.get("last_completion_sequence", 0)
    compaction = raw.get("effective_compaction")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(bridge_key, str)
        or not _SESSION_HOME_KEY_RE.fullmatch(bridge_key)
        or not isinstance(launch_binding_ref, str)
        or not _LAUNCH_BINDING_REF_RE.fullmatch(launch_binding_ref)
        or type(protocol) is not int
        or protocol != SESSION_HOME_PROTOCOL
        or not isinstance(session_home_ref, str)
        or not _SESSION_HOME_REF_RE.fullmatch(session_home_ref)
        or not isinstance(instance_id, str)
        or not _INSTANCE_ID_RE.fullmatch(instance_id)
        or not isinstance(provider, str)
        or not provider
        or not isinstance(kind, str)
        or not kind
        or not isinstance(isolated_official, bool)
        or not isinstance(policy_revision, str)
        or not policy_revision
        or not isinstance(readiness_generation, str)
        or not readiness_generation
        or type(seq) is not int
        or seq < 0
    ):
        return None
    parsed_compaction: dict[str, int] | None = None
    if isinstance(compaction, dict):
        validated = {
            k: v
            for k, v in compaction.items()
            if k in {"model_context_window", "model_auto_compact_token_limit"}
            and type(v) is int
            and v > 0
        }
        parsed_compaction = validated or None
    raw_models = raw.get("compaction_models")
    parsed_models: list[dict[str, object]] | None = None
    if isinstance(raw_models, list):
        reduced: list[dict[str, object]] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug")
            if not isinstance(slug, str) or not slug:
                continue
            reduced.append({k: item.get(k) for k in _COMPACTION_MODEL_KEYS if k in item})
        parsed_models = reduced or None
    host = raw.get("host")
    publication_revision = raw.get("publication_revision")
    thread_id = raw.get("thread_id")
    last_turn_id = raw.get("last_completed_turn_id")
    return KitSessionBinding(
        session_id=session_id,
        bridge_key=bridge_key,
        launch_binding_ref=launch_binding_ref,
        session_home_protocol=protocol,
        session_home_ref=session_home_ref,
        instance_id=instance_id,
        provider=provider,
        kind=kind,
        isolated_official=isolated_official,
        policy_revision=policy_revision,
        readiness_generation=readiness_generation,
        host=host if isinstance(host, str) and host else None,
        publication_revision=(
            publication_revision
            if isinstance(publication_revision, str) and publication_revision
            else None
        ),
        thread_id=thread_id if isinstance(thread_id, str) and thread_id else None,
        last_completed_turn_id=(
            last_turn_id if isinstance(last_turn_id, str) and last_turn_id else None
        ),
        last_completion_sequence=seq,
        effective_compaction=parsed_compaction,
        compaction_models=parsed_models,
    )


def has_kit_session_binding_marker(bridge_dir: Path) -> bool:
    """Return ``True`` if *bridge_dir* carries any Kit binding file or home lock marker."""
    binding_path = bridge_dir / _BINDING_FILE
    if binding_path.exists() or binding_path.is_symlink():
        return True
    if _SESSION_HOME_KEY_RE.fullmatch(bridge_dir.name):
        lock_path = bridge_dir.parent / ".locks" / f"{bridge_dir.name}.cx-home.lock"
        if lock_path.exists() or lock_path.is_symlink():
            return True
    return False


def read_kit_session_binding(bridge_dir: Path) -> KitSessionBinding | None:
    """Read persisted redacted session-home binding, or ``None`` if absent/invalid."""
    path = bridge_dir / _BINDING_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    binding = _parse_valid_binding(raw)
    if binding is None or (
        _SESSION_HOME_KEY_RE.fullmatch(bridge_dir.name) and binding.bridge_key != bridge_dir.name
    ):
        return None
    return binding


def write_kit_session_binding(bridge_dir: Path, binding: KitSessionBinding) -> None:
    """Persist redacted session-home binding atomically with mode ``0600``."""
    with _bridge_state_lock(bridge_dir):
        _atomic_write_private_json(bridge_dir / _BINDING_FILE, binding.to_record())


def verified_resume_model(bridge_dir: Path, session_id: str, thread_id: str) -> str | None:
    """Resume the last application-confirmed model before consuming a picker override."""
    binding = read_kit_session_binding(bridge_dir)
    if binding is None:
        raise KitSessionHomeRefused("session_binding_missing")
    if binding.session_id != session_id or binding.thread_id != thread_id:
        raise KitSessionHomeRefused("resume_thread_mismatch")
    current = read_unmirrored_codex_settings(bridge_dir).get("model") or read_codex_config_model(
        bridge_dir
    )
    pending = read_pending_model_pick(bridge_dir)
    if pending is not None:
        if (
            pending.session_id != session_id
            or pending.thread_id != thread_id
            or pending.bridge_key != binding.bridge_key
            or pending.launch_binding_ref != binding.launch_binding_ref
            or pending.session_home_ref != binding.session_home_ref
            or current not in (pending.previous_model, pending.model)
        ):
            raise KitSessionHomeRefused("resume_thread_mismatch")
        if pending.confirmed:
            if pending.turn_id != binding.last_completed_turn_id:
                raise KitSessionHomeRefused("resume_history_unverified")
            # The receipt precedes the route and config writes. Either may
            # still name the former provider after an interrupted settlement.
            return pending.model
        if current != pending.previous_model:
            raise KitSessionHomeRefused("resume_thread_mismatch")
        if pending.state == "staged" and not binding.last_completed_turn_id:
            raise KitSessionHomeRefused("resume_history_unverified")
    return current


def publish_verified_resume(
    bridge_dir: Path, previous: KitSessionBinding, candidate: KitSessionBinding
) -> None:
    """Install a ready incarnation only after the native resume verified its history."""
    with _bridge_state_lock(bridge_dir):
        if (
            read_kit_session_binding(bridge_dir) != previous
            or previous.session_id != candidate.session_id
            or previous.thread_id != candidate.thread_id
            or previous.last_completed_turn_id != candidate.last_completed_turn_id
            or previous.launch_binding_ref != candidate.launch_binding_ref
            or previous.session_home_ref != candidate.session_home_ref
            or previous.bridge_key != candidate.bridge_key
            or previous.host != candidate.host
            or previous.instance_id == candidate.instance_id
            or (previous.isolated_official and not candidate.isolated_official)
        ):
            raise KitSessionHomeRefused("resume_binding_changed")
        _atomic_write_private_json(bridge_dir / _BINDING_FILE, candidate.to_record())


def record_kit_completed_turn(bridge_dir: Path, thread_id: str, turn_id: str) -> None:
    """Record the latest completed turn ID on an existing protocol 1 binding."""
    if not thread_id or not turn_id:
        return
    path = bridge_dir / _BINDING_FILE
    if not path.is_file():
        return
    with _bridge_state_lock(bridge_dir):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        binding = _parse_valid_binding(raw)
        if binding is None:
            return
        if binding.thread_id is not None and binding.thread_id != thread_id:
            return
        updated = replace(binding, thread_id=thread_id, last_completed_turn_id=turn_id)
        _atomic_write_private_json(path, updated.to_record())


def _parse_valid_pending_pick(raw: object) -> PendingModelPickRecord | None:
    if not isinstance(raw, dict) or raw.get("schema") != PENDING_PICK_SCHEMA:
        return None
    state = raw.get("state")
    metadata = raw.get("metadata")
    if (
        state not in {"staged", "settings", "delivery", "rollback"}
        or not isinstance(metadata, dict)
        or "cxrouter_choice_id" in metadata
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())
    ):
        return None
    required = (
        "pick_id",
        "session_id",
        "thread_id",
        "bridge_key",
        "instance_id",
        "source_provider",
        "previous_model",
        "model",
    )
    if not all(isinstance(raw.get(k), str) and raw.get(k) for k in required):
        return None
    launch = raw.get("launch_binding_ref")
    home = raw.get("session_home_ref")
    if not (isinstance(launch, str) and launch and isinstance(home, str) and home):
        if (
            launch is not None
            or home is not None
            or not re.fullmatch("live_[0-9a-f]{64}", str(raw["instance_id"]))
        ):
            return None
    previous_seen = raw.get("previous_seen")
    if previous_seen is not None and type(previous_seen) not in (float, int):
        return None
    effort = raw.get("effort")
    previous_effort = raw.get("previous_effort")
    wire_model = raw.get("wire_model")
    confirmed = raw.get("confirmed", False)
    if type(confirmed) is not bool or (
        confirmed
        and (
            state != "delivery"
            or not all(
                isinstance(raw.get(k), str) and raw.get(k)
                for k in ("turn_id", "input_id", "attempt_id")
            )
        )
    ):
        return None
    if wire_model is not None and (
        not isinstance(wire_model, str)
        or not _PROVIDER_RE.fullmatch(wire_model.partition("/")[0])
        or wire_model.partition("/")[2] != str(raw["model"]).partition("/")[2]
        or wire_model.startswith("cxrouter/")
        or str(raw["model"]).startswith("cxrouter/")
    ):
        return None
    input_id = raw.get("input_id")
    attempt_id = raw.get("attempt_id")
    turn_id = raw.get("turn_id")
    return PendingModelPickRecord(
        pick_id=str(raw["pick_id"]),
        session_id=str(raw["session_id"]),
        thread_id=str(raw["thread_id"]),
        bridge_key=str(raw["bridge_key"]),
        instance_id=str(raw["instance_id"]),
        launch_binding_ref=launch,
        session_home_ref=home,
        previous_seen=previous_seen,
        source_provider=str(raw["source_provider"]),
        previous_model=str(raw["previous_model"]),
        model=str(raw["model"]),
        effort=effort if isinstance(effort, str) and effort else None,
        previous_effort=previous_effort
        if isinstance(previous_effort, str) and previous_effort
        else None,
        wire_model=wire_model,
        confirmed=confirmed,
        reset_effort=raw.get("reset_effort") is True,
        state=state,
        input_id=input_id if isinstance(input_id, str) and input_id else None,
        attempt_id=attempt_id if isinstance(attempt_id, str) and attempt_id else None,
        turn_id=turn_id if isinstance(turn_id, str) and turn_id else None,
        metadata=dict(metadata),
    )


def read_pending_model_pick(bridge_dir: Path) -> PendingModelPickRecord | None:
    """Read persisted explicit picker handoff, or ``None`` if absent/invalid."""
    path = bridge_dir / _PENDING_PICK_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _parse_valid_pending_pick(raw)


def pending_pick_matches_session_home(
    record: PendingModelPickRecord,
    binding: KitSessionBinding | LivePickerOwner,
    state: CodexNativeBridgeState,
) -> bool:
    """Return ``True`` when *record* belongs to the same private session home and thread."""
    return (
        record.session_id == binding.session_id
        and record.session_id == state.session_id
        and record.thread_id == state.thread_id
        and binding.thread_id in (None, state.thread_id)
        and (not isinstance(binding, LivePickerOwner) or record.instance_id == binding.instance_id)
        and record.bridge_key == binding.bridge_key
        and record.launch_binding_ref == binding.launch_binding_ref
        and record.session_home_ref == binding.session_home_ref
    )


def pending_pick_matches_instance(
    record: PendingModelPickRecord,
    binding: KitSessionBinding | LivePickerOwner,
    state: CodexNativeBridgeState,
) -> bool:
    """Return ``True`` when *record* matches the exact live launch incarnation."""
    return (
        pending_pick_matches_session_home(record, binding, state)
        and record.instance_id == binding.instance_id
    )


def pending_pick_is_locked_or_unresolved(record: PendingModelPickRecord | None) -> bool:
    """Return ``True`` if a pending pick is claimed or awaiting reconciliation."""
    return record is not None and (
        record.state in {"settings", "delivery", "rollback"}
        or (record.state == "staged" and record.input_id is not None)
    )


def stage_pending_model_pick(
    bridge_dir: Path, record: PendingModelPickRecord, *, expected_pick_id: str | None = None
) -> bool:
    """Atomically stage *record* unless a pick is already claimed or unresolved."""
    with _bridge_state_lock(bridge_dir):
        current = read_pending_model_pick(bridge_dir)
        if (
            pending_pick_is_locked_or_unresolved(current)
            or (current.pick_id if current else None) != expected_pick_id
        ):
            return False
        _atomic_write_private_json(bridge_dir / _PENDING_PICK_FILE, record.to_record())
        return True


def claim_pending_model_pick(
    bridge_dir: Path, *, pick_id: str, input_id: str, attempt_id: str
) -> PendingModelPickRecord | None:
    """Atomically claim a matching staged pick for exactly one input and attempt."""
    with _bridge_state_lock(bridge_dir):
        current = read_pending_model_pick(bridge_dir)
        if current is None or current.pick_id != pick_id or current.state != "staged":
            return None
        unclaimed = current.input_id is None and current.attempt_id is None
        same_owner = current.input_id == input_id and current.attempt_id == attempt_id
        if not (unclaimed or same_owner):
            return None
        claimed = replace(current, input_id=input_id, attempt_id=attempt_id)
        _atomic_write_private_json(bridge_dir / _PENDING_PICK_FILE, claimed.to_record())
        return claimed


def transition_pending_model_pick(
    bridge_dir: Path,
    record: PendingModelPickRecord,
    *,
    expected_states: Collection[str],
    expected_input_id: str | None = None,
    expected_attempt_id: str | None = None,
) -> bool:
    """Atomically update *record* only if on-disk pick ID, state, and owner match."""
    with _bridge_state_lock(bridge_dir):
        current = read_pending_model_pick(bridge_dir)
        if (
            current is None
            or current.pick_id != record.pick_id
            or current.confirmed
            or current.state not in expected_states
            or (expected_input_id is not None and current.input_id != expected_input_id)
            or (expected_attempt_id is not None and current.attempt_id != expected_attempt_id)
        ):
            return False
        _atomic_write_private_json(bridge_dir / _PENDING_PICK_FILE, record.to_record())
        return True


def write_pending_model_pick(bridge_dir: Path, record: PendingModelPickRecord) -> None:
    """Persist explicit picker handoff atomically with mode ``0600``."""
    with _bridge_state_lock(bridge_dir):
        _atomic_write_private_json(bridge_dir / _PENDING_PICK_FILE, record.to_record())


def cancel_observed_pending_model_pick(bridge_dir: Path, *, expected_pick_id: str | None) -> bool:
    """Cancel only the exact unclaimed staged pick observed before lookup (never None->new)."""
    path = bridge_dir / _PENDING_PICK_FILE
    with _bridge_state_lock(bridge_dir):
        current = read_pending_model_pick(bridge_dir)
        if current is None:
            return True
        if (
            expected_pick_id is None
            or current.pick_id != expected_pick_id
            or pending_pick_is_locked_or_unresolved(current)
        ):
            return False
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return True


def clear_pending_model_pick(
    bridge_dir: Path,
    *,
    pick_id: str | None = None,
    expected_state: str | None = None,
    expected_input_id: str | None = None,
    expected_attempt_id: str | None = None,
    only_if_unclaimed_staged: bool = False,
) -> bool:
    """Remove the persisted explicit picker handoff when allowed."""
    path = bridge_dir / _PENDING_PICK_FILE
    with _bridge_state_lock(bridge_dir):
        current = read_pending_model_pick(bridge_dir)
        if only_if_unclaimed_staged:
            if current is None:
                return True
            if pending_pick_is_locked_or_unresolved(current):
                return False
            if pick_id is not None and current.pick_id != pick_id:
                return False
        else:
            if current is None:
                return pick_id is None
            if (
                (pick_id is not None and current.pick_id != pick_id)
                or (expected_state is not None and current.state != expected_state)
                or (expected_input_id is not None and current.input_id != expected_input_id)
                or (expected_attempt_id is not None and current.attempt_id != expected_attempt_id)
            ):
                return False
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return True


async def query_kit_thread_route(
    config: KitSessionHomeConfig,
    thread_id: str,
    *,
    require_row: bool = True,
) -> str | None:
    """Return the verified Kit route for *thread_id*, failing closed on errors."""
    try:
        envelope = await invoke_kit_cli(
            config, "cxrouter", "threads", "--thread", thread_id, "--json"
        )
    except OSError:
        # A missing executable or a timed-out probe cannot attest this thread.
        raise KitSessionHomeRefused("cannot_verify_thread_route") from None
    rows = (
        envelope.get("result")
        if envelope.get("ok") is True and envelope.get("error") is None
        else None
    )
    if not isinstance(rows, list):
        raise KitSessionHomeRefused("cannot_verify_thread_route")
    if not rows:
        if require_row:
            raise KitSessionHomeRefused("cannot_verify_thread_route")
        return None
    row = rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else None
    if (
        row is None
        or row.get("thread_id") != thread_id
        or not (row.get("accepted") == 1 or row.get("seeded") == 1)
    ):
        raise KitSessionHomeRefused("cannot_verify_thread_route")
    route = row.get("route")
    if not isinstance(route, str) or not route:
        raise KitSessionHomeRefused("cannot_verify_thread_route")
    return route


def validate_cross_provider_target(
    *,
    source_provider: str,
    previous_model: str,
    target_model: str,
    prior_alias_verified: bool = False,
) -> bool:
    """Validate explicit choices, including pinning in place and returning to Auto."""
    target_provider, sep, model_name = target_model.partition("/")
    if not sep or not target_provider:
        return False
    prev_provider, prev_sep, prev_name = previous_model.partition("/")
    return bool(
        _PROVIDER_RE.fullmatch(target_provider)
        and _MODEL_NAME_RE.fullmatch(model_name)
        and _PROVIDER_RE.fullmatch(source_provider)
        and _MODEL_NAME_RE.fullmatch(prev_name if prev_sep else previous_model)
        and (
            not prev_sep or prev_provider in {"cxrouter", source_provider} or prior_alias_verified
        )
    )


async def resolve_kit_session_launch(
    config: KitSessionHomeConfig,
    *,
    model: str | None,
    bridge_dir: Path,
    thread_id: str | None = None,
    saved_binding: KitSessionBinding | None = None,
) -> KitLaunchPlan:
    """Resolve a protocol 1 session launch and fail closed on identity drift."""
    session_home_key_for_bridge_dir(bridge_dir)
    if thread_id is not None and (
        saved_binding is None
        or not saved_binding.launch_binding_ref
        or not saved_binding.session_home_ref
    ):
        raise KitSessionHomeRefused("session_binding_missing")
    args = ["router", "cx", "resolve", "--zone", "omnigent", "--harness", "codex-native", "--json"]
    if config.route_home is not None:
        args.extend(("--route-home", str(config.route_home)))
    if model is not None:
        args.extend(("--model", model))
    if thread_id is not None and saved_binding is not None:
        args.extend(
            (
                "--thread-id",
                thread_id,
                "--current-launch-binding-ref",
                saved_binding.launch_binding_ref,
            )
        )
    envelope = await invoke_kit_cli(config, *args)
    result = _extract_envelope_result(envelope, fallback_reason="resolve_refused")
    raw_protocols = result.get("session_home_protocols")
    if not isinstance(raw_protocols, list) or not any(
        type(p) is int and p == SESSION_HOME_PROTOCOL for p in raw_protocols
    ):
        raise KitSessionHomeRefused("unsupported_session_home_protocol")
    resolved = result.get("resolved")
    if not isinstance(resolved, dict):
        raise KitSessionHomeRefused("resolve_refused")
    policy_revision = result.get("policy_revision")
    readiness_generation = result.get("readiness_generation")
    launch_binding_ref = resolved.get("launch_binding_ref")
    provider = resolved.get("provider")
    kind = resolved.get("kind")
    launch_scope = result.get("launch_scope")
    host = (
        launch_scope.get("host")
        if isinstance(launch_scope, dict) and isinstance(launch_scope.get("host"), str)
        else config.expected_host
    )
    if (
        not isinstance(policy_revision, str)
        or not policy_revision
        or not isinstance(readiness_generation, str)
        or not readiness_generation
        or not isinstance(launch_binding_ref, str)
        or not _LAUNCH_BINDING_REF_RE.fullmatch(launch_binding_ref)
        or not isinstance(provider, str)
        or not provider
        or not isinstance(kind, str)
        or not kind
    ):
        raise KitSessionHomeRefused("resolve_refused")
    transition = result.get("transition") if isinstance(result.get("transition"), dict) else {}
    transition_required = bool(transition.get("required"))
    transition_kind = transition.get("kind") if isinstance(transition.get("kind"), str) else None
    if (
        saved_binding is not None
        and thread_id is not None
        and (transition_required or launch_binding_ref != saved_binding.launch_binding_ref)
    ):
        raise KitSessionHomeRefused(
            "cross_identity_resume_refused", refusal_class="conflict_or_mismatch"
        )
    binding_ref = resolved.get("binding_ref")
    isolated_official = bool(resolved.get("isolated_official")) or (
        kind == "official" and isinstance(binding_ref, str) and bool(binding_ref)
    )
    effective_model = resolved.get("effective_model")
    if not isinstance(effective_model, str) or not effective_model:
        effective_model = (
            resolved.get("model") if isinstance(resolved.get("model"), str) else model
        )
    limits = resolved.get("effective_limits")
    return KitLaunchPlan(
        host=host if isinstance(host, str) and host else "",
        policy_revision=policy_revision,
        readiness_generation=readiness_generation,
        launch_binding_ref=launch_binding_ref,
        provider=provider,
        kind=kind,
        isolated_official=isolated_official,
        model=effective_model,
        explicit=bool(resolved.get("explicit")),
        effective_limits=dict(limits) if isinstance(limits, dict) else {},
        session_home_protocols=tuple(p for p in raw_protocols if type(p) is int),
        transition_required=transition_required,
        transition_kind=transition_kind,
    )


def _create_private_control_file(bridge_dir: Path) -> Path:
    path = bridge_dir / f"cx-launch-{uuid.uuid4().hex}.events"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    return path


def _read_control_events(path: Path) -> list[dict[str, object]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: list[dict[str, object]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def sanitize_private_launch_config_overrides(overrides: Sequence[str]) -> list[str]:
    """Return only safe ``-c`` key=value overrides that Kit allows before ``app-server``."""
    return [
        item for item in overrides if "=" in item and not _is_forbidden_config_assignment(item)
    ]


class KitManagedAppServerLaunch:
    """Supervises one Kit protocol 1 ``launch-stdio --listen ws://...`` child."""

    def __init__(
        self,
        *,
        config: KitSessionHomeConfig,
        bridge_dir: Path,
        plan: KitLaunchPlan,
        config_sha256: str,
        listen_url: str,
        codex_path: str,
        config_overrides: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        thread_id: str | None = None,
        saved_binding: KitSessionBinding | None = None,
    ) -> None:
        self._config = config
        self._bridge_dir = bridge_dir
        self._plan = plan
        self._config_sha256 = config_sha256
        self._listen_url = listen_url
        self._codex_path = codex_path
        self._config_overrides = sanitize_private_launch_config_overrides(config_overrides)
        self._extra_args = sanitize_private_launch_extra_args(extra_args)
        self._thread_id = thread_id
        self._saved_binding = saved_binding
        self.proc: asyncio.subprocess.Process | None = None
        self.control_file: Path | None = None
        self.ready_event: dict[str, object] | None = None
        self.exit_event: dict[str, object] | None = None

    async def start(self) -> dict[str, object]:
        bridge_key = session_home_key_for_bridge_dir(self._bridge_dir)
        if not _SHA256_RE.fullmatch(self._config_sha256):
            raise KitSessionHomeRefused("session_config_mismatch")
        resuming = self._thread_id is not None
        if resuming and (
            self._saved_binding is None
            or not self._saved_binding.session_home_ref
            or not self._saved_binding.launch_binding_ref
        ):
            raise KitSessionHomeRefused("session_binding_missing")
        cli_expected_launch_binding_ref = (
            self._saved_binding.launch_binding_ref
            if resuming and self._saved_binding is not None
            else (self._plan.launch_binding_ref if self._plan.isolated_official else None)
        )
        expected_ready_binding_ref = (
            cli_expected_launch_binding_ref or self._plan.launch_binding_ref
        )
        control_file = _create_private_control_file(self._bridge_dir)
        self.control_file = control_file
        args = [
            *self._config.kit_command,
            "router",
            "cx",
            "launch-stdio",
            "--zone",
            "omnigent",
            "--harness",
            "codex-native",
        ]
        if self._config.route_home is not None:
            args.extend(("--route-home", str(self._config.route_home)))
        if self._plan.model is not None:
            args.extend(("--model", self._plan.model))
        args.extend(
            (
                "--control-protocol",
                "1",
                "--control-file",
                str(control_file),
                "--ready-timeout-s",
                str(self._config.ready_timeout_s),
                "--session-home-protocol",
                "1",
                "--session-home-key",
                bridge_key,
                "--expected-config-sha256",
                self._config_sha256,
                "--expected-policy-revision",
                self._plan.policy_revision,
                "--expected-readiness-generation",
                self._plan.readiness_generation,
            )
        )
        if cli_expected_launch_binding_ref is not None:
            args.extend(("--expected-launch-binding-ref", cli_expected_launch_binding_ref))
        if resuming and self._thread_id is not None and self._saved_binding is not None:
            args.extend(
                (
                    "--thread-id",
                    self._thread_id,
                    "--expected-session-home-ref",
                    self._saved_binding.session_home_ref,
                )
            )
        override_args: list[str] = []
        for override in self._config_overrides:
            override_args.extend(("-c", override))
        args.extend(
            (
                "--json",
                "--",
                *override_args,
                "app-server",
                "--listen",
                self._listen_url,
                *self._extra_args,
            )
        )
        env = _merged_kit_env(self._config, codex_path=self._codex_path)
        proc = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **_proc.spawn_kwargs(),
        )
        self.proc = proc
        deadline = (
            asyncio.get_running_loop().time()
            + self._config.ready_timeout_s
            + self._config.cleanup_slack_s
        )
        try:
            while True:
                events = _read_control_events(control_file)
                for event in events:
                    kind = event.get("event")
                    if kind == "refused":
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        raise KitSessionHomeRefused(
                            str(event.get("reason") or "launch_refused"),
                            refusal_class=(
                                str(event["refusal_class"])
                                if isinstance(event.get("refusal_class"), str)
                                else None
                            ),
                            cleanup_confirmed=event.get("cleanup_confirmed") is True,
                            thread_preserved=event.get("thread_preserved", True) is True,
                        )
                    if kind == "ready":
                        self._validate_ready_event(event, expected_ready_binding_ref)
                        self.ready_event = event
                        return event
                if proc.returncode is not None:
                    raise KitSessionHomeRefused("child_exited_before_ready")
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise KitSessionHomeRefused("ready_timeout")
                await asyncio.sleep(min(_EVENT_POLL_S, remaining))
        except BaseException:
            await self.close()
            raise

    def _validate_ready_event(
        self,
        event: Mapping[str, object],
        expected_launch_binding_ref: str | None,
    ) -> None:
        if (
            event.get("schema") != LAUNCH_EVENT_SCHEMA
            or event.get("session_home_protocol") != SESSION_HOME_PROTOCOL
        ):
            raise KitSessionHomeRefused("unsupported_session_home_protocol")
        session_home_ref = event.get("session_home_ref")
        instance_id = event.get("instance_id")
        launch_binding_ref = event.get("launch_binding_ref")
        if (
            not isinstance(session_home_ref, str)
            or not _SESSION_HOME_REF_RE.fullmatch(session_home_ref)
            or not isinstance(instance_id, str)
            or not _INSTANCE_ID_RE.fullmatch(instance_id)
            or not isinstance(launch_binding_ref, str)
            or not _LAUNCH_BINDING_REF_RE.fullmatch(launch_binding_ref)
        ):
            raise KitSessionHomeRefused("session_profile_unverified")
        if (
            expected_launch_binding_ref is not None
            and launch_binding_ref != expected_launch_binding_ref
        ):
            raise KitSessionHomeRefused("launch_binding_mismatch")
        if self._plan.isolated_official or (
            self._saved_binding is not None and self._saved_binding.isolated_official
        ):
            handshake = event.get("handshake")
            if (
                not isinstance(handshake, dict)
                or handshake.get("account_verified") is not True
                or event.get("readiness_generation") != self._plan.readiness_generation
                or event.get("policy_revision") != self._plan.policy_revision
            ):
                raise KitSessionHomeRefused("session_profile_unverified")
        if self._saved_binding is not None and self._thread_id is not None:
            if session_home_ref != self._saved_binding.session_home_ref:
                raise KitSessionHomeRefused("session_home_mismatch")
            if instance_id == self._saved_binding.instance_id:
                raise KitSessionHomeRefused("session_profile_unverified")

    async def close(self, *, timeout_s: float = _DEFAULT_CLOSE_TIMEOUT_S) -> bool:
        """Stop the Kit launcher, confirm clean exit, and remove only the event file."""
        proc = self.proc
        confirmed = True
        if proc is not None and proc.returncode is None:
            confirmed = False
            with contextlib.suppress(OSError):
                proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout_s)
            except TimeoutError:
                with contextlib.suppress(OSError):
                    _proc.terminate_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(OSError):
                        _proc.kill_tree(proc)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
        if self.control_file is not None:
            events = _read_control_events(self.control_file)
            for event in reversed(events):
                if event.get("event") == "exit":
                    self.exit_event = event
                    confirmed = event.get("cleanup_confirmed") is True
                    break
            with contextlib.suppress(FileNotFoundError):
                self.control_file.unlink()
            self.control_file = None
        if proc is not None and proc.returncode is not None and self.exit_event is not None:
            confirmed = self.exit_event.get("cleanup_confirmed") is True
        elif proc is not None and proc.returncode is None:
            confirmed = False
        return confirmed


def build_binding_from_ready(
    *,
    session_id: str,
    bridge_dir: Path,
    plan: KitLaunchPlan,
    ready_event: Mapping[str, object],
    thread_id: str | None = None,
    previous: KitSessionBinding | None = None,
    publication_revision: str | None = None,
) -> KitSessionBinding:
    """Construct the redacted binding to persist once Kit emits ``ready``."""
    bridge_key = session_home_key_for_bridge_dir(bridge_dir)
    keep_history = previous is not None and (
        thread_id is None or previous.thread_id in {None, thread_id}
    )
    handshake = ready_event.get("handshake")
    account_verified = isinstance(handshake, Mapping) and handshake.get("account_verified") is True
    return KitSessionBinding(
        session_id=session_id,
        bridge_key=bridge_key,
        launch_binding_ref=str(ready_event["launch_binding_ref"]),
        session_home_protocol=SESSION_HOME_PROTOCOL,
        session_home_ref=str(ready_event["session_home_ref"]),
        instance_id=str(ready_event["instance_id"]),
        provider=str(ready_event.get("provider") or plan.provider),
        kind=str(ready_event.get("kind") or plan.kind),
        isolated_official=plan.isolated_official or account_verified,
        policy_revision=str(ready_event.get("policy_revision") or plan.policy_revision),
        readiness_generation=str(
            ready_event.get("readiness_generation") or plan.readiness_generation
        ),
        host=plan.host or (previous.host if previous is not None else None),
        publication_revision=(
            publication_revision
            or (previous.publication_revision if previous is not None else None)
        ),
        thread_id=thread_id
        or (previous.thread_id if keep_history and previous is not None else None),
        last_completed_turn_id=(
            previous.last_completed_turn_id if keep_history and previous is not None else None
        ),
        last_completion_sequence=(
            previous.last_completion_sequence if keep_history and previous is not None else 0
        ),
        effective_compaction=(
            dict(previous.effective_compaction)
            if keep_history and previous is not None and previous.effective_compaction is not None
            else None
        ),
        compaction_models=(
            [dict(entry) for entry in previous.compaction_models]
            if keep_history and previous is not None and previous.compaction_models is not None
            else None
        ),
    )


def read_completion_observations_snapshot(path: Path) -> dict[str, object] | None:
    """Safely load ``completion-observations.json``; return ``None`` on error."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _read_private_config_toml(codex_home: Path) -> dict[str, object]:
    import tomllib

    try:
        raw = (codex_home / "config.toml").read_text(encoding="utf-8")
        doc = tomllib.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


async def _fetch_loopback_models(base_url: str, path: str, headers: Mapping[str, str]) -> object:
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise KitSessionHomeRefused("untrusted_models_endpoint")
    url = urljoin(base_url, path)
    resolved = urlsplit(url)
    if resolved.scheme != parsed.scheme or resolved.netloc != parsed.netloc:
        raise KitSessionHomeRefused("untrusted_models_endpoint")
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(url, headers=dict(headers))
        response.raise_for_status()
        return response.json()


def restore_verified_kit_context_catalog(bridge_dir: Path) -> bool:
    """Rebuild ``context_catalog.json`` from the verified binding when present."""
    with _bridge_state_lock(bridge_dir):
        binding = read_kit_session_binding(bridge_dir)
        if binding is None or binding.effective_compaction is None:
            return False
        if binding.compaction_models:
            write_codex_context_catalog(
                bridge_dir, {"models": [dict(entry) for entry in binding.compaction_models]}
            )
        return True


def _publish_verified_compaction_if_idle(
    bridge_dir: Path,
    expected_binding: KitSessionBinding,
    expected_state: CodexNativeBridgeState,
    updated_binding: KitSessionBinding,
    catalog_models: list[dict[str, object]] | None,
) -> bool:
    """Atomically publish binding and catalog under one lock if monotonic and idle."""
    with _bridge_state_lock(bridge_dir):
        current_binding = read_kit_session_binding(bridge_dir)
        current_state = read_bridge_state(bridge_dir)
        if (
            current_binding is None
            or (
                current_binding.session_id,
                current_binding.bridge_key,
                current_binding.instance_id,
                current_binding.launch_binding_ref,
                current_binding.session_home_ref,
                current_binding.last_completed_turn_id,
            )
            != (
                expected_binding.session_id,
                expected_binding.bridge_key,
                expected_binding.instance_id,
                expected_binding.launch_binding_ref,
                expected_binding.session_home_ref,
                expected_binding.last_completed_turn_id,
            )
            or updated_binding.last_completion_sequence <= current_binding.last_completion_sequence
            or current_state is None
            or current_state.session_id != expected_state.session_id
            or current_state.thread_id != expected_state.thread_id
            or current_state.active_turn_revision != expected_state.active_turn_revision
            or current_state.active_turn_id is not None
            or current_state.pending_shell_command_id is not None
            or current_state.active_shell_turn_id is not None
        ):
            return False
        _atomic_write_private_json(bridge_dir / _BINDING_FILE, updated_binding.to_record())
        if catalog_models:
            write_codex_context_catalog(bridge_dir, {"models": catalog_models})
        return True


async def refresh_compaction_after_turn(
    bridge_dir: Path,
    *,
    client: CodexAppServerClient,
    config: KitSessionHomeConfig,
    status: str,
    model: str,
    now: float | None = None,
    route_identities: Mapping[str, str] | None = None,
) -> dict[str, int] | None:
    """Verify completed provider attribution and refresh idle thread compaction limits."""
    import time

    binding = read_kit_session_binding(bridge_dir)
    state = read_bridge_state(bridge_dir)
    if (
        binding is None
        or state is None
        or not isinstance(binding.last_completed_turn_id, str)
        or not binding.last_completed_turn_id
        or state.session_id != binding.session_id
        or state.active_turn_id is not None
        or state.pending_shell_command_id is not None
        or state.active_shell_turn_id is not None
        or not verify_kit_bridge_instance(bridge_dir, binding, state, client)
    ):
        return None
    obs_path = config.completion_observations_path
    if obs_path is None:
        return None
    snapshot = await asyncio.to_thread(read_completion_observations_snapshot, obs_path)
    if snapshot is None:
        return None
    expected_host = config.expected_host or binding.host
    expected_pub = config.expected_publication_revision or binding.publication_revision
    if not expected_host or not expected_pub:
        return None
    raw_identities = route_identities or snapshot.get("route_identities")
    if not isinstance(raw_identities, Mapping):
        return None
    identities = {
        str(k): str(v)
        for k, v in raw_identities.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    scope = CompletionScope(
        host=expected_host,
        policy_revision=binding.policy_revision,
        publication_revision=expected_pub,
        sequence=binding.last_completion_sequence,
        thread_id=state.thread_id,
        model=model,
        identities=identities,
        registered_pools=config.registered_pools,
    )
    current_time = time.time() if now is None else now
    provider = scope.completed_provider(snapshot, now=current_time, status=status)
    if provider is None:
        return None
    rows = snapshot.get("rows")
    if not isinstance(rows, list):
        return None
    thread_key = hashlib.sha256(state.thread_id.encode()).hexdigest()
    matches = [
        row for row in rows if isinstance(row, dict) and row.get("thread_key") == thread_key
    ]
    if len(matches) != 1:
        return None
    row = matches[0]
    row_seq = row.get("sequence")
    if type(row_seq) is not int:
        return None

    async def _fetch(path: str, headers: dict[str, str]) -> object:
        if config.fetch_models is not None:
            return await config.fetch_models(path, headers)
        if not config.relay_models_url:
            raise KitSessionHomeRefused("models_endpoint_unconfigured")
        return await _fetch_loopback_models(config.relay_models_url, path, headers)

    codex_home = codex_home_for_bridge_dir(bridge_dir)
    toml_config = await asyncio.to_thread(_read_private_config_toml, codex_home)
    fetched_catalog: dict[str, object] | None = None

    async def _capturing_fetch(path: str, headers: dict[str, str]) -> object:
        nonlocal fetched_catalog
        data = await _fetch(path, headers)
        if isinstance(data, dict):
            fetched_catalog = data
        return data

    try:
        refreshed = await scope.refresh(
            snapshot,
            now=current_time,
            status=status,
            config=toml_config,
            fetch=_capturing_fetch,
        )
    except Exception:
        _logger.warning("Could not refresh scoped model catalog for compaction", exc_info=True)
        return None
    if refreshed is None:
        return None

    latest_state: CodexNativeBridgeState | None = read_bridge_state(bridge_dir)
    if (
        latest_state is None
        or latest_state.session_id != state.session_id
        or latest_state.thread_id != state.thread_id
        or latest_state.active_turn_revision != state.active_turn_revision
        or latest_state.active_turn_id is not None
        or latest_state.pending_shell_command_id is not None
        or latest_state.active_shell_turn_id is not None
        or not verify_kit_bridge_instance(bridge_dir, binding, latest_state, client)
    ):
        return None
    response = await client.request(
        "thread/resume",
        {
            "threadId": state.thread_id,
            "config": dict(refreshed),
        },
    )
    result = response.get("result")
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != state.thread_id:
        return None
    if thread.get("modelProvider") != "openai":
        return None
    turns = thread.get("turns")
    last_completed = (
        next(
            (
                turn.get("id")
                for turn in reversed(turns)
                if isinstance(turn, dict) and turn.get("status") == "completed"
            ),
            None,
        )
        if isinstance(turns, list)
        else None
    )
    if last_completed != binding.last_completed_turn_id:
        return None

    post_state: CodexNativeBridgeState | None = read_bridge_state(bridge_dir)
    if (
        post_state is None
        or post_state.session_id != state.session_id
        or post_state.thread_id != state.thread_id
        or post_state.active_turn_revision != state.active_turn_revision
        or post_state.active_turn_id is not None
        or post_state.pending_shell_command_id is not None
        or post_state.active_shell_turn_id is not None
        or not verify_kit_bridge_instance(bridge_dir, binding, post_state, client)
    ):
        return None

    # Build reduced catalog rows first so binding and context_catalog.json publish together.
    canonical_model = model.partition("/")[2]
    catalog_models: list[dict[str, object]] = []
    if isinstance(fetched_catalog, dict) and isinstance(fetched_catalog.get("models"), list):
        scoped_slug = f"{provider}/{canonical_model}"
        source_entry = next(
            (
                item
                for item in fetched_catalog["models"]
                if isinstance(item, dict) and item.get("slug") == scoped_slug
            ),
            None,
        )
        if isinstance(source_entry, dict):
            updated_entry = {
                **source_entry,
                "context_window": refreshed["model_context_window"],
                "auto_compact_token_limit": refreshed["model_auto_compact_token_limit"],
                "effective_context_window_percent": source_entry.get(
                    "effective_context_window_percent", 95
                ),
            }
            reduced_entry = {
                k: updated_entry.get(k) for k in _COMPACTION_MODEL_KEYS if k in updated_entry
            }
            catalog_models.append({**reduced_entry, "slug": scoped_slug})
            if model != scoped_slug:
                catalog_models.append({**reduced_entry, "slug": model})

    updated_binding = replace(
        binding,
        provider=provider,
        thread_id=state.thread_id,
        last_completion_sequence=row_seq,
        effective_compaction=dict(refreshed),
        compaction_models=catalog_models or binding.compaction_models,
    )
    published = await asyncio.to_thread(
        _publish_verified_compaction_if_idle,
        bridge_dir,
        binding,
        state,
        updated_binding,
        catalog_models or None,
    )
    if not published:
        return None
    return dict(refreshed)


def verify_kit_bridge_instance(
    bridge_dir: Path,
    expected_binding: KitSessionBinding | LivePickerOwner,
    state: CodexNativeBridgeState,
    client: CodexAppServerClient,
) -> bool:
    """Confirm the bridge still references the same private home and launch incarnation."""
    init_result = client.initialize_result
    reported_home = init_result.get("codexHome") if isinstance(init_result, dict) else None
    if (
        not isinstance(reported_home, str)
        or not reported_home
        or os.path.realpath(reported_home) != os.path.realpath(state.codex_home)
        or Path(state.codex_home) != codex_home_for_bridge_dir(bridge_dir)
        or expected_binding.session_id != state.session_id
        or expected_binding.thread_id not in (None, state.thread_id)
    ):
        return False
    if isinstance(expected_binding, LivePickerOwner):
        return live_picker_owner(bridge_dir, state) == expected_binding
    current = read_kit_session_binding(bridge_dir)
    if current is None:
        return False
    if (
        current.session_id,
        current.thread_id,
        current.host,
        current.policy_revision,
        current.readiness_generation,
        current.bridge_key,
        current.instance_id,
        current.launch_binding_ref,
        current.session_home_ref,
    ) != (
        expected_binding.session_id,
        expected_binding.thread_id,
        expected_binding.host,
        expected_binding.policy_revision,
        expected_binding.readiness_generation,
        expected_binding.bridge_key,
        expected_binding.instance_id,
        expected_binding.launch_binding_ref,
        expected_binding.session_home_ref,
    ):
        return False
    return True


def finish_confirmed_pick(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    pending: PendingModelPickRecord,
    turn_id: str | None,
) -> None:
    """Settle both host delivery paths against one verified pending attempt."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        _ROUTED_NAMESPACE_RECORD,
        read_routed_namespace_binding,
    )

    if not turn_id or pending.state != "delivery" or pending.turn_id not in (None, turn_id):
        raise SwitchRefused("The model selection does not match the completed turn.")
    prior = read_routed_namespace_binding(bridge_dir)
    if prior and (
        prior.thread_id not in (None, state.thread_id)
        or prior.harness not in (None, "codex-native")
        or prior.pick not in (pending.previous_model, pending.model)
    ):
        raise SwitchRefused("The saved route belongs to a different selection.")
    alias = bool(pending.wire_model and pending.wire_model != pending.model)
    binding = None
    if not pending.model.startswith("cxrouter/"):
        from omnigent.harnesses.codex_native.app_server import NativeCodexLaunch
        from omnigent.harnesses.codex_native.local_route_guard import (
            RoutedNamespaceBinding,
            assess_codex_routed_model_pick,
        )

        home = codex_home_for_bridge_dir(bridge_dir)
        source = Path(prior.source_home) if prior else home
        target = (pending.wire_model or pending.model).partition("/")[0]
        owner = read_kit_session_binding(bridge_dir)
        expected_host = owner.host if owner else prior.host if prior else None
        assessment = assess_codex_routed_model_pick(
            pending.model,
            launch=NativeCodexLaunch([], None, None),
            source_home=source,
            codex_home=home,
            base=Path(prior.route_home).parent if prior else None,
            thread_id=state.thread_id,
            expected_host=expected_host,
            expected_provider=target,
            effort=pending.effort,
        )
        if not alias and prior is None and assessment.status == "not_applicable":
            # A non-router launch has no namespace file to advance.
            binding = None
        elif (
            assessment.blocks_launch
            or assessment.target_kind != ("alias" if alias else "route")
            or assessment.resolved_target != target
            or (expected_host and assessment.host != expected_host)
            or (
                prior
                and (
                    str(assessment.route_home) != prior.route_home
                    or assessment.port != prior.port
                    or assessment.zone != prior.zone
                )
            )
            or not assessment.binding_ref
            or not assessment.route_home
            or not assessment.zone
            or not assessment.port
        ):
            raise SwitchRefused("The selection no longer identifies the serving provider.")
        else:
            binding = RoutedNamespaceBinding(
                pick=pending.model,
                namespace=pending.model.partition("/")[0],
                kind="alias" if alias else "route",
                target=target,
                route_home=str(assessment.route_home.absolute()),
                source_home=str(source.resolve()),
                port=assessment.port,
                zone=assessment.zone,
                host=assessment.host,
                harness="codex-native",
                policy_revision=assessment.policy_revision,
                readiness_generation=assessment.readiness_generation,
                binding_ref=assessment.binding_ref,
                snapshot_id=assessment.snapshot_id,
                thread_id=state.thread_id,
                requested_effort=pending.effort,
                resolved_effort=assessment.resolved_effort,
            )

    def prepare() -> None:
        # The settings mirror already holds the bridge directory lock. Do not
        # reacquire it through a public binding writer.
        current = read_pending_model_pick(bridge_dir)
        owner = read_kit_session_binding(bridge_dir) or live_picker_owner(bridge_dir, state)
        receipt = replace(pending, turn_id=turn_id, confirmed=True)
        if (
            current not in (pending, receipt)
            or owner is None
            or not pending_pick_matches_session_home(pending, owner, state)
            or read_routed_namespace_binding(bridge_dir) != prior
        ):
            raise SwitchRefused("The model selection changed before confirmation.")
        _atomic_write_private_json(bridge_dir / _PENDING_PICK_FILE, receipt.to_record())
        path = bridge_dir / _ROUTED_NAMESPACE_RECORD
        if binding is not None:
            _atomic_write_private_json(path, asdict(binding))
        elif prior is not None and (
            prior.pick != pending.model or pending.model.startswith("cxrouter/")
        ):
            path.unlink()

    applied = {"model": pending.model}
    if pending.effort:
        applied["effort"] = pending.effort
    mirror_applied_codex_settings(bridge_dir, applied, expected_state=state, before_write=prepare)
    if not clear_pending_model_pick(
        bridge_dir,
        pick_id=pending.pick_id,
        expected_state="delivery",
        expected_input_id=pending.input_id,
        expected_attempt_id=pending.attempt_id,
    ):
        raise SwitchRefused("The confirmed model selection was replaced.")


async def reconcile_pending_model_pick(
    bridge_dir: Path,
    *,
    client: CodexAppServerClient,
    config: KitSessionHomeConfig,
) -> str | None:
    """Reconcile an unresolved disk-backed picker transition at an idle boundary."""
    pending = read_pending_model_pick(bridge_dir)
    state = read_bridge_state(bridge_dir)
    if pending is None or state is None:
        return None
    binding = read_kit_session_binding(bridge_dir) or live_picker_owner(bridge_dir, state)
    if (
        binding is None
        or state.active_turn_id is not None
        or state.pending_shell_command_id is not None
        or state.active_shell_turn_id is not None
        or bool(state.pending_server_request_ids)
    ):
        return None
    if pending.state == "staged":
        if pending.input_id and not pending_pick_matches_instance(pending, binding, state):
            await asyncio.to_thread(
                clear_pending_model_pick,
                bridge_dir,
                pick_id=pending.pick_id,
                expected_state="staged",
                expected_input_id=pending.input_id,
                expected_attempt_id=pending.attempt_id,
            )
        return None
    if (
        pending.state not in {"settings", "delivery", "rollback"}
        or not pending.input_id
        or not pending.attempt_id
        or not pending_pick_matches_session_home(pending, binding, state)
    ):
        return None

    intent = PickerIntent(
        session_id=pending.session_id,
        thread_id=pending.thread_id,
        input_id=pending.input_id,
        attempt_id=pending.attempt_id,
        source_provider=pending.source_provider,
        previous_model=pending.previous_model,
        model=pending.model,
    )

    async def _invoke(*args: str) -> dict[str, object]:
        return await invoke_kit_cli(config, *args)

    switch = ProviderSwitch(
        intent=intent,
        invoke=_invoke,
        verify_instance=lambda st, cl: verify_kit_bridge_instance(bridge_dir, binding, st, cl),
        metadata=pending.metadata,
        wire_model=pending.wire_model,
        effort=pending.effort,
        previous_effort=pending.previous_effort,
        previous_seen=pending.previous_seen,
        verify_history=isinstance(binding, LivePickerOwner),
    )
    switch.consumed = True
    switch.pending = pending.state
    switch.turn_id = pending.turn_id

    def check_idle() -> None:
        current = read_bridge_state(bridge_dir)
        if (
            current is None
            or current.session_id != state.session_id
            or current.thread_id != state.thread_id
            or current.socket_path != state.socket_path
            or current.codex_home != state.codex_home
            or current.active_turn_revision != state.active_turn_revision
            or current.active_turn_id
            or current.pending_shell_command_id
            or current.active_shell_turn_id
            or bool(current.pending_server_request_ids)
            or not verify_kit_bridge_instance(bridge_dir, binding, current, client)
        ):
            raise SwitchRefused("The original Codex thread is no longer idle.")

    confirmed = await switch.reconcile(state, client, check_idle)
    if confirmed is not None:
        check_idle()
        try:
            await asyncio.to_thread(
                finish_confirmed_pick, bridge_dir, state, pending, switch.turn_id
            )
        except CodexSettingsMirrorError as exc:
            raise SwitchRefused(str(exc)) from exc
        return confirmed
    if switch.pending is None:
        await asyncio.to_thread(
            clear_pending_model_pick,
            bridge_dir,
            pick_id=pending.pick_id,
            expected_input_id=pending.input_id,
            expected_attempt_id=pending.attempt_id,
        )
        return None
    if switch.pending != pending.state or switch.turn_id != pending.turn_id:
        updated = replace(pending, state=switch.pending, turn_id=switch.turn_id)
        await asyncio.to_thread(
            transition_pending_model_pick,
            bridge_dir,
            updated,
            expected_states=(pending.state,),
            expected_input_id=pending.input_id,
            expected_attempt_id=pending.attempt_id,
        )
    return None
