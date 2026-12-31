"""Executor that bridges Omnigent messages into a native Codex TUI thread."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import secrets
import tempfile
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from websockets.exceptions import WebSocketException

from omnigent.debug_logging import debug_event
from omnigent.errors import OmnigentError
from omnigent.harnesses.codex_native import side_chat
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
    CodexMessage,
    CodexParams,
    client_for_transport,
    codex_resume_current_model_provider,
    codex_resume_unconfigured_model_provider,
    input_too_large_limits,
    is_compaction_steer_refusal,
    is_project_hooks_config_refusal,
    is_server_draining_error,
    is_stale_active_turn_error,
    resolve_codex_effort_for_model,
)
from omnigent.harnesses.codex_native.bridge import (
    CODEX_APP_SERVER_STOPPED,
    CODEX_NATIVE_BRIDGE_DIR_ENV_VAR,
    CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    CODEX_NATIVE_STARTUP_PUBLICATION_GRACE_SECONDS,
    CODEX_STARTUP_PENDING_CODE,
    CodexNativeBridgeState,
    CodexSettingsMirrorError,
    CodexStartupFailure,
    cancel_pending_mcp_startup,
    clear_active_turn_id_if_matches,
    clear_pending_shell_command,
    mark_shell_command_pending,
    mcp_startup_waiting_detail,
    mirror_applied_codex_settings,
    read_bridge_startup_error,
    read_bridge_startup_failure,
    read_bridge_startup_timeout,
    read_bridge_state,
    read_bridge_state_result,
    read_codex_config_effort,
    read_codex_config_model,
    read_mcp_startup,
    read_unmirrored_codex_settings,
    reconcile_shell_command_state,
    record_acknowledged_turn_id,
)
from omnigent.harnesses.codex_native.keep_warm import (
    drive_keep_warm_ping,
    keep_warm_receipt,
    keep_warm_result_receipt,
)
from omnigent.harnesses.codex_native.kit_session_home import (
    KitSessionBinding,
    KitSessionHomeConfig,
    KitSessionHomeRefused,
    LivePickerOwner,
    PendingModelPickRecord,
    claim_pending_model_pick,
    clear_pending_model_pick,
    finish_confirmed_pick,
    invoke_kit_cli,
    kit_session_home_config_from_env,
    live_picker_owner,
    pending_pick_matches_instance,
    pending_pick_matches_session_home,
    query_kit_thread_route,
    read_kit_session_binding,
    read_pending_model_pick,
    refresh_compaction_after_turn,
    resolve_kit_session_launch,
    transition_pending_model_pick,
    verify_kit_bridge_instance,
)
from omnigent.harnesses.codex_native.local_route_guard import read_routed_namespace_binding
from omnigent.harnesses.codex_native.session_switch import (
    PickerIntent,
    ProviderSwitch,
    SwitchRefused,
    matches_saved_alias,
)
from omnigent.harnesses.codex_native.shell_input import (
    native_shell_command_is_authorized,
)
from omnigent.harnesses.codex_native.shell_input import (
    shell_command_from_content as _shell_command_from_content,
)
from omnigent.inner.codex_goal_command import (
    goal_objective_from_content,
    goal_objective_length_error,
)
from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorWait,
    InjectionDeliveryAmbiguous,
    Message,
    NativeTurnAcceptance,
    TextChunk,
    ToolSpec,
    TurnComplete,
)
from omnigent.inner.native_attachments import (
    FRAMEWORK_NOTICE_BLOCK_TYPE,
    attachment_reference_line,
    codex_resize_metadata_path,
    materialize_attachment,
    parse_data_uri,
    unresolved_attachment_marker,
    uses_filesystem_delivery,
)
from omnigent.native.input_diagnostics import (
    current_input_attributes,
    log_input_event,
    with_input_attributes,
)
from omnigent.process_logging import log_once
from omnigent.util.reasoning_effort import (
    CODEX_NATIVE_EFFORTS,
    effort_for_model_switch,
    validate_effort,
)

_logger = logging.getLogger(__name__)

_LEGACY_BRIDGE_STATE_WAIT_SECONDS = 60.0
_BRIDGE_STATE_FAST_POLL_SECONDS = 0.05
_BRIDGE_STATE_FAST_POLL_WINDOW_SECONDS = 2.0
_BRIDGE_STATE_SLOW_POLL_SECONDS = 0.25
# Turn starts awaiting Codex's acknowledgment, by bridge directory. An interrupt
# that finds no recorded turn waits for the start to record the one Codex accepted.
_TURN_STARTS_IN_FLIGHT: dict[Path, asyncio.Event] = {}
_CODEX_STARTUP_WAIT_MESSAGE = (
    "Codex is still starting in this session's terminal. Your message will be sent "
    "once it's ready, so you don't need to send it again."
)
# Large-thread compaction can take longer than a minute. Retain refused input
# through a bounded recovery window while still honoring cancellation and rebinds.
_COMPACTION_WAIT_TIMEOUT_SECONDS = 240.0
_DELIVERY_RPC_TIMEOUT_SECONDS = 30.0
_GOAL_RPC_TIMEOUT_SECONDS = 30.0
_DELIVERY_RECEIPT_TIMEOUT_SECONDS = 2.0
_MAX_CODEX_TEXT_INPUT_CHARS = 1 << 20
_CODEX_COMPACTING_FAILURE = CodexStartupFailure(
    message="Codex is still compacting, so this message was not delivered.",
    code="codex_compacting",
    title="Codex is compacting",
    remediation="Wait for compaction to finish, then send your message again.",
)
_CODEX_PROVIDER_CHANGED_FAILURE = CodexStartupFailure(
    message="Codex rejected this message because the conversation's model provider "
    "differs from, or is missing in, its current configuration.",
    code="codex_provider_changed",
    title="Codex provider configuration changed",
    remediation="Select and configure the intended provider, restart the session terminal, "
    "then retry this message.",
)
_CODEX_PROJECT_CONFIG_INVALID_FAILURE = CodexStartupFailure(
    message="Codex could not read this project's hooks configuration, so this message "
    "was not delivered.",
    code="codex_project_config_invalid",
    title="Codex project configuration needs attention",
    remediation="Check that the project's .codex path is a directory and its config.toml "
    "is readable, then retry this message.",
)
_CODEX_DELIVERY_UNCONFIRMED_FAILURE = CodexStartupFailure(
    message="Codex did not confirm this message. It may already be running.",
    code="codex_delivery_unconfirmed",
    title="Codex delivery is unconfirmed",
    remediation="Check the native terminal for the message before sending it again.",
)
_CODEX_SETTINGS_UPDATE_FAILED = CodexStartupFailure(
    message="Codex did not confirm the model settings, so this message was not delivered.",
    code="codex_settings_update_failed",
    title="Codex model settings unconfirmed",
    remediation="Check the model settings in the native terminal, then retry this message. "
    "The settings may already have changed.",
)
_CODEX_SHELL_AUTHORIZATION_REQUIRED = CodexStartupFailure(
    message="This shell command was not delivered because the server did not authorize "
    "native shell execution.",
    code="codex_shell_authorization_required",
    title="Shell command authorization required",
    remediation="Update the Omnigent server and runner, then send the command again "
    "as the session owner.",
)


def _input_too_large_failure(actual_chars: int, max_chars: int) -> CodexStartupFailure:
    """Describe Codex refusing a message over its input limit."""
    sizes = (
        f" ({actual_chars:,} characters; the limit is {max_chars:,})"
        if actual_chars and max_chars
        else ""
    )
    return CodexStartupFailure(
        message=f"This message is too long for Codex{sizes}, so it was not delivered.",
        code="codex_input_too_large",
        title="Message too long",
        remediation="Shorten the message or attach large content as a file, then send it again.",
    )


class _CodexNativeInputUndelivered(RuntimeError):
    """Delivery stopped before native input was submitted or resubmitted."""

    def __init__(self, failure: CodexStartupFailure, *, preserve_session: bool = False) -> None:
        self.failure = failure
        self.preserve_session = preserve_session
        super().__init__(failure.message)


class _CodexNativeSettingsUpdateFailed(RuntimeError):
    """A settings request failed before any native input was submitted."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        super().__init__(str(error))


class _StaleDeliveryRetryBlocked(RuntimeError):
    """A retried input matches a previous instance's unresolved delivery record."""

    def __init__(self, record: PendingModelPickRecord) -> None:
        self.record = record
        super().__init__("Previous delivery is unresolved.")


async def _wait_for_bridge_state(
    bridge_dir: Path,
    *,
    waited_seconds: float,
    max_wait_seconds: float,
    startup_timeout_observed: bool,
) -> tuple[CodexNativeBridgeState | None, float, float, bool]:
    """Poll startup files quickly at first, then back off to a modest cadence."""
    state = read_bridge_state(bridge_dir)
    while state is None and waited_seconds < max_wait_seconds:
        # Any record ends this bounded wait; a still-starting one hands the message
        # to the caller's announced hold (``_wait_out_codex_startup``).
        if read_bridge_startup_error(bridge_dir) is not None:
            break
        poll_interval = (
            _BRIDGE_STATE_FAST_POLL_SECONDS
            if waited_seconds < _BRIDGE_STATE_FAST_POLL_WINDOW_SECONDS
            else _BRIDGE_STATE_SLOW_POLL_SECONDS
        )
        sleep_seconds = min(poll_interval, max_wait_seconds - waited_seconds)
        await asyncio.sleep(sleep_seconds)
        waited_seconds += sleep_seconds
        state = read_bridge_state(bridge_dir)
        if state is not None:
            break
        if not startup_timeout_observed:
            advertised_wait_seconds = _bridge_state_wait_seconds(bridge_dir)
            if advertised_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS:
                extended_wait_seconds = max(
                    max_wait_seconds,
                    waited_seconds + advertised_wait_seconds,
                )
                _logger.debug(
                    "Codex bridge-state wait extended from %.2f to %.2f seconds by startup marker",
                    max_wait_seconds,
                    extended_wait_seconds,
                )
                max_wait_seconds = extended_wait_seconds
                startup_timeout_observed = True
    return state, waited_seconds, max_wait_seconds, startup_timeout_observed


def _codex_startup_pending(bridge_dir: Path) -> bool:
    """Return whether the runner records Codex as still starting behind a live pane."""
    failure = read_bridge_startup_failure(bridge_dir)
    return failure is not None and failure.code == CODEX_STARTUP_PENDING_CODE


async def _wait_out_codex_startup(
    bridge_dir: Path, *, session_id: str | None, announce: bool
) -> AsyncIterator[ExecutorEvent]:
    """
    Hold a message while Codex is still starting, until its thread starts or startup fails.

    The runner keeps waiting for the thread past its budget while the pane is
    alive, so the message waits with it instead of failing. A sign-in prompt,
    a pane exit or the launch ending replaces the record and ends the hold; a
    cancelled turn ends it with nothing delivered.

    :param bridge_dir: Native Codex bridge directory.
    :param session_id: Omnigent session the message belongs to, for logging.
    :param announce: Whether to tell the chat why the message waits, once per turn.
    :returns: Async iterator yielding the wait notice when *announce* is set,
        then :class:`ExecutorWait` after each check.
    """
    held_at = asyncio.get_running_loop().time()
    _logger.info(
        "Codex is still starting; holding the message until its thread starts",
        extra=with_input_attributes(debug_event("codex_input_held", session_id=session_id)),
    )
    if announce:
        yield TextChunk(text=_CODEX_STARTUP_WAIT_MESSAGE)
    while read_bridge_state(bridge_dir) is None and _codex_startup_pending(bridge_dir):
        yield ExecutorWait()
        await asyncio.sleep(_BRIDGE_STATE_SLOW_POLL_SECONDS)
    _logger.info(
        "Codex startup hold ended",
        extra=with_input_attributes(
            debug_event(
                "codex_input_hold_ended",
                session_id=session_id,
                held_ms=round((asyncio.get_running_loop().time() - held_at) * 1000),
                bridge_state_ready=read_bridge_state(bridge_dir) is not None,
            )
        ),
    )


def _bridge_state_wait_seconds(bridge_dir: Path) -> float:
    """Return the legacy wait or the advertised configured-command budget."""
    configured_timeout = read_bridge_startup_timeout(bridge_dir)
    if configured_timeout is None:
        return _LEGACY_BRIDGE_STATE_WAIT_SECONDS
    return max(
        _LEGACY_BRIDGE_STATE_WAIT_SECONDS,
        configured_timeout + CODEX_NATIVE_STARTUP_PUBLICATION_GRACE_SECONDS,
    )


# Bridge-state fields that identify one native session binding.
_CODEX_BINDING_FIELDS = ("session_id", "thread_id", "socket_path", "codex_home")


def _codex_binding_matches(
    current: CodexNativeBridgeState, expected: CodexNativeBridgeState
) -> bool:
    """Whether *current* still names the session binding *expected* was read from."""
    return all(
        getattr(current, field) == getattr(expected, field) for field in _CODEX_BINDING_FIELDS
    )


def _require_codex_binding(bridge_dir: Path, expected: CodexNativeBridgeState) -> None:
    """Refuse unsent input when an await outlives the original session binding."""
    current = read_bridge_state(bridge_dir)
    if current is None or not _codex_binding_matches(current, expected):
        raise _CodexNativeInputUndelivered(
            CodexStartupFailure(
                message="Codex native session changed before this message could be delivered.",
                remediation="Send the message again in the current session.",
            ),
            preserve_session=True,
        )


_UNCERTAIN_SETTINGS_RECORD = ".codex-settings-uncertain.json"
_ROUTED_NAMESPACE_RECORD = ".omnigent-routed-namespace.json"


def _serialize_routed_binding(binding: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "pick": binding.pick,
        "namespace": binding.namespace,
        "kind": binding.kind,
        "target": binding.target,
        "route_home": binding.route_home,
        "source_home": binding.source_home,
        "port": binding.port,
        "zone": binding.zone,
    }
    for key in (
        "host",
        "harness",
        "policy_revision",
        "readiness_generation",
        "binding_ref",
        "snapshot_id",
        "thread_id",
        "requested_effort",
        "resolved_effort",
        "native_launch_id",
    ):
        value = getattr(binding, key)
        if isinstance(value, str) and value:
            doc[key] = value
    return doc


def _deserialize_routed_binding(data: object) -> Any:
    if not isinstance(data, Mapping):
        return None
    from omnigent.harnesses.codex_native.local_route_guard import RoutedNamespaceBinding

    kind = data.get("kind")
    port = data.get("port")
    if (
        not isinstance(data.get("pick"), str)
        or not isinstance(data.get("namespace"), str)
        or kind not in {"route", "alias"}
        or not isinstance(data.get("target"), str)
        or not isinstance(data.get("route_home"), str)
        or not isinstance(data.get("source_home"), str)
        or type(port) is not int
        or not isinstance(data.get("zone"), str)
    ):
        return None

    def _opt_str(key: str) -> str | None:
        val = data.get(key)
        return val if isinstance(val, str) and val else None

    return RoutedNamespaceBinding(
        pick=data["pick"],
        namespace=data["namespace"],
        kind=kind,
        target=data["target"],
        route_home=data["route_home"],
        source_home=data["source_home"],
        port=port,
        zone=data["zone"],
        host=_opt_str("host"),
        harness=_opt_str("harness"),
        policy_revision=_opt_str("policy_revision"),
        readiness_generation=_opt_str("readiness_generation"),
        binding_ref=_opt_str("binding_ref"),
        snapshot_id=_opt_str("snapshot_id"),
        thread_id=_opt_str("thread_id"),
        requested_effort=_opt_str("requested_effort"),
        resolved_effort=_opt_str("resolved_effort"),
        native_launch_id=_opt_str("native_launch_id"),
    )


def _binding_scope_tuple(state: CodexNativeBridgeState) -> dict[str, str | None]:
    return {field: getattr(state, field) for field in _CODEX_BINDING_FIELDS}


def _atomic_write_private_json(path: Path, doc: Mapping[str, Any]) -> None:
    payload = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    tmp_name: str | None = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


@dataclass(frozen=True)
class _UncertainSettingsRecordRead:
    status: Literal["absent", "present", "unreadable"]
    record: dict[str, Any] | None = None


@dataclass
class _PendingBridgePrewrite:
    intent_id: str
    worker_done: threading.Event
    superseded: threading.Event
    future: asyncio.Future[bool]


_BRIDGE_PREWRITES_LOCK = threading.Lock()
_BRIDGE_PREWRITES: dict[Path, list[_PendingBridgePrewrite]] = {}


def _mark_bridge_prewrites_superseded(
    bridge_key: Path, *, except_intent_id: str | None = None
) -> None:
    with _BRIDGE_PREWRITES_LOCK:
        entries = list(_BRIDGE_PREWRITES.get(bridge_key, ()))
    for entry in entries:
        if except_intent_id is None or entry.intent_id != except_intent_id:
            entry.superseded.set()


async def _drain_bridge_prewrites(bridge_dir: Path) -> None:
    bridge_key = bridge_dir.resolve()
    current_loop = asyncio.get_running_loop()
    while True:
        with _BRIDGE_PREWRITES_LOCK:
            pending = [
                entry
                for entry in _BRIDGE_PREWRITES.get(bridge_key, ())
                if not entry.worker_done.is_set()
            ]
        if not pending:
            return
        for entry in pending:
            if entry.worker_done.is_set():
                continue
            if entry.future.get_loop() is current_loop and not entry.future.done():
                with contextlib.suppress(Exception):
                    await asyncio.shield(entry.future)
            elif not entry.worker_done.is_set():
                await asyncio.to_thread(entry.worker_done.wait)


def _read_uncertain_settings_update_state(bridge_dir: Path) -> _UncertainSettingsRecordRead:
    path = bridge_dir / _UNCERTAIN_SETTINGS_RECORD
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _UncertainSettingsRecordRead(status="absent")
    except OSError:
        return _UncertainSettingsRecordRead(status="unreadable")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return _UncertainSettingsRecordRead(status="unreadable")
    if not isinstance(decoded, dict):
        return _UncertainSettingsRecordRead(status="unreadable")
    if not isinstance(decoded.get("session"), Mapping):
        return _UncertainSettingsRecordRead(status="unreadable")
    intent_id = decoded.get("intent_id")
    if not isinstance(intent_id, str) or not intent_id:
        return _UncertainSettingsRecordRead(status="unreadable")
    return _UncertainSettingsRecordRead(status="present", record=decoded)


def _write_routed_binding_if_current(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    binding: Any,
    *,
    expected_binding: Any,
    expected_intent_id: str | None = None,
    superseded: threading.Event | None = None,
) -> bool:
    """Persist *binding* only while *state*, *expected_binding*, and intent remain current."""
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.native.native_bridge_common import bridge_dir_preparation_lock

    def _intent_current() -> bool:
        if superseded is not None and superseded.is_set():
            return False
        if expected_intent_id is None:
            return True
        intent_state = _read_uncertain_settings_update_state(bridge_dir)
        return (
            intent_state.status == "present"
            and intent_state.record is not None
            and intent_state.record.get("intent_id") == expected_intent_id
            and intent_state.record.get("session") == _binding_scope_tuple(state)
        )

    if not _intent_current():
        return False
    current_state = read_bridge_state(bridge_dir)
    if current_state is None or not _codex_binding_matches(current_state, state):
        return False
    if expected_binding is not None:
        return bool(
            local_route_guard.write_routed_namespace_binding(
                bridge_dir, binding, expected_binding=expected_binding
            )
        )
    try:
        with bridge_dir_preparation_lock(bridge_dir):
            if not _intent_current():
                return False
            recheck_state = read_bridge_state(bridge_dir)
            if recheck_state is None or not _codex_binding_matches(recheck_state, state):
                return False
            if local_route_guard.read_routed_namespace_binding(bridge_dir) is not None:
                return False
            _atomic_write_private_json(
                bridge_dir / _ROUTED_NAMESPACE_RECORD, _serialize_routed_binding(binding)
            )
        return True
    except OSError:
        _logger.warning("could not conditionally persist routed namespace binding", exc_info=True)
        return False


def _clear_routed_binding_if_current(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    expected_binding: Any,
) -> bool:
    """Remove saved namespace binding only while *state* and *expected_binding* match."""
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.native.native_bridge_common import bridge_dir_preparation_lock

    path = bridge_dir / _ROUTED_NAMESPACE_RECORD
    try:
        if not bridge_dir.is_dir():
            return False
        with bridge_dir_preparation_lock(bridge_dir):
            current_state = read_bridge_state(bridge_dir)
            if current_state is None or not _codex_binding_matches(current_state, state):
                return False
            saved = local_route_guard.read_routed_namespace_binding(bridge_dir)
            if saved is None or (expected_binding is not None and saved != expected_binding):
                return False
            path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        _logger.debug("could not conditionally clear routed namespace binding", exc_info=True)
        return False


def _rollback_routed_binding_if_current(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    prior_binding: Any,
    pending_binding: Any,
) -> bool:
    """Restore *prior_binding* only after confirmed rejection and if *pending_binding* matches."""
    if prior_binding is not None:
        return _write_routed_binding_if_current(
            bridge_dir, state, prior_binding, expected_binding=pending_binding
        )
    return _clear_routed_binding_if_current(bridge_dir, state, expected_binding=pending_binding)


def _record_uncertain_settings_update(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    requested_model: str | None,
    requested_effort: str | None,
    prior_binding: Any,
    pending_binding: Any,
    automatic_reset: bool = False,
) -> str | None:
    """Persist a scoped pending settings intent before mutation; return its intent id."""
    from omnigent.native.native_bridge_common import bridge_dir_preparation_lock

    intent_id = secrets.token_hex(16)
    doc: dict[str, Any] = {
        "intent_id": intent_id,
        "automatic_reset": automatic_reset,
        "session": _binding_scope_tuple(state),
        "requested_model": requested_model,
        "requested_effort": requested_effort,
        "prior_binding": _serialize_routed_binding(prior_binding)
        if prior_binding is not None
        else None,
        "pending_binding": _serialize_routed_binding(pending_binding)
        if pending_binding is not None
        else None,
    }
    try:
        with bridge_dir_preparation_lock(bridge_dir):
            current_state = read_bridge_state(bridge_dir)
            if current_state is None or not _codex_binding_matches(current_state, state):
                return None
            _atomic_write_private_json(bridge_dir / _UNCERTAIN_SETTINGS_RECORD, doc)
        _mark_bridge_prewrites_superseded(bridge_dir.resolve(), except_intent_id=intent_id)
        return intent_id
    except OSError:
        _logger.warning("could not persist uncertain codex settings marker", exc_info=True)
        return None


def _read_uncertain_settings_update(bridge_dir: Path) -> dict[str, Any] | None:
    state = _read_uncertain_settings_update_state(bridge_dir)
    return state.record if state.status == "present" else None


def _clear_uncertain_settings_update_if_matching(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    expected_intent_id: str | None = None,
    stale_session: Mapping[str, Any] | None = None,
) -> bool:
    """Clear pending intent only when the on-disk record still matches the settled scope."""
    from omnigent.native.native_bridge_common import bridge_dir_preparation_lock

    path = bridge_dir / _UNCERTAIN_SETTINGS_RECORD
    try:
        with bridge_dir_preparation_lock(bridge_dir):
            current_state = read_bridge_state(bridge_dir)
            if current_state is None or not _codex_binding_matches(current_state, state):
                return False
            try:
                decoded = json.loads(path.read_bytes().decode("utf-8"))
            except FileNotFoundError:
                return True
            except (OSError, UnicodeError, ValueError):
                return False
            if not isinstance(decoded, dict):
                return False
            if expected_intent_id is not None:
                if decoded.get("intent_id") != expected_intent_id or decoded.get(
                    "session"
                ) != _binding_scope_tuple(state):
                    return False
            elif stale_session is not None:
                if decoded.get("session") != dict(stale_session) or decoded.get(
                    "session"
                ) == _binding_scope_tuple(state):
                    return False
            else:
                return False
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return True
    except OSError:
        _logger.debug("could not conditionally clear uncertain settings marker", exc_info=True)
        return False


def _extract_thread_read_model(response: Mapping[str, Any]) -> str | None:
    result = _json_object(response.get("result"))
    if result is None:
        return None
    model = result.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    thread = _json_object(result.get("thread"))
    if thread is not None:
        nested = thread.get("model")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def _extract_thread_read_effort(response: Mapping[str, Any]) -> str | None:
    result = _json_object(response.get("result"))
    if result is None:
        return None
    for key in ("reasoningEffort", "effort"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    thread = _json_object(result.get("thread"))
    if thread is not None:
        for key in ("reasoningEffort", "effort"):
            val = thread.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


async def _reconcile_uncertain_settings_update(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
) -> None:
    """Reconcile a prior uncertain ``thread/settings/update`` before dispatching input."""
    await _drain_bridge_prewrites(bridge_dir)
    intent_state = await asyncio.to_thread(_read_uncertain_settings_update_state, bridge_dir)
    if intent_state.status == "absent":
        return
    if intent_state.status == "unreadable" or intent_state.record is None:
        raise _CodexNativeSettingsUpdateFailed(
            RuntimeError(
                "Pending Codex settings intent is unreadable or corrupt; cannot safely dispatch"
            )
        )
    record = intent_state.record
    record_session = record.get("session")
    if record_session != _binding_scope_tuple(state):
        if isinstance(record_session, Mapping):
            await asyncio.to_thread(
                _clear_uncertain_settings_update_if_matching,
                bridge_dir,
                state,
                stale_session=record_session,
            )
        return
    intent_id = record.get("intent_id") if isinstance(record.get("intent_id"), str) else None
    requested_model = (
        record["requested_model"] if isinstance(record.get("requested_model"), str) else None
    )
    requested_effort = (
        record["requested_effort"] if isinstance(record.get("requested_effort"), str) else None
    )
    prior_binding = _deserialize_routed_binding(record.get("prior_binding"))
    pending_binding = _deserialize_routed_binding(record.get("pending_binding"))
    try:
        async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
            response = await client.request(
                "thread/read", {"threadId": state.thread_id, "includeTurns": False}
            )
    except (TimeoutError, CodexAppServerResponseError, OSError, WebSocketException) as exc:
        raise _CodexNativeSettingsUpdateFailed(
            RuntimeError(
                "Could not reconcile prior uncertain Codex model settings before dispatch"
            )
        ) from exc
    live_model = _extract_thread_read_model(response)
    if record.get("automatic_reset") is True:
        # The server keeps Default on an unconfirmed reset. Never send the
        # next input to the old pin just because the old thread still reports it.
        result = _json_object(response.get("result"))
        thread = _json_object(result.get("thread")) if result is not None else None
        if (
            thread is None
            or thread.get("id") != state.thread_id
            or live_model != requested_model
            or thread.get("model", requested_model) != requested_model
        ):
            raise _CodexNativeSettingsUpdateFailed(
                RuntimeError("The automatic Codex model is not yet confirmed on this thread")
            )
    if live_model is None:
        raise _CodexNativeSettingsUpdateFailed(
            RuntimeError(
                "Could not reconcile prior uncertain Codex model settings before dispatch"
            )
        )
    _require_codex_binding(bridge_dir, state)
    target_model = pending_binding.pick if pending_binding is not None else requested_model
    prior_model = (
        prior_binding.pick
        if prior_binding is not None
        else await asyncio.to_thread(read_codex_config_model, bridge_dir)
    )
    if (
        target_model is not None
        and prior_model is not None
        and target_model == prior_model
        and live_model == target_model
        and requested_effort is not None
        and prior_binding is not None
        and prior_binding.resolved_effort is not None
        and requested_effort != prior_binding.resolved_effort
    ):
        live_effort = _extract_thread_read_effort(response)
        if live_effort == requested_effort:
            is_applied = True
        elif live_effort == prior_binding.resolved_effort:
            is_applied = False
        else:
            raise _CodexNativeSettingsUpdateFailed(
                RuntimeError(
                    "Could not reconcile prior uncertain Codex model settings before dispatch"
                )
            )
    elif target_model is not None and live_model == target_model:
        is_applied = True
    elif prior_model is not None and live_model == prior_model:
        is_applied = False
    else:
        raise _CodexNativeSettingsUpdateFailed(
            RuntimeError(
                "Could not reconcile prior uncertain Codex model settings before dispatch"
            )
        )
    if is_applied:
        if pending_binding is not None:
            current_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
            if current_binding != pending_binding:
                wrote = await asyncio.to_thread(
                    _write_routed_binding_if_current,
                    bridge_dir,
                    state,
                    pending_binding,
                    expected_binding=prior_binding,
                )
                settled = wrote or (
                    await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
                    == pending_binding
                )
                if not settled:
                    raise _CodexNativeSettingsUpdateFailed(
                        RuntimeError(
                            "Could not settle reconciled Codex routed binding before dispatch"
                        )
                    )
        elif "/" not in live_model or live_model.startswith("cxrouter/"):
            current_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
            if current_binding is not None:
                cleared = await asyncio.to_thread(
                    _clear_routed_binding_if_current,
                    bridge_dir,
                    state,
                    expected_binding=prior_binding,
                )
                if not cleared and (
                    await asyncio.to_thread(read_routed_namespace_binding, bridge_dir) is not None
                ):
                    raise _CodexNativeSettingsUpdateFailed(
                        RuntimeError(
                            "Could not clear stale Codex routed binding during reconciliation"
                        )
                    )
        switched: dict[str, str] = {"model": live_model}
        if requested_effort:
            switched["effort"] = requested_effort
        await asyncio.to_thread(mirror_applied_codex_settings, bridge_dir, switched)
        await asyncio.to_thread(
            _clear_uncertain_settings_update_if_matching,
            bridge_dir,
            state,
            expected_intent_id=intent_id,
        )
        return
    if pending_binding is not None:
        current_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
        if current_binding == pending_binding:
            rolled = await asyncio.to_thread(
                _rollback_routed_binding_if_current,
                bridge_dir,
                state,
                prior_binding=prior_binding,
                pending_binding=pending_binding,
            )
            settled = rolled or (
                await asyncio.to_thread(read_routed_namespace_binding, bridge_dir) == prior_binding
            )
            if not settled:
                raise _CodexNativeSettingsUpdateFailed(
                    RuntimeError(
                        "Could not roll back prior Codex routed binding during reconciliation"
                    )
                )
        elif current_binding != prior_binding:
            raise _CodexNativeSettingsUpdateFailed(
                RuntimeError("Codex routed binding drifted before reconciliation could settle")
            )
    await asyncio.to_thread(
        _clear_uncertain_settings_update_if_matching,
        bridge_dir,
        state,
        expected_intent_id=intent_id,
    )


async def _connect_to_app_server(state: CodexNativeBridgeState) -> CodexAppServerClient | None:
    """
    Connect to the bridge's app-server, or return ``None`` when it is unreachable.

    A socket/handshake failure or explicit drain refusal during initialization
    leaves the turn provably undelivered. Other protocol failures remain the
    caller's responsibility.
    Any other exit, a cancel included, closes the half-open client first.

    :param state: Bridge state naming the app-server transport.
    :returns: A connected client, or ``None`` when the connection was refused or lost.
    """
    client = client_for_transport(
        state.socket_path,
        client_name="omnigent-codex-native",
    )
    connected = False
    try:
        await client.connect()
        connected = True
        return client
    except CodexAppServerResponseError as exc:
        if not is_server_draining_error(exc):
            raise
        _logger.warning(
            "Codex native app-server rejected initialization while draining",
            extra=with_input_attributes(
                debug_event(
                    "codex_app_server_draining",
                    session_id=state.session_id,
                    thread_id=state.thread_id,
                    rpc_error_code=exc.code,
                    stage="initialize",
                    outcome="undelivered",
                )
            ),
        )
        return None
    except (OSError, WebSocketException):
        _logger.exception(
            "Codex native app-server unreachable: socket=%s",
            state.socket_path,
            extra=debug_event(
                "codex_app_server_unreachable",
                session_id=state.session_id,
                thread_id=state.thread_id,
            ),
        )
        return None
    finally:
        if not connected:
            with contextlib.suppress(Exception):
                await client.close()


_NativeDeliveryMethod = Literal["turn/start", "turn/steer", "thread/shellCommand"]
_DELIVERY_STAGES: dict[str, str] = {
    "turn/start": "turn_start",
    "turn/steer": "turn_steer",
    "thread/shellCommand": "shell_command",
}


async def _native_delivery_request(
    client: CodexAppServerClient,
    method: _NativeDeliveryMethod,
    params: CodexParams,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
) -> CodexMessage | None:
    """Reconnect once after an authoritative refusal; never retry socket loss."""
    _require_codex_binding(bridge_dir, state)
    try:
        return await _native_delivery_request_once(
            client, method, params, state, bridge_dir=bridge_dir
        )
    except CodexAppServerResponseError as error:
        if not is_server_draining_error(error):
            raise
        log_input_event(
            _logger,
            "codex_native_delivery_reconnecting",
            session_id=state.session_id,
            thread_id=state.thread_id,
            requested_native_turn_id=state.active_turn_id,
            stage=_DELIVERY_STAGES[method],
            outcome="server_draining",
            rpc_error_code=error.code,
        )
        try:
            await client.close()
            await client.connect()
        except Exception as exc:
            # The rejected request cannot have delivered input, and reconnecting
            # does not send any. Keep the sender's copy if this step fails.
            raise _CodexNativeInputUndelivered(CODEX_APP_SERVER_STOPPED) from exc
        _require_codex_binding(bridge_dir, state)
        # A second refusal still proves non-delivery. Transport failure after
        # this submission remains ambiguous and cannot authorize another retry.
        return await _native_delivery_request_once(
            client, method, params, state, bridge_dir=bridge_dir
        )


async def _read_native_delivery_receipt(
    client: CodexAppServerClient,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
    client_message_id: str,
    requested_turn_id: str | None,
) -> str | None:
    """Confirm input identity from native history without submitting or changing a turn."""

    def same_session() -> bool:
        current = read_bridge_state(bridge_dir)
        return (
            current is not None
            and current.session_id == state.session_id
            and current.thread_id == state.thread_id
            and current.socket_path == state.socket_path
        )

    try:
        async with asyncio.timeout(_DELIVERY_RECEIPT_TIMEOUT_SECONDS):
            if not same_session():
                return None
            await client.close()
            await client.connect()
            response = await client.request(
                "thread/read", {"threadId": state.thread_id, "includeTurns": True}
            )
            if not same_session():
                return None
            result = _json_object(response.get("result"))
            thread = _json_object(result.get("thread")) if result is not None else None
            if thread is None or thread.get("id") != state.thread_id:
                return None
            turns = thread.get("turns")
            if not isinstance(turns, list):
                return None
            for value in turns:
                turn = _json_object(value)
                if turn is None:
                    continue
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    continue
                if requested_turn_id is not None and turn_id != requested_turn_id:
                    continue
                items = turn.get("items")
                if not isinstance(items, list):
                    continue
                for value in items:
                    item = _json_object(value)
                    if (
                        item is not None
                        and item.get("type") == "userMessage"
                        and item.get("clientId") == client_message_id
                        and isinstance(item.get("id"), str)
                        and item["id"]
                    ):
                        return turn_id
    except (TimeoutError, OSError, RuntimeError, WebSocketException):
        # A missing/unreadable receipt leaves delivery uncertain; it never permits replay.
        _logger.debug("Codex delivery receipt unavailable", exc_info=True)
    return None


_GUIDANCE_ITEM_LIMIT = 40
_GUIDANCE_OBSERVATION_TIMEOUT = 3.0


async def read_codex_decline_guidance_progress(
    bridge_dir: Path,
    *,
    session_id: str,
    thread_id: str,
    turn_id: str,
    message_id: str,
) -> Literal["acknowledged", "continued", "blocked"] | None:
    """Find the exact receipt and, on the latest input segment, observe its outcome."""
    state = read_bridge_state(bridge_dir)
    if state is None or state.session_id != session_id or state.thread_id != thread_id:
        return None
    client = client_for_transport(state.socket_path, client_name="omnigent-guidance-status")
    try:
        async with asyncio.timeout(_GUIDANCE_OBSERVATION_TIMEOUT):
            try:
                await client.connect()
                # Observe the turn first. The subsequent item page can then expose any
                # input that superseded the guidance before the observed outcome.
                try:
                    turns = await client.request(
                        "thread/turns/list",
                        {
                            "threadId": thread_id,
                            "limit": 1,
                            "sortDirection": "desc",
                            "itemsView": "notLoaded",
                        },
                    )
                except CodexAppServerResponseError:
                    turns = {}
                items = await client.request(
                    "thread/items/list",
                    {
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "limit": _GUIDANCE_ITEM_LIMIT,
                        "sortDirection": "desc",
                        "deferOutput": {"commandExecution": True, "mcpToolCall": True},
                    },
                )
                evidence = _codex_guidance_input_segment(items, turn_id, message_id)
                if evidence is None:
                    return None
            finally:
                await client.close()
    except (TimeoutError, OSError, RuntimeError, WebSocketException):
        return None

    current = read_bridge_state(bridge_dir)
    if current is None or not _codex_binding_matches(current, state):
        return None
    received_ms, continued = evidence
    result = _json_object(turns.get("result"))
    page = result.get("data") if result is not None else None
    turn = _json_object(page[0]) if isinstance(page, list) and len(page) == 1 else None
    if (
        received_ms is None
        or turn is None
        or turn.get("id") != turn_id
        or current.active_turn_id not in (None, turn_id)
    ):
        return "acknowledged"
    status = turn.get("status")
    if status == "failed":
        error = _json_object(turn.get("error"))
        code = error.get("codexErrorInfo") if error is not None else None
        completed_at = turn.get("completedAt")
        if (
            isinstance(code, str | dict)
            and code
            and type(completed_at) is int
            and completed_at * 1000 > received_ms
        ):
            return "blocked"
    if continued and status in ("inProgress", "completed"):
        return "continued"
    return "acknowledged"


def _codex_guidance_input_segment(
    response: CodexMessage, turn_id: str, message_id: str
) -> tuple[int | None, bool] | None:
    result = _json_object(response.get("result"))
    items = result.get("data") if result is not None else None
    if not isinstance(items, list) or len(items) > _GUIDANCE_ITEM_LIMIT:
        return None
    latest_work_start = 0
    newer_user_input = False
    receipt_found = False
    received_ms = None
    for value in items:
        entry = _json_object(value)
        if entry is None or entry.get("turnId") != turn_id:
            return None
        item = _json_object(entry.get("item"))
        if item is None or not isinstance(item.get("id"), str) or not item["id"]:
            return None
        completed = entry.get("completedAtMs")
        if completed is None:
            completed = item.get("completedAtMs")
        kind = item.get("type")
        if kind == "userMessage":
            if item.get("clientId") == message_id:
                if receipt_found:
                    return None
                receipt_found = True
                if not newer_user_input and type(completed) is int and completed > 0:
                    received_ms = completed
            newer_user_input = True
            continue
        if newer_user_input:
            continue
        started = entry.get("startedAtMs")
        if started is None:
            started = item.get("startedAtMs")
        if (
            type(started) is not int
            or type(completed) is not int
            or not 0 < started <= completed
            or item.get("status") != "completed"
        ):
            continue
        if (
            kind == "fileChange" and isinstance(item.get("changes"), list) and item["changes"]
        ) or (
            kind == "commandExecution"
            # Codex reports a new exec_command process as unifiedExecStartup.
            # Interactions with an existing process and plugin work don't prove continuation.
            and item.get("source") in ("agent", "unifiedExecStartup")
            and item.get("pluginId") is None
            and item.get("scriptPath") is None
            and type(item.get("exitCode")) is int
            and item["exitCode"] == 0
        ):
            latest_work_start = max(latest_work_start, started)
    if receipt_found:
        return received_ms, received_ms is not None and latest_work_start > received_ms
    return None


async def _native_delivery_request_once(
    client: CodexAppServerClient,
    method: _NativeDeliveryMethod,
    params: CodexParams,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
    accept_steer_readback: bool = False,
) -> CodexMessage | None:
    """Pair each RPC attempt with its result, including a rejected stale steer."""
    attempt_id = uuid.uuid4().hex
    stage = _DELIVERY_STAGES[method]
    expected = params.get("expectedTurnId") if method == "turn/steer" else None
    requested_turn_id = expected if isinstance(expected, str) else None
    requested_thread = params.get("threadId")
    thread_id = requested_thread if isinstance(requested_thread, str) else None
    # Only turn input carries an idempotency key; a shell command's receipt has
    # no userMessage item, so a lost shell ack stays ambiguous without a probe.
    client_message_id = (
        current_input_attributes().get("delivery_attempt_id")
        if method in ("turn/start", "turn/steer")
        else None
    )
    if isinstance(client_message_id, str) and client_message_id and thread_id == state.thread_id:
        params = {**params, "clientUserMessageId": client_message_id}
    else:
        client_message_id = None
    log_input_event(
        _logger,
        "codex_native_delivery_attempt",
        session_id=state.session_id,
        native_rpc_attempt_id=attempt_id,
        stage=stage,
        thread_id=thread_id,
        native_turn_id=requested_turn_id,
        requested_native_turn_id=requested_turn_id,
    )
    try:
        # Turn input is acknowledged before execution; shell RPCs may await completion.
        timeout = _DELIVERY_RPC_TIMEOUT_SECONDS if method in {"turn/start", "turn/steer"} else None
        async with asyncio.timeout(timeout):
            response = await client.request(method, params)
    except BaseException as exc:
        outcome = "rpc_error"
        if isinstance(exc, asyncio.CancelledError):
            outcome = "cancelled"
        elif isinstance(exc, TimeoutError):
            outcome = "timeout"
        elif isinstance(exc, CodexAppServerResponseError) and is_server_draining_error(exc):
            outcome = "rpc_rejected_draining"
        elif isinstance(exc, CodexAppServerResponseError) and is_compaction_steer_refusal(exc):
            outcome = "rpc_rejected_compacting"
        elif isinstance(exc, CodexAppServerResponseError) and input_too_large_limits(exc):
            outcome = "rpc_rejected_input_too_large"
        log_input_event(
            _logger,
            "codex_native_delivery_finished",
            session_id=state.session_id,
            native_rpc_attempt_id=attempt_id,
            stage=stage,
            thread_id=thread_id,
            native_turn_id=requested_turn_id,
            requested_native_turn_id=requested_turn_id,
            outcome=outcome,
            exception_type=type(exc).__name__,
            rpc_error_code=exc.code if isinstance(exc, CodexAppServerResponseError) else None,
        )
        if isinstance(exc, (OSError, WebSocketException)) or (
            accept_steer_readback and isinstance(exc, TimeoutError)
        ):
            if isinstance(client_message_id, str):
                confirmed_turn = await _read_native_delivery_receipt(
                    client,
                    state,
                    bridge_dir=bridge_dir,
                    client_message_id=client_message_id,
                    requested_turn_id=requested_turn_id,
                )
                if confirmed_turn is not None:
                    log_input_event(
                        _logger,
                        "codex_native_delivery_finished",
                        session_id=state.session_id,
                        native_rpc_attempt_id=attempt_id,
                        stage=stage,
                        thread_id=thread_id,
                        requested_native_turn_id=requested_turn_id,
                        native_turn_id=confirmed_turn,
                        outcome="native_receipt_confirmed",
                    )
                    # The forwarder owns current turn state; this receipt can already be old.
                    if accept_steer_readback:
                        return {"result": {"turnId": confirmed_turn}}
                    return None
            raise InjectionDeliveryAmbiguous(str(exc)) from exc
        raise
    result = _json_object(response.get("result"))
    if method == "turn/start":
        turn = _json_object(result.get("turn")) if result is not None else None
        turn_id = turn.get("id") if turn is not None else None
    else:
        turn_id = result.get("turnId") if result is not None else None
    native_turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
    # A shell command's ack is empty; its turn arrives later via turn/started.
    accepted = native_turn_id is not None or method == "thread/shellCommand"
    log_input_event(
        _logger,
        "codex_native_delivery_finished",
        session_id=state.session_id,
        native_rpc_attempt_id=attempt_id,
        stage=stage,
        thread_id=thread_id,
        requested_native_turn_id=requested_turn_id,
        native_turn_id=native_turn_id,
        outcome="rpc_accepted" if accepted else "rpc_accepted_missing_turn_id",
    )
    return response


_CodexInjectionResult = tuple[NativeTurnAcceptance | None, CodexNativeBridgeState | None]


async def _start_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
    switch: ProviderSwitch | None = None,
    on_switch_state: Callable[[ProviderSwitch], None] | None = None,
) -> _CodexInjectionResult:
    """Apply optional settings and start one Codex turn on an idle thread."""
    await _reconcile_uncertain_settings_update(client, bridge_dir, state)
    settings_overrides = dict(settings_overrides)
    if switch is not None:
        # The live model changes only after the one-shot exchange. In particular
        # do not publish the picker value to config.toml on a start ACK.
        settings_overrides.pop("model", None)
    # Settings applied while their config write failed are recorded beside the config.
    unmirrored = await asyncio.to_thread(read_unmirrored_codex_settings, bridge_dir)
    if isinstance(tier := unmirrored.get("service_tier"), str):
        settings_overrides.setdefault("serviceTier", tier)
    model = (
        (switch.intent.model if switch is not None else settings_overrides.get("model"))
        or unmirrored.get("model")
        or await asyncio.to_thread(read_codex_config_model, bridge_dir)
    )
    effort = (
        settings_overrides.get("effort")
        or unmirrored.get("effort")
        or await asyncio.to_thread(read_codex_config_effort, bridge_dir)
    )
    prior_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
    pinned_model: str | None = None
    if prior_binding is not None and prior_binding.binding_ref:
        _require_codex_binding(bridge_dir, state)
        if prior_binding.harness != "codex-native" or prior_binding.thread_id not in (
            None,
            state.thread_id,
        ):
            raise _CodexNativeSettingsUpdateFailed(
                ValueError("The saved Codex route belongs to another thread")
            )
        # A turn with no new pick keeps the route, even if the private config drifted.
        if switch is None and "model" not in settings_overrides:
            model = prior_binding.pick
    pre_assessment: Any = None
    source_home: Path | None = None
    binding_prewritten = False
    pending_binding: Any = None
    pending_binding_required = False
    pending_assessment: Any = None
    reuse_effort = bool(
        switch is None
        and prior_binding is not None
        and prior_binding.binding_ref
        and prior_binding.harness == "codex-native"
        and prior_binding.pick == model
        and prior_binding.thread_id in (None, state.thread_id)
        and prior_binding.resolved_effort is not None
        and (
            "effort" not in settings_overrides
            or settings_overrides["effort"]
            == effort_for_model_switch(prior_binding.requested_effort, prior_binding.pick)
        )
    )
    if reuse_effort and prior_binding is not None:
        # Preserve the launch-time effort clamp, but recheck availability every turn.
        effort = prior_binding.resolved_effort
        if "model" in settings_overrides or "effort" in settings_overrides:
            settings_overrides["effort"] = prior_binding.resolved_effort
    change_settings = "model" in settings_overrides or "effort" in settings_overrides
    if (
        switch is None
        and (change_settings or (prior_binding is not None and prior_binding.binding_ref))
        and isinstance(model, str)
        and "/" in model
    ):
        from omnigent.harnesses.codex_native.app_server import NativeCodexLaunch
        from omnigent.harnesses.codex_native.local_route_guard import (
            CodexRoutedModelAssessment,
            CodexRoutedModelUnavailableError,
            RoutedNamespaceBinding,
            assess_codex_routed_model_pick,
        )
        from omnigent.inner.codex_executor import _codex_home_config_source_from_env

        namespace = model.partition("/")[0]
        binding_required = (
            prior_binding is not None
            and prior_binding.namespace == namespace
            and prior_binding.binding_ref is not None
        )
        try:
            source_home = _codex_home_config_source_from_env()
            session_home = Path(state.codex_home)
            pre_assessment = await asyncio.to_thread(
                assess_codex_routed_model_pick,
                model,
                launch=NativeCodexLaunch([], None, None),
                source_home=source_home,
                codex_home=session_home if (session_home / "config.toml").is_file() else None,
                bridge_dir=bridge_dir,
                harness="codex-native",
                effort=effort if isinstance(effort, str) else None,
                thread_id=state.thread_id,
                allow_alias_reselect=False,
            )
        except Exception as exc:
            _logger.warning(
                "Could not validate routed model selection for session=%s",
                state.session_id,
                exc_info=True,
                extra={"session_id": state.session_id},
            )
            raise _CodexNativeSettingsUpdateFailed(exc) from exc
        if (
            binding_required
            and prior_binding is not None
            and not pre_assessment.blocks_launch
            and (
                pre_assessment.binding_ref != prior_binding.binding_ref
                or pre_assessment.resolved_target != prior_binding.target
                or pre_assessment.pick != model
            )
        ):
            pre_assessment = CodexRoutedModelAssessment(
                status="unavailable",
                reason="binding_unverified",
                pick=model,
                namespace=namespace,
            )
        if pre_assessment is not None and pre_assessment.blocks_launch:
            raise _CodexNativeSettingsUpdateFailed(
                CodexRoutedModelUnavailableError(pre_assessment)
            )
        if pre_assessment is not None and pre_assessment.harness is not None:
            resolved_effort = pre_assessment.resolved_effort
            if isinstance(effort, str) and resolved_effort != effort:
                raise _CodexNativeSettingsUpdateFailed(
                    ValueError("The router did not confirm the requested Codex effort")
                )
            if "effort" in settings_overrides and resolved_effort is None:
                raise _CodexNativeSettingsUpdateFailed(
                    ValueError("The routed Codex model did not provide a default effort")
                )
            if resolved_effort is not None and change_settings:
                settings_overrides["effort"] = resolved_effort
        elif isinstance(model, str) and isinstance(effort, str):
            resolved_effort = await resolve_codex_effort_for_model(
                client, effort, model, transport=state.socket_path
            )
            if resolved_effort != effort:
                settings_overrides["effort"] = resolved_effort
        if pre_assessment is not None and pre_assessment.binding_ref:
            pinned_model = pre_assessment.pick
        if (
            change_settings
            and not reuse_effort
            and pre_assessment is not None
            and source_home is not None
            and pre_assessment.resolved_target is not None
            and pre_assessment.target_kind is not None
            and pre_assessment.route_home is not None
            and pre_assessment.port is not None
            and pre_assessment.zone is not None
            and pre_assessment.namespace is not None
            and pre_assessment.pick is not None
        ):
            pending_binding = RoutedNamespaceBinding(
                pick=pre_assessment.pick,
                namespace=pre_assessment.namespace,
                kind=pre_assessment.target_kind,
                target=pre_assessment.resolved_target,
                route_home=str(pre_assessment.route_home.absolute()),
                source_home=str(source_home.resolve()),
                port=pre_assessment.port,
                zone=pre_assessment.zone,
                host=pre_assessment.host,
                harness=pre_assessment.harness or "codex-native",
                policy_revision=pre_assessment.policy_revision,
                readiness_generation=pre_assessment.readiness_generation,
                binding_ref=pre_assessment.binding_ref,
                snapshot_id=pre_assessment.snapshot_id,
                thread_id=state.thread_id,
                requested_effort=effort if isinstance(effort, str) else None,
                resolved_effort=pre_assessment.resolved_effort,
                native_launch_id=(
                    prior_binding.native_launch_id if prior_binding is not None else None
                ),
            )
            pending_binding_required = bool(
                pre_assessment.binding_ref or pre_assessment.target_kind == "alias"
            )
            pending_assessment = pre_assessment
    elif switch is None and isinstance(model, str) and isinstance(effort, str):
        resolved_effort = await resolve_codex_effort_for_model(
            client, effort, model, transport=state.socket_path
        )
        if resolved_effort != effort:
            settings_overrides["effort"] = resolved_effort
    elif switch is None and isinstance(effort, str):
        log_once(
            _logger,
            logging.INFO,
            "Codex effort %s has no known model; skipping capability validation",
            effort,
        )
    if settings_overrides and switch is None:
        _require_codex_binding(bridge_dir, state)
        requested_model_val = (
            settings_overrides["model"]
            if isinstance(settings_overrides.get("model"), str)
            else None
        )
        requested_effort_val = (
            settings_overrides["effort"]
            if isinstance(settings_overrides.get("effort"), str)
            else None
        )
        # Persist scoped pending intent synchronously before any await or binding mutation.
        intent_id: str | None = None
        if pending_binding is not None or prior_binding is not None or requested_model_val:
            intent_id = _record_uncertain_settings_update(
                bridge_dir,
                state,
                requested_model=requested_model_val,
                requested_effort=requested_effort_val,
                prior_binding=prior_binding,
                pending_binding=pending_binding,
            )
            if intent_id is None:
                _require_codex_binding(bridge_dir, state)
                raise _CodexNativeSettingsUpdateFailed(
                    RuntimeError("Could not persist pending Codex settings intent")
                )
        if pending_binding is not None:
            from omnigent.harnesses.codex_native.local_route_guard import (
                CodexRoutedModelUnavailableError,
            )

            bridge_key = bridge_dir.resolve()
            loop = asyncio.get_running_loop()
            done_future: asyncio.Future[bool] = loop.create_future()
            done_future.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
            assert intent_id is not None
            entry = _PendingBridgePrewrite(
                intent_id=intent_id,
                worker_done=threading.Event(),
                superseded=threading.Event(),
                future=done_future,
            )
            with _BRIDGE_PREWRITES_LOCK:
                _BRIDGE_PREWRITES.setdefault(bridge_key, []).append(entry)

            def _resolve_done(ok: bool, err: BaseException | None) -> None:
                if done_future.done():
                    return
                if err is not None:
                    done_future.set_exception(err)
                else:
                    done_future.set_result(ok)

            def _run_guarded_prewrite() -> bool:
                result = False
                error: BaseException | None = None
                try:
                    result = _write_routed_binding_if_current(
                        bridge_dir,
                        state,
                        pending_binding,
                        expected_binding=prior_binding,
                        expected_intent_id=entry.intent_id,
                        superseded=entry.superseded,
                    )
                except Exception as exc:  # noqa: BLE001 - relay worker error to shielded waiter
                    error = exc
                finally:
                    entry.worker_done.set()
                    with _BRIDGE_PREWRITES_LOCK:
                        entries = _BRIDGE_PREWRITES.get(bridge_key)
                        if entries is not None and entry in entries:
                            entries.remove(entry)
                            if not entries:
                                _BRIDGE_PREWRITES.pop(bridge_key, None)
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_resolve_done, result, error)
                return result

            exec_fut = loop.run_in_executor(None, _run_guarded_prewrite)
            exec_fut.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
            try:
                wrote = await asyncio.shield(done_future)
            except asyncio.CancelledError:
                entry.superseded.set()
                raise
            if not wrote:
                if pending_binding_required:
                    if intent_id is not None:
                        await asyncio.to_thread(
                            _clear_uncertain_settings_update_if_matching,
                            bridge_dir,
                            state,
                            expected_intent_id=intent_id,
                        )
                    failed_assessment = replace(
                        pending_assessment,
                        status="unavailable",
                        reason="binding_write_failed",
                        launched_model=None,
                    )
                    raise _CodexNativeSettingsUpdateFailed(
                        CodexRoutedModelUnavailableError(failed_assessment)
                    )
                intent_id = _record_uncertain_settings_update(
                    bridge_dir,
                    state,
                    requested_model=requested_model_val,
                    requested_effort=requested_effort_val,
                    prior_binding=prior_binding,
                    pending_binding=None,
                )
                if intent_id is None:
                    _require_codex_binding(bridge_dir, state)
                    raise _CodexNativeSettingsUpdateFailed(
                        RuntimeError("Could not refresh pending Codex settings intent")
                    )
            binding_prewritten = bool(wrote)
        try:
            async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
                await client.request(
                    "thread/settings/update",
                    {
                        "threadId": state.thread_id,
                        **settings_overrides,
                    },
                )
        except CodexAppServerResponseError as exc:
            # Confirmed rejection: roll back conditionally and clear intent only once settled.
            settled = True
            if binding_prewritten:
                rolled_back = await asyncio.to_thread(
                    _rollback_routed_binding_if_current,
                    bridge_dir,
                    state,
                    prior_binding=prior_binding,
                    pending_binding=pending_binding,
                )
                settled = rolled_back or (
                    await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
                    == prior_binding
                )
            if settled and intent_id is not None:
                await asyncio.to_thread(
                    _clear_uncertain_settings_update_if_matching,
                    bridge_dir,
                    state,
                    expected_intent_id=intent_id,
                )
            raise _CodexNativeSettingsUpdateFailed(exc) from exc
        except (TimeoutError, OSError, WebSocketException) as exc:
            # Outcome is uncertain; keep the pre-persisted pending intent for reconciliation.
            raise _CodexNativeSettingsUpdateFailed(exc) from exc
        _require_codex_binding(bridge_dir, state)
        # The forwarder and a fresh forwarder state (thread resume / reconnect)
        # re-read config.toml, so mirror what applied; without it they would
        # revert a composer pick to the stale launch value.
        switched = {
            key: value
            for key in ("model", "effort")
            if isinstance(value := settings_overrides.get(key), str) and value
        }
        if isinstance(tier := settings_overrides.get("serviceTier"), str):
            switched["service_tier"] = tier
        failed = await asyncio.to_thread(mirror_applied_codex_settings, bridge_dir, switched)
        for key, value in failed.items():
            _logger.warning("Failed to mirror codex %s switch into config.toml: %s", key, value)
        applied_model = settings_overrides.get("model")
        if isinstance(applied_model, str) and (
            not applied_model.strip()
            or "/" not in applied_model
            or (
                pre_assessment is not None
                and (
                    pre_assessment.status == "not_applicable"
                    or pre_assessment.reason == "auto_route"
                )
            )
        ):
            await asyncio.to_thread(
                _clear_routed_binding_if_current,
                bridge_dir,
                state,
                expected_binding=prior_binding,
            )
        if intent_id is not None:
            await asyncio.to_thread(
                _clear_uncertain_settings_update_if_matching,
                bridge_dir,
                state,
                expected_intent_id=intent_id,
            )
    from omnigent.usage_export.runtime import check_live_route

    await asyncio.to_thread(
        check_live_route,
        state.session_id,
        "codex-native",
        os.environ,
        codex_home=Path(state.codex_home),
    )
    acknowledged = asyncio.Event()
    _TURN_STARTS_IN_FLIGHT[bridge_dir] = acknowledged
    try:
        if switch is not None:
            return await _start_picked_turn(
                client,
                bridge_dir,
                state,
                input_items,
                switch,
                settings_overrides,
                on_switch_state=on_switch_state,
            )
        if pinned_model:
            _require_codex_binding(bridge_dir, state)
            expected_binding = pending_binding if binding_prewritten else prior_binding
            if read_routed_namespace_binding(bridge_dir) != expected_binding:
                raise _CodexNativeSettingsUpdateFailed(
                    ValueError("Codex route changed before delivery")
                )
        return await _request_codex_turn_start(
            client, bridge_dir, state, input_items, pinned_model=pinned_model
        )
    finally:
        acknowledged.set()
        if _TURN_STARTS_IN_FLIGHT.get(bridge_dir) is acknowledged:
            del _TURN_STARTS_IN_FLIGHT[bridge_dir]


def _require_idle_switch(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    client: CodexAppServerClient,
    switch: ProviderSwitch,
) -> None:
    current = read_bridge_state(bridge_dir)
    if (
        current is None
        or not _codex_binding_matches(current, state)
        or current.active_turn_revision != state.active_turn_revision
        or current.active_turn_id
        or current.pending_shell_command_id
        or current.active_shell_turn_id
        or bool(current.pending_server_request_ids)
    ):
        raise SwitchRefused("The original Codex thread is no longer idle.")
    switch.require_current(current, client)


async def _start_picked_turn(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    switch: ProviderSwitch,
    settings: Mapping[str, object],
    *,
    on_switch_state: Callable[[ProviderSwitch], None] | None = None,
) -> _CodexInjectionResult:
    """Exchange the picker action once. Never replay it on a reconnect."""

    def check_idle() -> None:
        _require_idle_switch(bridge_dir, state, client, switch)

    check_idle()
    async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
        pending = await asyncio.to_thread(read_unmirrored_codex_settings, bridge_dir)
        previous = pending.get("model") or await asyncio.to_thread(
            read_codex_config_model, bridge_dir
        )
        if previous != switch.intent.previous_model:
            raise SwitchRefused("The original model changed. Select the model again.")
        check_idle()
        requested_effort = None if switch.reset_effort else switch.effort or settings.get("effort")
        if switch.reset_effort or (isinstance(requested_effort, str) and requested_effort):
            switch.previous_effort = (
                pending.get("effort")
                or await asyncio.to_thread(read_codex_config_effort, bridge_dir)
                or await resolve_codex_effort_for_model(
                    client, None, previous, transport=state.socket_path
                )
            )
            switch.effort = await resolve_codex_effort_for_model(
                client,
                requested_effort if isinstance(requested_effort, str) else None,
                switch.intent.model,
                transport=state.socket_path,
            )
            settings = {**settings, "effort": switch.effort}
            check_idle()
        metadata = await switch.consume(state, client, current_input_attributes())
        check_idle()
        switch.pending = "settings"
        if on_switch_state is not None:
            on_switch_state(switch)
        try:
            reply = await client.request(
                "thread/settings/update",
                {
                    **settings,
                    "threadId": state.thread_id,
                    "model": switch.wire_model or switch.intent.model,
                },
            )
            if "result" not in reply:
                raise SwitchRefused("The selected model setting could not be confirmed.")
        except CodexAppServerResponseError as exc:
            switch.pending = None
            if on_switch_state is not None:
                on_switch_state(switch)
            raise SwitchRefused("Codex refused the selected model.") from exc
    tier = settings.get("serviceTier")
    if isinstance(tier, str) and tier:
        check_idle()
        await asyncio.to_thread(
            mirror_applied_codex_settings, bridge_dir, {"service_tier": tier}, expected_state=state
        )
    check_idle()
    switch.pending = "delivery"
    if on_switch_state is not None:
        on_switch_state(switch)
    try:
        acceptance, owned = await _request_codex_turn_start(
            client, bridge_dir, state, input_items, metadata=metadata
        )
    except CodexAppServerResponseError as exc:
        switch.pending = "rollback"
        if on_switch_state is not None:
            on_switch_state(switch)
        check_idle()
        async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
            await switch.restore(state, client)
        if on_switch_state is not None:
            on_switch_state(switch)
        raise SwitchRefused("Codex refused the input and restored the previous model.") from exc
    except Exception as exc:
        raise InjectionDeliveryAmbiguous("The selected turn needs reconciliation.") from exc
    if acceptance is None:
        raise InjectionDeliveryAmbiguous("The selected turn needs reconciliation.")
    switch.turn_id = acceptance.response_id.removeprefix("codex_")
    if on_switch_state is not None:
        on_switch_state(switch)
    return acceptance, owned


async def _request_codex_turn_start(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    *,
    pinned_model: str | None = None,
    metadata: dict[str, str] | None = None,
) -> tuple[NativeTurnAcceptance | None, CodexNativeBridgeState | None]:
    """
    Send ``turn/start`` and record the turn id Codex acknowledges.

    :param client: Connected app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param state: Bridge state the turn starts on.
    :param input_items: Codex input items, e.g. ``[{"type": "text", "text": "hi"}]``.
    :returns: The accepted turn and its matching bridge binding, when each is known.
    """
    # A router choice is consumed even on refusal. Do not let the ordinary
    # draining-server recovery send the same marker a second time.
    request = _native_delivery_request if metadata is None else _native_delivery_request_once
    response = await request(
        client,
        "turn/start",
        {
            **({"responsesapiClientMetadataPatch": metadata} if metadata is not None else {}),
            "threadId": state.thread_id,
            **({"model": pinned_model} if pinned_model else {}),
            "input": input_items,
            "environments": [
                {
                    "environmentId": "local",
                    "cwd": state.cwd or str(Path.cwd()),
                }
            ],
        },
        state,
        bridge_dir=bridge_dir,
    )
    result = _json_object(response.get("result")) if response is not None else None
    turn = _json_object(result.get("turn")) if result is not None else None
    turn_id = turn.get("id") if turn is not None else None
    if isinstance(turn_id, str) and turn_id:
        from omnigent.usage_export.runtime import link_codex_turn

        await asyncio.to_thread(
            link_codex_turn, state.session_id, "codex-native", state.thread_id, turn_id
        )
        from omnigent.native.input_diagnostics import current_input_attributes

        input_attributes = current_input_attributes()
        input_id = input_attributes.get("input_stable_id") or input_attributes.get("pending_id")
        if record_acknowledged_turn_id(
            bridge_dir, state, turn_id, input_id=input_id if isinstance(input_id, str) else None
        ):
            _logger.info("Codex native started turn: turn_id=%s", turn_id)
        else:
            _logger.info(
                "Codex native turn start acknowledged after the active turn changed: turn_id=%s",
                turn_id,
            )
        current = read_bridge_state(bridge_dir)
        owned_state = (
            current
            if current is not None
            and current.active_turn_id == turn_id
            and current.session_id == state.session_id
            and current.thread_id == state.thread_id
            and current.socket_path == state.socket_path
            else None
        )
        return (
            NativeTurnAcceptance(
                session_id=state.session_id,
                thread_id=state.thread_id,
                response_id=f"codex_{turn_id}",
            ),
            owned_state,
        )
    return None, None


async def _steer_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    require_matching_ack: bool = False,
) -> NativeTurnAcceptance | None:
    """Steer one bridge-recorded active Codex turn."""
    assert state.active_turn_id is not None
    params: CodexParams = {
        "threadId": state.thread_id,
        "expectedTurnId": state.active_turn_id,
        "input": input_items,
    }
    if require_matching_ack:
        _require_codex_binding(bridge_dir, state)
        response = await _native_delivery_request_once(
            client, "turn/steer", params, state, bridge_dir=bridge_dir, accept_steer_readback=True
        )
    else:
        response = await _native_delivery_request(
            client, "turn/steer", params, state, bridge_dir=bridge_dir
        )
    result = _json_object(response.get("result")) if response is not None else None
    turn_id = result.get("turnId") if result is not None else None
    if require_matching_ack and turn_id != state.active_turn_id:
        raise InjectionDeliveryAmbiguous("Codex did not acknowledge input on the requested turn.")
    if isinstance(turn_id, str) and turn_id:
        from omnigent.native.input_diagnostics import current_input_attributes

        input_attributes = current_input_attributes()
        input_id = input_attributes.get("input_stable_id") or input_attributes.get("pending_id")
        if record_acknowledged_turn_id(
            bridge_dir, state, turn_id, input_id=input_id if isinstance(input_id, str) else None
        ):
            _logger.info("Codex native steered active turn: turn_id=%s", turn_id)
        else:
            _logger.info(
                "Codex native steer acknowledged after the active turn changed: turn_id=%s",
                turn_id,
            )

        return NativeTurnAcceptance(
            session_id=state.session_id,
            thread_id=state.thread_id,
            response_id=f"codex_{turn_id}",
        )
    return None


# Bound reconciliation after shell submission before releasing the injection lock.
_SHELL_TURN_WAIT_SECONDS = 2.0
_SHELL_TURN_POLL_SECONDS = 0.25
_SHELL_COMPLETION_WAIT_SECONDS = 60.0
_SHELL_RECONCILIATION_RPC_SECONDS = 2.0
_CODEX_SHELL_WAIT_FAILURE = CodexStartupFailure(
    message="Codex has not confirmed that the shell command finished, "
    "so this message was not delivered.",
    code="codex_shell_busy",
    title="Waiting for the shell command",
    remediation="Check the native terminal, then send the message again "
    "after the shell command finishes.",
)


async def _run_codex_shell_command(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    command: str,
) -> None:
    """Run a web ``!command`` in the thread's shell, inside any active turn."""
    if not native_shell_command_is_authorized(command):
        raise _CodexNativeInputUndelivered(_CODEX_SHELL_AUTHORIZATION_REQUIRED)
    state = await _wait_for_shell_completion(client, bridge_dir, state)
    request_id = uuid.uuid4().hex
    if not mark_shell_command_pending(bridge_dir, state, request_id):
        raise _CodexNativeInputUndelivered(_CODEX_SHELL_WAIT_FAILURE)
    try:
        await _native_delivery_request(
            client,
            "thread/shellCommand",
            {"threadId": state.thread_id, "command": command},
            state,
            bridge_dir=bridge_dir,
        )
    except (CodexAppServerResponseError, _CodexNativeInputUndelivered):
        clear_pending_shell_command(bridge_dir, request_id)
        raise
    # Notifications cannot correlate a shell item with this submission. Keep
    # the marker until a core queue fence proves prompts are safe again.
    await _wait_for_shell_completion(
        client, bridge_dir, state, wait_seconds=_SHELL_TURN_WAIT_SECONDS, require_idle=False
    )
    _logger.info("Codex native submitted user shell command")


async def _reconcile_shell_command(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    timeout_seconds: float,
) -> None:
    """Probe core turn state after earlier shell operations, without adding input."""
    expected_turn_id = f"omnigent-shell-fence-{uuid.uuid4().hex}"
    try:
        # Shell and steer requests share Codex's per-thread FIFO. Unlike the
        # shell ack or thread/read, steer waits for the core operation to run.
        async with asyncio.timeout(timeout_seconds):
            await client.request(
                "turn/steer",
                {"threadId": state.thread_id, "expectedTurnId": expected_turn_id, "input": []},
            )
    except CodexAppServerResponseError as error:
        if error.code != -32600:
            return
        if error.message == "no active turn to steer":
            reconcile_shell_command_state(bridge_dir, state, None)
            return
        prefix = f"expected active turn id `{expected_turn_id}` but found `"
        message = error.message or ""
        if message.startswith(prefix) and message.endswith("`"):
            active_turn_id = message[len(prefix) : -1]
            if active_turn_id and "`" not in active_turn_id:
                reconcile_shell_command_state(bridge_dir, state, active_turn_id)
    except (TimeoutError, OSError, RuntimeError, WebSocketException):
        _logger.debug("Codex shell reconciliation remains unresolved", exc_info=True)


async def _wait_for_shell_completion(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    wait_seconds: float | None = None,
    require_idle: bool = True,
) -> CodexNativeBridgeState:
    """Retain prompts until a standalone shell turn can no longer swallow steering."""
    deadline = asyncio.get_running_loop().time() + (
        _SHELL_COMPLETION_WAIT_SECONDS if wait_seconds is None else wait_seconds
    )
    while True:
        current = read_bridge_state(bridge_dir)
        if current is None or not _codex_binding_matches(current, state):
            if not require_idle:
                return state
            raise _CodexNativeInputUndelivered(
                CodexStartupFailure(
                    message="Codex native session changed while waiting for the shell command; "
                    "this message was not delivered.",
                    remediation="Send the message again in the current session.",
                ),
                preserve_session=True,
            )
        if current.pending_shell_command_id is None and current.active_shell_turn_id is None:
            return current
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            if not require_idle:
                return current
            raise _CodexNativeInputUndelivered(_CODEX_SHELL_WAIT_FAILURE)
        await _reconcile_shell_command(
            client, bridge_dir, current, min(_SHELL_RECONCILIATION_RPC_SECONDS, remaining)
        )
        remaining = deadline - asyncio.get_running_loop().time()
        await asyncio.sleep(min(_SHELL_TURN_POLL_SECONDS, max(0, remaining)))


async def _set_codex_goal(client: CodexAppServerClient, *, thread_id: str, objective: str) -> None:
    """Distinguish uncertain goal setup from undelivered objective input."""
    try:
        async with asyncio.timeout(_GOAL_RPC_TIMEOUT_SECONDS):
            await client.request(
                "thread/goal/set", {"threadId": thread_id, "objective": objective}
            )
    except Exception as exc:
        if isinstance(exc, CodexAppServerResponseError):
            if is_server_draining_error(exc):
                raise
            failure = CodexStartupFailure(message=f"Codex goal request failed: {exc}")
        else:
            detail = "request timed out" if isinstance(exc, TimeoutError) else str(exc)
            failure = CodexStartupFailure(
                message=f"Codex goal setup may have succeeded: {detail}. "
                "The objective input was not delivered.",
                remediation="Open Goal to inspect the current goal before resending this message.",
            )
        raise _CodexNativeInputUndelivered(
            failure,
            preserve_session=True,
        ) from exc


class _CodexStrictSteerRefused(Exception):
    """Strict steer cannot be honoured without falling back to ``turn/start``."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


async def _inject_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
    strict_steer: bool = False,
    require_matching_ack: bool = False,
) -> _CodexInjectionResult:
    """Retain input while a standalone shell or explicitly refused compaction settles."""
    if strict_steer:
        try:
            return await _inject_codex_turn_once(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=input_items,
                settings_overrides=settings_overrides,
                strict_steer=True,
                require_matching_ack=require_matching_ack,
            )
        except CodexAppServerResponseError as error:
            if state.active_turn_id is not None and is_compaction_steer_refusal(error):
                raise _CodexStrictSteerRefused(
                    "compacting",
                    "Codex is compacting and cannot accept mid-turn steering right now.",
                ) from error
            raise
    state = await _wait_for_shell_completion(client, bridge_dir, state)
    try:
        return await _inject_codex_turn_once(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )
    except CodexAppServerResponseError as error:
        if state.active_turn_id is None or not is_compaction_steer_refusal(error):
            raise
    recovered_state = await _wait_for_compaction_turn(bridge_dir, state)
    try:
        return await _inject_codex_turn_once(
            client,
            bridge_dir=bridge_dir,
            state=recovered_state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )
    except (
        CodexAppServerResponseError,
        _CodexNativeInputUndelivered,
        _CodexNativeSettingsUpdateFailed,
    ):
        raise
    except Exception as exc:
        # Codex may have accepted the resubmitted input before its reply was lost.
        raise InjectionDeliveryAmbiguous(str(exc)) from exc


async def _wait_for_compaction_turn(
    bridge_dir: Path, state: CodexNativeBridgeState
) -> CodexNativeBridgeState:
    """Wait for the rejected turn to settle without clearing a live native turn."""
    deadline = asyncio.get_running_loop().time() + _COMPACTION_WAIT_TIMEOUT_SECONDS
    log_input_event(
        _logger,
        "codex_native_compaction_wait",
        session_id=state.session_id,
        thread_id=state.thread_id,
        native_turn_id=state.active_turn_id,
        stage="compaction",
        outcome="waiting",
    )
    outcome = "error"
    try:
        while True:
            current = read_bridge_state(bridge_dir)
            if current is None or not _codex_binding_matches(current, state):
                outcome = "session_changed"
                raise _CodexNativeInputUndelivered(
                    CodexStartupFailure(
                        message="Codex native session changed while waiting for compaction; "
                        "this message was not delivered.",
                        remediation="Send the message again in the current session.",
                    )
                )
            if current.active_turn_id != state.active_turn_id:
                outcome = "settled"
                return current
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                outcome = "timed_out"
                raise _CodexNativeInputUndelivered(_CODEX_COMPACTING_FAILURE)
            await asyncio.sleep(min(_BRIDGE_STATE_SLOW_POLL_SECONDS, remaining))
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        log_input_event(
            _logger,
            "codex_native_compaction_wait",
            session_id=state.session_id,
            thread_id=state.thread_id,
            native_turn_id=state.active_turn_id,
            stage="compaction",
            outcome=outcome,
        )


async def _inject_codex_turn_once(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
    strict_steer: bool = False,
    require_matching_ack: bool = False,
) -> _CodexInjectionResult:
    """Steer an active turn or start one, recovering one proven stale steer."""
    if state.active_turn_id is None:
        if strict_steer:
            raise _CodexStrictSteerRefused("no_active_turn", "No active Codex turn to steer.")
        return await _start_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )

    expected_turn_id = state.active_turn_id
    try:
        acceptance = await _steer_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
            require_matching_ack=require_matching_ack,
        )
        return acceptance, None
    except CodexAppServerResponseError as error:
        if not is_stale_active_turn_error(error):
            raise

    # Codex authoritatively says A is no longer the active turn (it ended, or a
    # newer turn B replaced it). Clear A only if it is still the bridge's value;
    # a concurrent turn/started(B) must survive this recovery.
    clear_active_turn_id_if_matches(bridge_dir, expected_turn_id)
    if strict_steer:
        raise _CodexStrictSteerRefused(
            "no_active_turn",
            "Codex turn ended before steering could be injected.",
        )
    recovered_state = read_bridge_state(bridge_dir)
    if recovered_state is None or recovered_state.session_id != state.session_id:
        raise RuntimeError("Codex native bridge changed while recovering a stale turn")
    if recovered_state.active_turn_id is not None:
        _logger.info(
            "Codex native stale steer raced with a newer turn; steering turn_id=%s",
            recovered_state.active_turn_id,
        )
        acceptance = await _steer_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=recovered_state,
            input_items=input_items,
        )
        return acceptance, None
    _logger.info("Codex native reconciled completed stale turn: turn_id=%s", expected_turn_id)
    return await _start_codex_turn(
        client,
        bridge_dir=bridge_dir,
        state=recovered_state,
        input_items=input_items,
        settings_overrides=settings_overrides,
    )


class CodexNativeExecutor(Executor):
    """
    Harness-side executor for ``omnigent codex`` web UI turns.

    :param bridge_dir: Optional bridge directory override. ``None``
        reads :data:`CODEX_NATIVE_BRIDGE_DIR_ENV_VAR`.
    """

    def __init__(
        self,
        bridge_dir: Path | None = None,
        *,
        kit_session_home: KitSessionHomeConfig | None = None,
    ) -> None:
        self._bridge_dir = bridge_dir or _bridge_dir_from_env()
        self._request_session_id = _request_session_id_from_env()
        self._kit_session_home = (
            kit_session_home
            if kit_session_home is not None
            else kit_session_home_config_from_env()
        )
        self._owned_turn_state: CodexNativeBridgeState | None = None
        self._owned_socket_identity: tuple[int, int] | None = None
        self._abandoned_turn_state: CodexNativeBridgeState | None = None
        # Serializes injection into the shared native Codex thread.
        # ``run_turn`` (initiating message) and ``enqueue_session_message``
        # (mid-turn steering) run concurrently against this one cached
        # instance. Each reads the active turn id, decides
        # ``turn/start`` vs ``turn/steer``, makes the RPC, then writes
        # the new turn id back. Without this lock two concurrent
        # injections race that read-decide-write — both can see "no
        # active turn" and double-start, or clobber ``active_turn_id``.
        # See designs/NATIVE_INJECTION_SERIALIZATION.md. Relies on the
        # adapter caching one executor per conversation.
        self._inject_lock = asyncio.Lock()
        # Populated only by a trusted picker owner with a verified launch.
        # No environment, config or model-name fallback enables this path.
        self._provider_switch: ProviderSwitch | None = None
        self._active_pick_record: PendingModelPickRecord | None = None

    def _persist_switch_state(self, switch: ProviderSwitch) -> None:
        record = self._active_pick_record
        if record is None:
            return
        if switch.pending is None:
            if switch.consumed:
                clear_pending_model_pick(
                    self._bridge_dir,
                    pick_id=record.pick_id,
                    expected_input_id=switch.intent.input_id,
                    expected_attempt_id=switch.intent.attempt_id,
                )
                self._active_pick_record = None
                if self._provider_switch is switch:
                    self._provider_switch = None
            return
        expected_states_by_target: dict[str, tuple[str, ...]] = {
            "settings": ("staged", "settings"),
            "delivery": ("settings", "delivery"),
            "rollback": ("settings", "delivery", "rollback"),
        }
        updated = replace(
            record,
            state=switch.pending,
            model=switch.intent.model,
            wire_model=switch.wire_model,
            effort=switch.effort,
            previous_effort=switch.previous_effort,
            input_id=switch.intent.input_id,
            attempt_id=switch.intent.attempt_id,
            turn_id=switch.turn_id,
            previous_seen=switch.previous_seen,
        )
        ok = transition_pending_model_pick(
            self._bridge_dir,
            updated,
            expected_states=expected_states_by_target[switch.pending],
            expected_input_id=switch.intent.input_id,
            expected_attempt_id=switch.intent.attempt_id,
        )
        if not ok:
            raise SwitchRefused("The pending model switch changed concurrently.")
        self._active_pick_record = updated

    def _hydrate_pending_pick(
        self,
        state: CodexNativeBridgeState | None,
        *,
        attrs: Mapping[str, object],
        settings_overrides: Mapping[str, object],
        is_full_user_turn: bool,
        for_reconcile: bool = False,
    ) -> tuple[ProviderSwitch | None, KitSessionBinding | None]:
        binding = read_kit_session_binding(self._bridge_dir)
        record = read_pending_model_pick(self._bridge_dir)
        cached = self._active_pick_record
        if self._provider_switch is not None:
            if cached is None or (record is not None and record.pick_id == cached.pick_id):
                return self._provider_switch, binding
            # The forwarder may already have settled this delivery, even
            # while the runner keeps its executor for the following input.
            self._provider_switch = None
            self._active_pick_record = None
            if cached.state == "delivery" and cached.input_id == attrs.get("input_stable_id"):
                raise _StaleDeliveryRetryBlocked(cached)
        if record is None or state is None:
            return None, binding
        owner = binding or live_picker_owner(self._bridge_dir, state)
        if owner is None:
            raise SwitchRefused("Cannot verify the original Codex session.")
        matches_binding = pending_pick_matches_instance(record, owner, state)
        same_home = pending_pick_matches_session_home(record, owner, state)
        if not matches_binding:
            if record.state == "staged":
                if not record.input_id:
                    if not same_home:
                        raise SwitchRefused(
                            "The original Codex instance changed. Select the model again."
                        )
                    # A verified relaunch in the same private home preserves
                    # unclaimed intent. A live-only owner cannot cross homes.
                else:
                    clear_pending_model_pick(
                        self._bridge_dir,
                        pick_id=record.pick_id,
                        expected_state="staged",
                        expected_input_id=record.input_id,
                        expected_attempt_id=record.attempt_id,
                    )
                    return None, binding
            elif (
                for_reconcile
                and same_home
                and record.state in {"settings", "delivery", "rollback"}
                and record.input_id
                and record.attempt_id
            ):
                assert binding is not None
                matches_binding = True
            elif for_reconcile:
                return None, binding
            elif (
                same_home
                and record.state == "delivery"
                and attrs.get("input_stable_id") == record.input_id
            ):
                raise _StaleDeliveryRetryBlocked(record)
            else:
                raise SwitchRefused("The previous model switch belongs to a different instance.")
        kit_cfg = self._kit_session_home or KitSessionHomeConfig()

        async def _invoke(*args: str) -> dict[str, object]:
            return await invoke_kit_cli(kit_cfg, *args)

        def _verify(st: CodexNativeBridgeState, cl: CodexAppServerClient) -> bool:
            return verify_kit_bridge_instance(self._bridge_dir, owner, st, cl)

        async def _target_history(model: str) -> str | None:
            # Ask Kit for the target instance identity only. An ordinary
            # thread-bound resolve would reject the deliberate provider change.
            try:
                target = await resolve_kit_session_launch(
                    kit_cfg, model=model, bridge_dir=self._bridge_dir
                )
            except KitSessionHomeRefused as exc:
                raise SwitchRefused("The target provider could not be verified.") from exc
            if (
                not target.explicit
                or target.model != model
                or target.provider != model.partition("/")[0]
            ):
                raise SwitchRefused("The target provider changed before delivery.")
            if target.kind == "backend":
                return None
            if (
                target.kind != "official"
                or not target.isolated_official
                or binding is None
                or not binding.isolated_official
                or not binding.host
                or target.host != binding.host
                or target.launch_binding_ref != binding.launch_binding_ref
                or target.readiness_generation != binding.readiness_generation
                or target.policy_revision != binding.policy_revision
                or not binding.last_completed_turn_id
            ):
                raise SwitchRefused(
                    "The selected login cannot resume this thread. The original session was kept."
                )
            return binding.last_completed_turn_id

        if record.state == "staged":
            if for_reconcile or not is_full_user_turn:
                return None, binding
            if state.pending_server_request_ids:
                raise SwitchRefused("A pending Codex request must finish before switching models.")
            if settings_overrides.get("model") not in (None, record.model, record.previous_model):
                raise SwitchRefused("The current request conflicts with the pending selection.")
            input_id = attrs.get("input_stable_id")
            attempt_id = attrs.get("delivery_attempt_id")
            if not isinstance(input_id, str) or not input_id:
                raise SwitchRefused("Missing input identity for the selected model.")
            if not isinstance(attempt_id, str) or not attempt_id:
                raise SwitchRefused("Missing delivery identity for the selected model.")
            if record.input_id is not None and record.input_id != input_id:
                raise SwitchRefused("Another input already owns the pending selection.")
            claimed = claim_pending_model_pick(
                self._bridge_dir,
                pick_id=record.pick_id,
                input_id=input_id,
                attempt_id=attempt_id,
            )
            if claimed is None:
                raise SwitchRefused(
                    "The staged model selection changed concurrently. This input was not sent."
                )
            switch = ProviderSwitch(
                intent=PickerIntent(
                    session_id=claimed.session_id,
                    thread_id=claimed.thread_id,
                    input_id=input_id,
                    attempt_id=attempt_id,
                    source_provider=claimed.source_provider,
                    previous_model=claimed.previous_model,
                    model=claimed.model,
                ),
                invoke=_invoke,
                verify_instance=_verify,
                metadata=claimed.metadata,
                effort=claimed.effort,
                reset_effort=claimed.reset_effort,
                target_history=_target_history,
                verify_history=isinstance(owner, LivePickerOwner) or not matches_binding,
                expected_last_turn=(
                    binding.last_completed_turn_id
                    if binding is not None and not matches_binding
                    else None
                ),
            )
            self._active_pick_record = claimed
            self._provider_switch = switch
            return switch, binding

        if not record.input_id or not record.attempt_id:
            if for_reconcile:
                return None, binding
            raise SwitchRefused("The previous model switch is incomplete.")
        switch = ProviderSwitch(
            intent=PickerIntent(
                session_id=record.session_id,
                thread_id=record.thread_id,
                input_id=record.input_id,
                attempt_id=record.attempt_id,
                source_provider=record.source_provider,
                previous_model=record.previous_model,
                model=record.model,
            ),
            invoke=_invoke,
            verify_instance=_verify,
            metadata=record.metadata,
            wire_model=record.wire_model,
            effort=record.effort,
            previous_effort=record.previous_effort,
            previous_seen=record.previous_seen,
            verify_history=isinstance(owner, LivePickerOwner),
        )
        switch.consumed = True
        switch.pending = record.state
        switch.turn_id = record.turn_id
        self._active_pick_record = record
        self._provider_switch = switch
        return switch, binding

    async def stage_model_pick(self, switch: ProviderSwitch) -> None:
        """Bind one explicit selection to its initial input, separate from defaults."""
        async with self._inject_lock:
            old = self._provider_switch
            if old is not None and (
                old.unresolved or old.intent.input_id == switch.intent.input_id
            ):
                raise SwitchRefused("The preceding model selection needs reconciliation.")
            self._active_pick_record = None
            self._provider_switch = switch

    async def reconcile_model_pick(self) -> None:
        """Settle a terminal picker turn without sending any input."""
        async with self._inject_lock:
            state = read_bridge_state(self._bridge_dir)
            if (
                state is None
                or state.active_turn_id
                or not _session_is_active(state.session_id, self._request_session_id)
            ):
                return
            switch, _ = self._hydrate_pending_pick(
                state,
                attrs={},
                settings_overrides={},
                is_full_user_turn=False,
                for_reconcile=True,
            )
            if switch is None or not switch.unresolved:
                return
            client = await _connect_to_app_server(state)
            if client is None:
                return
            try:
                await self._settle_model_pick(switch, state, client)
            finally:
                await client.close()

    async def _settle_model_pick(
        self, switch: ProviderSwitch, state: CodexNativeBridgeState, client: CodexAppServerClient
    ) -> None:
        def check_idle() -> None:
            _require_idle_switch(self._bridge_dir, state, client, switch)

        async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
            confirmed = await switch.reconcile(state, client, check_idle)
        if confirmed is not None:
            check_idle()
            try:
                if self._active_pick_record is not None:
                    await asyncio.to_thread(
                        finish_confirmed_pick,
                        self._bridge_dir,
                        state,
                        self._active_pick_record,
                        switch.turn_id,
                    )
                    self._active_pick_record = None
                    self._provider_switch = None
                else:
                    await asyncio.to_thread(
                        mirror_applied_codex_settings,
                        self._bridge_dir,
                        {
                            "model": confirmed,
                            **({"effort": switch.effort} if switch.effort else {}),
                        },
                        expected_state=state,
                    )
            except CodexSettingsMirrorError as exc:
                self._persist_switch_state(switch)
                raise SwitchRefused(str(exc)) from exc
            switch.pending = None
            self._persist_switch_state(switch)
            if (
                self._kit_session_home is not None
                and self._kit_session_home.completion_observations_path is not None
            ):
                with contextlib.suppress(Exception):
                    await refresh_compaction_after_turn(
                        self._bridge_dir,
                        client=client,
                        config=self._kit_session_home,
                        status="completed",
                        model=confirmed,
                    )
        else:
            self._persist_switch_state(switch)

    def supports_streaming(self) -> bool:
        """:returns: ``False`` because output is emitted by the native forwarder."""
        return False

    def supports_live_message_queue(self) -> bool:
        """:returns: ``True`` because active turns accept ``turn/steer``."""
        return True

    def preserves_message_content_blocks(self) -> bool:
        """:returns: ``True`` to preserve attachments and text provenance when steering."""
        return True

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        """
        Steer an active native Codex turn.

        :param session_key: Adapter session key. The native bridge is
            per conversation, so this value is only used for API parity.
        :param content: User-supplied content, usually a string.
        :returns: ``True`` when Codex accepted the steering message.
        """
        del session_key
        if goal_objective_from_content(content) is not None:
            # Keep goal setup in run_turn so a refused live message cannot replay it.
            return False
        input_items = _content_to_input_items(content, self._bridge_dir)
        if not input_items:
            return False
        # Serialized against run_turn so the read-decide-RPC-write below
        # is atomic with respect to the initiating-message injection.
        async with self._inject_lock:
            state = read_bridge_state(self._bridge_dir)
            switch = self._provider_switch
            if switch is not None and (
                switch.unresolved
                or switch.intent.input_id == current_input_attributes().get("input_stable_id")
            ):
                return False
            pending_disk = read_pending_model_pick(self._bridge_dir)
            if pending_disk is not None:
                # A queued full input must reach the idle picker path, never steer.
                return False
            if state is None or not _session_is_active(state.session_id, self._request_session_id):
                _logger.info("Codex native injection skipped: bridge state missing or inactive")
                return False
            if state.active_turn_id is None:
                _logger.info("Codex native injection skipped: no active turn")
                return False
            client = await _connect_to_app_server(state)
            if client is None:
                return False
            try:
                _require_codex_binding(self._bridge_dir, state)
                shell_command = _shell_command_from_content(content)
                if shell_command is not None:
                    await _run_codex_shell_command(
                        client, bridge_dir=self._bridge_dir, state=state, command=shell_command
                    )
                else:
                    _, started_state = await _inject_codex_turn(
                        client,
                        bridge_dir=self._bridge_dir,
                        state=state,
                        input_items=input_items,
                        settings_overrides={},
                    )
                    if started_state is not None:
                        self._record_owned_turn(started_state)
            except Exception as exc:
                ambiguous = isinstance(exc, InjectionDeliveryAmbiguous)
                _logger.warning(
                    "Codex native turn/steer failed",
                    exc_info=True,
                    extra=with_input_attributes(
                        debug_event(
                            "codex_turn_injection_failed",
                            session_id=state.session_id,
                            turn_id=state.active_turn_id,
                            initial_native_turn_id=state.active_turn_id,
                            thread_id=state.thread_id,
                            rpc_error_code=exc.code
                            if isinstance(exc, CodexAppServerResponseError)
                            else None,
                            stage="native_rpc",
                            outcome="ambiguous" if ambiguous else "error",
                        )
                    ),
                )
                if ambiguous:
                    raise
                return False
            finally:
                await client.close()
            return True

    async def interrupt_session(self, session_key: str) -> bool:
        """
        Interrupt the active native Codex turn and any in-flight MCP startup.

        Stop means "stop everything": the active turn (which codex may be
        holding back until MCP startup settles) is interrupted with its
        recorded turn id, and a still-pending MCP startup round is
        cancelled the way the Codex TUI does — ``turn/interrupt`` with an
        empty turn id (its ``startup_interrupt``). Either alone also works:
        no recorded turn cancels just the startup; no pending startup
        interrupts just the turn. A turn start awaiting Codex's acknowledgment is
        waited for, so the turn Codex accepted is the one interrupted.

        Abandoned-executor cleanup uses its acknowledged owned turn snapshot
        and leaves shared startup state untouched.

        :param session_key: Adapter session key. Unused because the
            bridge is per conversation.
        :returns: ``True`` when an interrupt or a startup cancel was sent.
        """
        del session_key
        if self._abandoned_turn_state is not None:
            state = self._current_owned_turn()
            if state != self._abandoned_turn_state:
                return False
        else:
            state = read_bridge_state(self._bridge_dir)
            turn_start = _TURN_STARTS_IN_FLIGHT.get(self._bridge_dir)
            if state is not None and state.active_turn_id is None and turn_start is not None:
                # Codex may have accepted a turn whose id the start is about to record.
                await turn_start.wait()
            state = read_bridge_state(self._bridge_dir)
        if state is None:
            return False
        # Flip the local map first: the cancelled record is what the web
        # band and turn-error text read, even if Codex never acknowledges.
        # Unlike the runner's Stop handler, the flipped map is not
        # published here — the inner process has no server client; web
        # Stop routes through the runner handler, which does publish.
        pending = (
            []
            if self._abandoned_turn_state is not None
            else cancel_pending_mcp_startup(self._bridge_dir)
        )
        if state.active_turn_id is None and not pending:
            return False
        client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native",
        )
        await client.connect()
        try:
            if pending:
                # Startup interrupt first and best-effort: the local
                # cancel above already updated what Omnigent shows, and a
                # failure here must not block the active-turn interrupt.
                try:
                    await client.request(
                        "turn/interrupt",
                        {"threadId": state.thread_id, "turnId": ""},
                    )
                except Exception:
                    _logger.warning("Codex native MCP startup interrupt failed", exc_info=True)
                _logger.info("Codex native MCP startup cancelled: %s", ", ".join(pending))
            if state.active_turn_id is not None:
                try:
                    await client.request(
                        "turn/interrupt",
                        {
                            "threadId": state.thread_id,
                            "turnId": state.active_turn_id,
                        },
                    )
                except CodexAppServerResponseError as error:
                    # The recorded turn already ended or was replaced by a
                    # newer one, so there is nothing left to interrupt — not a
                    # failure. The local cancel map was already flipped above.
                    if not is_stale_active_turn_error(error):
                        raise
                    # Drop the stale record unless a newer turn/started already
                    # replaced it.
                    clear_active_turn_id_if_matches(self._bridge_dir, state.active_turn_id)
                    _logger.info(
                        "Codex native interrupt skipped: recorded turn %s already superseded (%s)",
                        state.active_turn_id,
                        error.message,
                    )
        finally:
            await client.close()
        return True

    async def keep_warm(self, *, attempt_id: str, family: str) -> dict[str, Any]:
        """
        Ping the live Codex thread with a guarded ephemeral-fork turn
        (keep-warm).

        The fork runs on its own thread, so the main thread stays fully
        usable during the ping — no inject lock is held, and a real message
        arriving meanwhile reaches the pane undisturbed. A running turn
        (``active_turn_id`` set) skips ``busy``: Codex approvals and
        user-input requests only exist inside a turn, so this also keeps a
        pending synchronous card undisturbed. The receipt's usage is the
        fork turn's last ``thread/tokenUsage/updated`` breakdown.

        :param attempt_id: Server-allocated ping attempt id, echoed on the
            receipt.
        :param family: Model family from the server; unused — this channel
            only ever serves ``"codex"``.
        :returns: The normalized receipt dict.
        """
        del family
        try:
            state = read_bridge_state(self._bridge_dir)
            if state is None:
                return keep_warm_receipt(attempt_id, outcome="skipped", reason="no_live_client")
            if state.active_turn_id is not None:
                return keep_warm_receipt(attempt_id, outcome="skipped", reason="busy")
            client = client_for_transport(
                state.socket_path,
                client_name="omnigent-codex-native",
            )
            try:
                # Inside the try: a failed initialize handshake can still have
                # opened the client, which must be closed.
                await client.connect()
                result = await drive_keep_warm_ping(
                    request=client.request,
                    respond=client.respond,
                    events_for=lambda _fork_id: client.iter_events(),
                    parent_thread_id=state.thread_id,
                )
            finally:
                await client.close()
        except Exception:
            _logger.exception(
                "codex-native: keep-warm ping failed",
                extra={"session_id": self._request_session_id},
            )
            return keep_warm_receipt(attempt_id, outcome="failed", reason="harness_error")
        return keep_warm_result_receipt(attempt_id, result)

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """
        Send the latest user message to the native Codex app-server.

        :param messages: Conversation history in executor message
            shape. The latest user message is delivered to Codex.
        :param tools: Tool schemas from Omnigent. Ignored here;
            native Codex owns its own tool surface.
        :param system_prompt: System prompt from the agent spec. Native
            startup instructions are configured before the app-server launches.
        :param config: Per-turn executor config. Model and reasoning effort
            apply via ``thread/settings/update`` before starting the turn.
        :returns: Async iterator yielding one terminal event. While the runner
            records Codex as still starting, it first yields a wait notice and
            keep-alives (see :func:`_wait_out_codex_startup`); after any wait for
            Codex, one more :class:`ExecutorWait` precedes the submission so the
            adapter can honor a Stop that arrived meanwhile.
        """
        del tools, system_prompt
        settings_overrides = _model_effort_overrides(config)
        latest_user_content = _latest_user_content(messages)
        try:
            side_question = side_chat.side_chat_question_from_content(latest_user_content)
        except OmnigentError as exc:
            yield ExecutorError(
                message=exc.message, code=exc.code, undelivered=True, preserve_session=True
            )
            return
        shell_command = _shell_command_from_content(latest_user_content)
        if shell_command is not None and not native_shell_command_is_authorized(shell_command):
            failure = _CODEX_SHELL_AUTHORIZATION_REQUIRED
            yield ExecutorError(
                message=failure.message,
                code=failure.code,
                title=failure.title,
                remediation=failure.remediation,
                undelivered=True,
                preserve_session=True,
            )
            return
        goal_objective = goal_objective_from_content(latest_user_content)
        if goal_objective is not None:
            # Reject over-long objectives here so the app-server's raw
            # JSON-RPC -32600 error never reaches the user.
            length_error = goal_objective_length_error(goal_objective)
            if length_error is not None:
                yield ExecutorError(message=length_error, undelivered=True, preserve_session=True)
                return
        input_items: list[dict[str, object]] = (
            [{"type": "text", "text": goal_objective}]
            if goal_objective is not None
            else _content_to_input_items(latest_user_content, self._bridge_dir)
        )
        if not input_items:
            yield ExecutorError(
                message="Codex native turn had no user input to send", preserve_session=True
            )
            return
        # Wait for the bridge to boot OUTSIDE the injection lock. Poll quickly
        # during the expected startup window, then back off. Once state exists,
        # the decision/RPC/write below runs under the lock — re-reading state
        # so it's atomic with respect to a steer that landed during the wait.
        state = read_bridge_state(self._bridge_dir)
        waited_seconds = 0.0
        max_wait_seconds = _LEGACY_BRIDGE_STATE_WAIT_SECONDS
        startup_timeout_observed = False
        if state is None:
            max_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
            startup_timeout_observed = max_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS
            if startup_timeout_observed:
                _logger.debug(
                    "Codex bridge-state wait extended from %.2f to %.2f seconds by startup marker",
                    _LEGACY_BRIDGE_STATE_WAIT_SECONDS,
                    max_wait_seconds,
                )

        error_msg: str | None = None
        refusal_code: str | None = None
        startup_failure: CodexStartupFailure | None = None
        undelivered = False
        delivery_unconfirmed = False
        preserve_session = False
        native_acceptance: NativeTurnAcceptance | None = None
        startup_wait_announced = False
        waited_for_codex = False
        deferred: tuple[ProviderSwitch, CodexNativeBridgeState] | None = None
        waiting_pick: str | None = None
        while True:
            if deferred is not None or waiting_pick is not None:
                # Let Stop and the forwarder run. Recheck ownership and idleness
                # under the injection lock before exchanging the selection.
                yield ExecutorWait()
                await asyncio.sleep(_BRIDGE_STATE_SLOW_POLL_SECONDS)
            if state is None:
                waited_for_codex = True
                (
                    state,
                    waited_seconds,
                    max_wait_seconds,
                    startup_timeout_observed,
                ) = await _wait_for_bridge_state(
                    self._bridge_dir,
                    waited_seconds=waited_seconds,
                    max_wait_seconds=max_wait_seconds,
                    startup_timeout_observed=startup_timeout_observed,
                )
            if state is None and _codex_startup_pending(self._bridge_dir):
                async for wait_event in _wait_out_codex_startup(
                    self._bridge_dir,
                    session_id=self._request_session_id,
                    announce=not startup_wait_announced,
                ):
                    yield wait_event
                startup_wait_announced = True
                state = read_bridge_state(self._bridge_dir)
                if state is None and read_bridge_startup_error(self._bridge_dir) is None:
                    # The record cleared ahead of the bridge state (a sign-in finished
                    # just then): wait for the state with a fresh budget, as at launch.
                    waited_seconds = 0.0
                    max_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
                    continue
            if waited_for_codex and state is not None:
                # Stop is seen only between events: let the adapter look before submitting.
                yield ExecutorWait()

            # No client-side wait for Codex MCP startup: the app-server accepts
            # ``turn/start`` mid-startup and defers execution until the round
            # settles (verified against codex 0.142.5), so sending immediately
            # is safe. The web UI's MCP-startup band explains the wait.

            # Serialized against enqueue_session_message: the
            # turn/start-vs-turn/steer decision, the RPC, and the
            # active_turn_id write must be atomic with respect to mid-turn
            # steering. The terminal event is yielded after the lock releases.
            async with self._inject_lock:
                state_read = read_bridge_state_result(self._bridge_dir)
                state = state_read.state
                attrs = current_input_attributes()
                is_full_user_turn = (
                    messages[-1].get("role") == "user"
                    and shell_command is None
                    and goal_objective is None
                    and side_question is None
                    and (config is None or (config.extra or {}).get("delivery_mode") != "steer")
                )
                kit_binding: KitSessionBinding | None = None
                switch_hydration_error: SwitchRefused | None = None
                stale_delivery_retry: PendingModelPickRecord | None = None
                try:
                    if is_full_user_turn and (waiting_pick or (state and state.active_turn_id)):
                        queued = read_pending_model_pick(self._bridge_dir)
                        if waiting_pick and (
                            queued is None
                            or queued.pick_id != waiting_pick
                            or queued.state != "staged"
                        ):
                            raise SwitchRefused("The queued selection changed before delivery.")
                        if (
                            state is not None
                            and state.active_turn_id
                            and queued is not None
                            and queued.state == "staged"
                            and queued.input_id is None
                        ):
                            # Do not bind an input to a busy process. At idle,
                            # hydrate from the currently verified incarnation.
                            waiting_pick = queued.pick_id
                            continue
                    switch, kit_binding = self._hydrate_pending_pick(
                        state,
                        attrs=attrs,
                        settings_overrides=settings_overrides,
                        is_full_user_turn=is_full_user_turn,
                    )
                except _StaleDeliveryRetryBlocked as exc:
                    switch = None
                    kit_binding = read_kit_session_binding(self._bridge_dir)
                    stale_delivery_retry = exc.record
                except SwitchRefused as exc:
                    switch = None
                    kit_binding = read_kit_session_binding(self._bridge_dir)
                    switch_hydration_error = exc
                same_input = switch is not None and switch.intent.input_id == attrs.get(
                    "input_stable_id"
                )
                full_pick = (
                    switch is not None
                    and state is not None
                    and not switch.consumed
                    and switch.intent.matches(state, attrs)
                    and settings_overrides.get("model")
                    in (None, switch.intent.model, switch.intent.previous_model)
                    and is_full_user_turn
                    and (config is not None or self._active_pick_record is not None)
                )
                if stale_delivery_retry is not None:
                    if stale_delivery_retry.turn_id is not None:
                        refusal_code = "codex_input_already_received"
                        error_msg = (
                            "Codex already received this input. It was not submitted again."
                        )
                    else:
                        startup_failure = _CODEX_DELIVERY_UNCONFIRMED_FAILURE
                        error_msg = startup_failure.message
                        delivery_unconfirmed = True
                    undelivered = False
                    preserve_session = True
                    break
                elif switch_hydration_error is not None:
                    refusal_code = "codex_model_switch_refused"
                    error_msg = str(switch_hydration_error)
                    undelivered = True
                    preserve_session = True
                    break
                elif deferred is not None and (
                    switch is not deferred[0]
                    or state is None
                    or not _codex_binding_matches(state, deferred[1])
                ):
                    error_msg = "The Codex session changed while waiting to switch models."
                    undelivered = preserve_session = True
                    break
                elif state is None:
                    startup_error = read_bridge_startup_error(self._bridge_dir)
                    if startup_error is None and not startup_timeout_observed:
                        # The runner may publish the configured-command marker
                        # in the instant after the wait's final re-read, or
                        # while a steer held this lock. Re-read once more
                        # before surfacing the generic miss and resume the
                        # bounded wait — the allowance is still granted at
                        # most once — so the executor keeps outwaiting a
                        # forwarder healthily inside its advertised budget.
                        advertised_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
                        if advertised_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS:
                            extended_wait_seconds = max(
                                max_wait_seconds,
                                waited_seconds + advertised_wait_seconds,
                            )
                            _logger.debug(
                                "Codex bridge-state wait extended from %.2f to %.2f "
                                "seconds by startup marker",
                                max_wait_seconds,
                                extended_wait_seconds,
                            )
                            max_wait_seconds = extended_wait_seconds
                            startup_timeout_observed = True
                            continue
                    # A record with a semantic code is user-facing as written: the
                    # runner already phrased the cause and the next step.
                    startup_failure = (
                        read_bridge_startup_failure(self._bridge_dir) if startup_error else None
                    )
                    if (
                        startup_failure is not None
                        and startup_failure.code == CODEX_STARTUP_PENDING_CODE
                    ):
                        # Recorded again since the hold ended: hold once more, keeping no
                        # still-starting cause for a later, unrelated failure to report.
                        startup_failure = None
                        continue
                    if startup_failure is not None and not startup_failure.code:
                        startup_failure = None
                    error_msg = (
                        startup_failure.message
                        if startup_failure is not None
                        else f"Codex native thread never started: {startup_error}"
                        if startup_error
                        else "Codex native bridge state is missing"
                    )
                    _logger.info(
                        "Codex native bridge unavailable before input delivery",
                        extra=with_input_attributes(
                            debug_event(
                                "codex_bridge_state_unavailable",
                                session_id=self._request_session_id,
                                bridge_state_status=state_read.status,
                                bridge_state_errno=state_read.os_errno,
                                wait_sleep_ms=round(waited_seconds * 1000),
                                wait_budget_ms=round(max_wait_seconds * 1000),
                                startup_wait_extended=startup_timeout_observed,
                                startup_error_present=startup_error is not None,
                                startup_failure_coded=startup_failure is not None,
                            )
                        ),
                    )
                    undelivered = True
                elif not _session_is_active(state.session_id, self._request_session_id):
                    error_msg = "Codex native session is no longer active"
                    undelivered = True
                elif (
                    state.active_turn_id
                    and switch is not None
                    and full_pick
                    and not state.pending_shell_command_id
                    and not state.active_shell_turn_id
                    and not state.pending_server_request_ids
                ):
                    deferred = (switch, state)
                    continue
                elif (client := await _connect_to_app_server(state)) is None:
                    # Nothing reached the app-server, so the sender's copy is the only record.
                    startup_failure = CODEX_APP_SERVER_STOPPED
                    error_msg = startup_failure.message
                    undelivered = True
                else:
                    try:
                        _require_codex_binding(self._bridge_dir, state)
                        if switch is not None and switch.unresolved:
                            try:
                                await self._settle_model_pick(switch, state, client)
                                if switch.unresolved:
                                    raise SwitchRefused(
                                        "The previous model change is unconfirmed."
                                    )
                            except Exception as exc:
                                raise SwitchRefused(
                                    "The previous switch is unresolved. This input was not sent."
                                ) from exc
                            if same_input:
                                raise SwitchRefused(
                                    "The original model-switch input was not submitted again."
                                )
                            if self._provider_switch is None:
                                switch = None
                                same_input = False
                                full_pick = False
                        if switch is not None and same_input:
                            if not full_pick:
                                raise SwitchRefused(
                                    "A model change requires its original idle user turn."
                                )
                            switch.require_current(state, client)
                            if state.pending_shell_command_id or state.active_shell_turn_id:
                                state = await _wait_for_shell_completion(
                                    client, self._bridge_dir, state
                                )
                                if state.active_turn_id:
                                    deferred = (switch, state)
                                    continue
                                switch.require_current(state, client)
                            try:
                                native_acceptance, started_state = await _start_codex_turn(
                                    client,
                                    bridge_dir=self._bridge_dir,
                                    state=state,
                                    input_items=input_items,
                                    settings_overrides=settings_overrides,
                                    switch=switch,
                                    on_switch_state=self._persist_switch_state,
                                )
                            except (InjectionDeliveryAmbiguous, SwitchRefused):
                                raise
                            except Exception as exc:
                                raise SwitchRefused(
                                    "Model settings are unconfirmed. This input was not sent."
                                ) from exc
                            if started_state is not None:
                                self._record_owned_turn(started_state)
                        elif shell_command is not None:
                            await _run_codex_shell_command(
                                client,
                                bridge_dir=self._bridge_dir,
                                state=state,
                                command=shell_command,
                            )
                        elif side_question is not None:
                            # /side opens an ephemeral fork as its own sub-agent chat.
                            # The fork must happen on the forwarder's connection —
                            # it owns the fork's event stream, while this client
                            # closes as soon as the turn is submitted — so hand the
                            # question over and leave the main thread untouched.
                            side_chat.request_side_chat(self._bridge_dir, side_question)
                        else:
                            if kit_binding is not None:
                                requested_model = settings_overrides.get("model")
                                if isinstance(requested_model, str):
                                    req_provider, sep, _ = requested_model.partition("/")
                                    if sep and req_provider != "cxrouter":
                                        kit_cfg = self._kit_session_home or KitSessionHomeConfig()
                                        try:
                                            live_route = await query_kit_thread_route(
                                                kit_cfg, state.thread_id, require_row=False
                                            )
                                        except KitSessionHomeRefused as exc:
                                            raise SwitchRefused(
                                                "Cannot verify the current provider binding. "
                                                "This input was not sent."
                                            ) from exc
                                        if live_route is not None:
                                            expected_provider = live_route
                                        else:
                                            if (
                                                kit_binding.last_completed_turn_id is not None
                                                or kit_binding.last_completion_sequence != 0
                                            ):
                                                raise SwitchRefused(
                                                    "Cannot verify the current provider binding. "
                                                    "This input was not sent."
                                                )
                                            thread_reply = await client.request(
                                                "thread/read",
                                                {
                                                    "threadId": state.thread_id,
                                                    "includeTurns": True,
                                                },
                                            )
                                            thread_result = thread_reply.get("result")
                                            thread_obj = (
                                                thread_result.get("thread")
                                                if isinstance(thread_result, dict)
                                                else None
                                            )
                                            thread_turns = (
                                                thread_obj.get("turns")
                                                if isinstance(thread_obj, dict)
                                                else None
                                            )
                                            if not isinstance(thread_turns, list) or thread_turns:
                                                raise SwitchRefused(
                                                    "Cannot verify the current provider binding. "
                                                    "This input was not sent."
                                                )
                                            unmirrored = await asyncio.to_thread(
                                                read_unmirrored_codex_settings, self._bridge_dir
                                            )
                                            current_model = unmirrored.get(
                                                "model"
                                            ) or await asyncio.to_thread(
                                                read_codex_config_model, self._bridge_dir
                                            )
                                            current_provider = (
                                                current_model.partition("/")[0]
                                                if isinstance(current_model, str)
                                                and "/" in current_model
                                                else None
                                            )
                                            expected_provider = (
                                                current_provider
                                                if current_provider is not None
                                                and current_provider != "cxrouter"
                                                else kit_binding.provider
                                            )
                                        if (
                                            req_provider != expected_provider
                                            and not matches_saved_alias(
                                                self._bridge_dir,
                                                state.thread_id,
                                                requested_model,
                                                expected_provider,
                                            )
                                        ):
                                            raise SwitchRefused(
                                                "Cross-provider model changes require an "
                                                "explicit picker selection."
                                            )
                            if goal_objective is not None:
                                await _set_codex_goal(
                                    client, thread_id=state.thread_id, objective=goal_objective
                                )
                            strict_steer = bool(
                                config is not None
                                and (config.extra or {}).get("delivery_mode") == "steer"
                            )
                            if strict_steer:
                                assert config is not None
                                expected_turn = (config.extra or {}).get("expected_native_turn_id")
                                if (
                                    expected_turn is not None
                                    and expected_turn != state.active_turn_id
                                ):
                                    raise _CodexStrictSteerRefused(
                                        "approval_turn_changed",
                                        "The original approval turn has ended.",
                                    )
                                native_acceptance, started_state = await _inject_codex_turn(
                                    client,
                                    bridge_dir=self._bridge_dir,
                                    state=state,
                                    input_items=input_items,
                                    settings_overrides=settings_overrides,
                                    strict_steer=True,
                                    require_matching_ack=expected_turn is not None,
                                )
                            else:
                                native_acceptance, started_state = await _inject_codex_turn(
                                    client,
                                    bridge_dir=self._bridge_dir,
                                    state=state,
                                    input_items=input_items,
                                    settings_overrides=settings_overrides,
                                )
                            if started_state is not None:
                                self._record_owned_turn(started_state)
                    except SwitchRefused as exc:
                        if (
                            switch is not None
                            and same_input
                            and switch.pending is None
                            and self._active_pick_record is not None
                        ):
                            clear_pending_model_pick(
                                self._bridge_dir,
                                pick_id=self._active_pick_record.pick_id,
                                expected_input_id=switch.intent.input_id,
                                expected_attempt_id=switch.intent.attempt_id,
                            )
                            self._active_pick_record = None
                            if self._provider_switch is switch:
                                self._provider_switch = None
                        refusal_code = "codex_model_switch_refused"
                        error_msg = str(exc)
                        undelivered = True
                        preserve_session = True
                    except _CodexStrictSteerRefused as exc:
                        refusal_code = exc.reason
                        error_msg = exc.detail
                        undelivered = True
                        preserve_session = True
                    except Exception as exc:
                        settings_update_failed = isinstance(exc, _CodexNativeSettingsUpdateFailed)
                        if isinstance(exc, _CodexNativeSettingsUpdateFailed):
                            from omnigent.harnesses.codex_native.local_route_guard import (
                                CodexRoutedModelUnavailableError,
                            )

                            exc = exc.error
                            if isinstance(exc, CodexRoutedModelUnavailableError):
                                startup_failure = CodexStartupFailure(
                                    message=str(exc),
                                    code="codex_routed_model_unavailable",
                                    title="Codex routed model unavailable",
                                    remediation=(
                                        "Select an available routed model in the model picker "
                                        "or reset to automatic routing, then retry this message."
                                    ),
                                )
                            else:
                                startup_failure = _CODEX_SETTINGS_UPDATE_FAILED
                                if isinstance(exc, CodexAppServerResponseError) and exc.message:
                                    startup_failure = replace(
                                        startup_failure,
                                        message=f"{startup_failure.message}\n\n{exc.message}",
                                    )
                            undelivered = True
                            preserve_session = True
                        if isinstance(exc, InjectionDeliveryAmbiguous):
                            startup_failure = _CODEX_DELIVERY_UNCONFIRMED_FAILURE
                            delivery_unconfirmed = True
                        elif isinstance(exc, _CodexNativeInputUndelivered):
                            startup_failure = exc.failure
                            undelivered = True
                            preserve_session = exc.preserve_session
                        elif (
                            codex_resume_current_model_provider(exc) is not None
                            or codex_resume_unconfigured_model_provider(exc) is not None
                        ):
                            startup_failure = _CODEX_PROVIDER_CHANGED_FAILURE
                            undelivered = True
                            preserve_session = True
                        elif is_project_hooks_config_refusal(exc):
                            startup_failure = _CODEX_PROJECT_CONFIG_INVALID_FAILURE
                            undelivered = True
                            preserve_session = True
                        elif isinstance(
                            exc, CodexAppServerResponseError
                        ) and is_server_draining_error(exc):
                            startup_failure = CODEX_APP_SERVER_STOPPED
                            undelivered = True
                        elif isinstance(
                            exc, CodexAppServerResponseError
                        ) and is_compaction_steer_refusal(exc):
                            startup_failure = _CODEX_COMPACTING_FAILURE
                            undelivered = True
                        elif isinstance(exc, CodexAppServerResponseError) and (
                            limits := input_too_large_limits(exc)
                        ):
                            # Codex validated and refused the input; the session is unaffected.
                            startup_failure = _input_too_large_failure(*limits)
                            undelivered = True
                            preserve_session = True
                        _logger.exception(
                            "Codex native turn injection failed",
                            extra=with_input_attributes(
                                debug_event(
                                    "codex_turn_injection_failed",
                                    session_id=state.session_id,
                                    turn_id=state.active_turn_id,
                                    initial_native_turn_id=state.active_turn_id,
                                    thread_id=state.thread_id,
                                    rpc_error_code=(
                                        exc.code
                                        if isinstance(exc, CodexAppServerResponseError)
                                        else None
                                    ),
                                    stage="settings_update"
                                    if settings_update_failed
                                    else "native_rpc",
                                    outcome="undelivered" if undelivered else "error",
                                )
                            ),
                        )
                        error_msg = (
                            startup_failure.message
                            if startup_failure is not None
                            else f"Codex native executor error: {exc}"
                        )
                        if isinstance(exc, CodexAppServerResponseError) and (
                            is_server_draining_error(exc)
                            or is_stale_active_turn_error(exc)
                            or (exc.code == -32600 and exc.message == "invalid turn id")
                        ):
                            # These rejections establish that Codex did not submit the input.
                            refusal_code = "codex_native_input_refused"
                            undelivered = True
                        # Name the servers a still-unsettled MCP startup is
                        # blocked on — the most common cause of an injection
                        # failure this early in the session's life.
                        waiting = mcp_startup_waiting_detail(read_mcp_startup(self._bridge_dir))
                        if waiting and not undelivered:
                            error_msg = f"{error_msg} ({waiting})"
                    finally:
                        await client.close()
            break
        if error_msg is not None:
            # Never invite replay of an already accepted or uncertain original,
            # even when a retry failed before a new connection could be made.
            if switch is not None and same_input:
                if switch.turn_id is not None:
                    yield ExecutorError(
                        message="Codex already received this input. It was not submitted again.",
                        code="codex_input_already_received",
                        preserve_session=True,
                    )
                    return
                if switch.pending == "delivery":
                    startup_failure = _CODEX_DELIVERY_UNCONFIRMED_FAILURE
                    error_msg = startup_failure.message
                    undelivered = False
                    delivery_unconfirmed = True
            self._abandoned_turn_state = self._current_owned_turn()
            yield ExecutorError(
                message=error_msg,
                code=startup_failure.code if startup_failure is not None else refusal_code,
                title=startup_failure.title if startup_failure is not None else None,
                remediation=startup_failure.remediation if startup_failure is not None else None,
                # Transport loss after submission stays ambiguous unless Codex
                # explicitly rejected the input.
                undelivered=undelivered,
                # Only this executor's acknowledged turn can be abandoned; an
                # uncertain or refused submission cannot cancel another live turn.
                preserve_session=self._abandoned_turn_state is None
                or preserve_session
                or delivery_unconfirmed
                or (
                    startup_failure is not None
                    and startup_failure.code
                    in {"codex_shell_busy", "codex_shell_authorization_required"}
                )
                or (undelivered and state is not None and state.active_turn_id is not None),
            )
        else:
            yield TurnComplete(
                response=None,
                input_received=native_acceptance is not None,
                native_acceptance=native_acceptance,
            )

    def _record_owned_turn(self, state: CodexNativeBridgeState) -> None:
        self._owned_turn_state = state
        self._owned_socket_identity = _socket_identity(state.socket_path)

    def _current_owned_turn(self) -> CodexNativeBridgeState | None:
        """Retain acknowledged ownership only within the live app-server transport."""
        owned = self._owned_turn_state
        current = read_bridge_state(self._bridge_dir)
        if owned is not None and (
            current is None
            or current.active_turn_id is None
            or (current.session_id, current.thread_id, current.socket_path, current.codex_home)
            != (owned.session_id, owned.thread_id, owned.socket_path, owned.codex_home)
            or _socket_identity(owned.socket_path) != self._owned_socket_identity
        ):
            self._owned_turn_state = None
            self._owned_socket_identity = None
        return self._owned_turn_state


def _socket_identity(transport: str) -> tuple[int, int] | None:
    """Detect a replaced Unix socket even when its published path is reused."""
    if transport.startswith(("ws://", "wss://")):
        return None
    try:
        stat = Path(transport).stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def _model_effort_overrides(config: ExecutorConfig | None) -> dict[str, object]:
    """
    Build the model and effort settings for the next web turn.

    Explicit per-turn selections apply via ``thread/settings/update`` before
    ``turn/start``. Missing selections retain the native thread's settings.

    :param config: Per-turn executor config, or ``None``.
    :returns: Settings overrides, empty when nothing is pinned.
    """
    if config is None:
        return {}
    overrides: dict[str, object] = {}
    model = config.model
    if isinstance(model, str) and model:
        overrides["model"] = model
    from omnigent.util.reasoning_effort import CODEX_PERSISTENT_EFFORT

    raw_effort = config.extra.get("reasoning_effort")
    try:
        effort = validate_effort(
            raw_effort,
            "codex",
            CODEX_NATIVE_EFFORTS | {CODEX_PERSISTENT_EFFORT},
        )
    except ValueError:
        # A bad effort must not sink the turn — drop it and keep Codex's
        # current effort rather than failing the whole dispatch.
        _logger.warning("Ignoring unsupported codex reasoning effort: %r", raw_effort)
        effort = None
    model_str = model if isinstance(model, str) and model else None
    # A model switch inherits config.toml's effort (the user's xhigh default),
    # which the switched-to model may reject (GLM has no xhigh). Guard the live
    # turn: clamp an explicit effort, and when none was requested but the model
    # caps below the codex default, send that ceiling so the turn does not 400.
    effort = effort_for_model_switch(effort, model_str)
    if effort:
        overrides["effort"] = effort
    return overrides


def _bridge_dir_from_env() -> Path:
    """
    Resolve the native Codex bridge directory from harness spawn env.

    :returns: Bridge directory path.
    :raises RuntimeError: If the env var is missing.
    """
    raw = os.environ.get(CODEX_NATIVE_BRIDGE_DIR_ENV_VAR, "").strip()
    if not raw:
        raise RuntimeError(f"{CODEX_NATIVE_BRIDGE_DIR_ENV_VAR} is required")
    return Path(raw)


def _request_session_id_from_env() -> str | None:
    """
    Resolve the Omnigent session id that requested this harness process.

    :returns: Omnigent session id, e.g. ``"conv_abc123"``, or ``None``.
    """
    raw = os.environ.get(CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR, "").strip()
    return raw or None


def _session_is_active(session_id: str, request_session_id: str | None) -> bool:
    """
    Return whether this harness may inject into the native thread.

    :param session_id: Session id from bridge state.
    :param request_session_id: Session id from harness spawn env.
    :returns: ``True`` when injection is allowed.
    """
    return request_session_id is None or request_session_id == session_id


def _latest_user_content(messages: list[Message]) -> object:
    """
    Return the latest user message content.

    :param messages: Executor message list.
    :returns: The latest user content, or ``None`` when absent.
    """
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content")
    return None


def _content_to_input_items(content: object, bridge_dir: Path) -> list[dict[str, object]]:
    """
    Normalize executor content into Codex app-server input items.

    Text becomes ``{"type": "text", "text": ...}``. Images are
    materialized to disk and referenced as
    ``{"type": "localImage", "path": ...}`` — sending the base64 data
    URI inline as text would blow past the app-server's 1 MiB input
    limit. Files inline their decoded text when they are textual;
    binary files are materialized and referenced by path in a text
    item so the model can open them with its tools. Text files also use
    that path when their combined text and the prompt exceed the input limit.

    :param content: Message content, e.g. a string or a list of content
        blocks like ``{"type": "input_text", "text": "..."}`` and
        ``{"type": "input_image", "image_url": "data:image/png;base64,..."}``.
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :returns: Codex input item dicts.
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        items: list[dict[str, object]] = []
        file_blocks: list[tuple[int, dict[str, object]]] = []
        for raw_block in content:
            block = _json_object(raw_block)
            if block is None:
                continue
            block_type = block.get("type")
            if block_type == FRAMEWORK_NOTICE_BLOCK_TYPE:
                _apply_resize_notice_to_latest_image(items, block.get("source_metadata"))
                continue
            if block_type in {"input_text", "text"}:
                text = block.get("text")
                if isinstance(text, str) and text:
                    items.append({"type": "text", "text": text})
            elif _requires_filesystem(block):
                # Delivery follows the stored filename, whichever block type the
                # client chose: a zip declared image/png still needs filesystem tools,
                # never a localImage codex would fail to open.
                items.append(
                    {
                        "type": "text",
                        "text": attachment_reference_line(block, bridge_dir),
                    }
                )
            elif block_type == "input_image":
                path = materialize_attachment(block, bridge_dir)
                if path is not None:
                    items.append({"type": "localImage", "path": str(path)})
                else:
                    items.append({"type": "text", "text": unresolved_attachment_marker(block)})
            elif block_type == "input_file":
                file_item = _file_block_to_input_item(block, bridge_dir)
                if file_item is not None:
                    file_data = block.get("file_data")
                    if isinstance(file_data, str) and file_data.startswith("data:text/"):
                        file_blocks.append((len(items), block))
                    items.append(file_item)
        if sum(len(text) for item in items if isinstance(text := item.get("text"), str)) > (
            _MAX_CODEX_TEXT_INPUT_CHARS
        ):
            for index, block in file_blocks:
                file_item = _file_block_to_input_item(block, bridge_dir, inline_text=False)
                if file_item is not None:
                    items[index] = file_item
        return items
    if content is None:
        return []
    return [{"type": "text", "text": json.dumps(content, ensure_ascii=True)}]


def _requires_filesystem(block: Mapping[str, object]) -> bool:
    """Whether *block* is a file that must be opened with filesystem tools."""
    filename = block.get("filename")
    return uses_filesystem_delivery(filename if isinstance(filename, str) else None, block)


def _apply_resize_notice_to_latest_image(
    items: list[dict[str, object]],
    source_metadata: object,
) -> None:
    """Attach resize metadata to the preceding Codex image path."""
    if items and items[-1].get("type") == "localImage":
        item = items[-1]
        path = item.get("path")
        if isinstance(path, str):
            item["path"] = str(codex_resize_metadata_path(Path(path), source_metadata))


def _file_block_to_input_item(
    block: Mapping[str, object],
    bridge_dir: Path,
    *,
    inline_text: bool = True,
) -> dict[str, object] | None:
    """
    Convert an ``input_file`` block into a Codex input item.

    The Codex app-server has no native file input item, so a textual
    file (``text/*``) is inlined as a ``text`` item. A binary file is
    materialized to disk and referenced by path in a ``text`` item so
    the model can open it with its tools. This keeps multi-megabyte
    base64 payloads out of the turn's text input.

    :param block: An ``input_file`` content block, expected to carry a
        ``file_data`` data URI, e.g.
        ``"data:text/plain;base64,aGVsbG8="``.
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :param inline_text: Whether text files fit in the turn's text budget.
    :returns: A Codex ``text`` input item; a visible could-not-load marker
        when normal delivery fails; or ``None`` for empty text or a failed
        optional spill, letting the caller retain its original inline item.
    """
    file_data = block.get("file_data")
    if inline_text and isinstance(file_data, str) and file_data.startswith("data:"):
        try:
            parsed = parse_data_uri(file_data)
            if parsed.mime_type.startswith("text/"):
                text = base64.b64decode(parsed.base64_payload).decode("utf-8", errors="replace")
                return {"type": "text", "text": text} if text else None
        except (ValueError, binascii.Error):
            _logger.warning("Failed to decode input_file data URI", exc_info=True)
    path = materialize_attachment(block, bridge_dir)
    if path is not None:
        # Marker format is load-bearing: codex echoes this text item back
        # in the mirrored user message, and title seeding strips lines
        # matching _ATTACHMENT_MARKER_RE in
        # omnigent/entities/conversation.py. Keep in sync.
        return {"type": "text", "text": f"[Attached file: {path}]"}
    if not inline_text:
        return None
    return {"type": "text", "text": unresolved_attachment_marker(block)}


def _json_object(value: object) -> dict[str, object] | None:
    """Return a string-keyed JSON object, or ``None`` for other shapes."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("dict[str, object]", value)
