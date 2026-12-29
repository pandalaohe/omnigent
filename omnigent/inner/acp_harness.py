"""``harness: acp`` wrap (the generic Agent Client Protocol harness).

Thin module exposing :func:`create_app` — the entry point the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"acp"`` (or ``"acp:<slug>"``) to this module.

Wraps an :class:`omnigent.inner.acp_executor.AcpExecutor`, which drives *any*
ACP agent command over the Agent Client Protocol — the vendor-agnostic
counterpart to the ``goose`` / ``qwen`` wraps. Which agent runs is decided by
the spawn-env the runner passes (see
:func:`omnigent.runtime.workflow._build_acp_spawn_env`), which resolves the
picked ``acp:<slug>`` to a user-configured command in the ``acp:`` config block.

Auth is each agent's own (the user logs into their agent via its own CLI);
Omnigent stores no credential. Tool approvals surface as web elicitation cards
via ``session/request_permission`` (bridges the :class:`ExecutorAdapter` installs).

Env vars read at startup:

- ``HARNESS_ACP_COMMAND`` (required): the command to launch, e.g.
  ``"gemini --experimental-acp"``. Missing → a request-time error.
- ``HARNESS_ACP_NAME``: display label for logs / elicitation cards.
- ``HARNESS_ACP_MODEL``: optional model id (only sent when the agent is
  configured to accept one in ``session/new``).
- ``HARNESS_ACP_DEFAULT_MODEL``: model restored when an override is cleared.
  Empty uses the ACP session's initial model; unset uses the launch model.
- ``HARNESS_ACP_MODEL_LIST``: comma-separated curated model ids from the agent's
  explicitly bound provider. When set, warm model switches to ids outside
  the list are withheld; unset means any model the agent accepts.
- ``HARNESS_ACP_ENV_UNSET``: comma-separated environment variable *names* to
  strip from the spawn env handed to the vendor CLI (operator-declared, e.g.
  dummy tokens for other providers that would activate the CLI's built-ins).
  Names only — unset means no scrubbing.
- ``HARNESS_ACP_SESSION_ID_MODE``: ``server`` (default) or ``client``.
- ``HARNESS_ACP_SEND_MODEL``: ``"1"`` to send the model in ``session/new``.
- ``HARNESS_ACP_OMNIGENT_MCP``: ``"0"`` to disable Omnigent's MCP relay;
  ``session/new`` still receives an empty ``mcpServers`` array.
- ``HARNESS_ACP_OS_ENV``: JSON-encoded :class:`OSEnvSpec`. When unset, falls
  back to ``caller_process`` + ``sandbox=none``.
- ``HARNESS_ACP_ENV_PASSTHROUGH``: comma-separated environment variable *names*
  the agent may read at spawn (the spawn env is otherwise deny-by-default, so an
  agent authenticating from a variable needs it named here). Names only — each
  value is read from this process's own environment.
- ``HARNESS_ACP_PROMPT_TIMEOUT_S``: optional idle (time-without-progress) deadline in
  seconds for a prompt turn (default unset / wait indefinitely); when set, must be
  positive and finite or the child aborts. The shared harness watchdogs also apply
  only when explicitly configured for ACP.
- ``HARNESS_ACP_INIT_TIMEOUT_S``: positive finite seconds for handshake/session setup
  (default 180), forwarded from the agent's ``init_timeout_s`` configuration.
- ``HARNESS_ACP_PERMISSION_MODE``: Omnigent permission stance, ``auto`` (default) or
  ``bypassPermissions`` — the latter skips the approval card for a tool call no
  policy had an opinion on, so a headless agent runs without parking on prompts.
- ``HARNESS_ACP_INJECT_SYSTEM_PROMPT``: ``"0"`` to skip folding the Omnigent system
  prompt into the first ACP turn. Recommended for Pi-fork agents (e.g. ``omp``) that
  fully own their own system prompt — prepending Omnigent's text can cause the agent's
  internal Claude model to emit XML tool-call fragments when no MCP relay is backing the
  described tools (see ``omnigent_mcp``). Defaults to ``"1"`` (inject).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator
from typing import Any, TypedDict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from omnigent.acp_cli_harnesses import is_antigravity_acp_command
from omnigent.cli_invocation import cli_invocation
from omnigent.inner import _proc
from omnigent.inner.acp_executor import (
    AcpAgentConfig,
    AcpExecutor,
    AcpLiveModelRejected,
    AcpLiveSettingsRejected,
)
from omnigent.inner.acp_extension import NO_ACP_EXTENSION, AcpExtension
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import Executor
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.onboarding.acp_auth import (
    DEFAULT_ACP_INIT_TIMEOUT_S,
    AcpAgentEntry,
    classify_permission_options,
    parse_init_timeout_s,
    parse_permission_concepts,
)
from omnigent.process_logging import process_log_dir
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_logger = logging.getLogger(__name__)

_ENV_COMMAND = "HARNESS_ACP_COMMAND"
_ENV_NAME = "HARNESS_ACP_NAME"
_ENV_MODEL = "HARNESS_ACP_MODEL"
_ENV_DEFAULT_MODEL = "HARNESS_ACP_DEFAULT_MODEL"
_ENV_MODEL_LIST = "HARNESS_ACP_MODEL_LIST"
_ENV_ENV_UNSET = "HARNESS_ACP_ENV_UNSET"
_ENV_SESSION_ID_MODE = "HARNESS_ACP_SESSION_ID_MODE"
_ENV_SEND_MODEL = "HARNESS_ACP_SEND_MODEL"
_ENV_OMNIGENT_MCP = "HARNESS_ACP_OMNIGENT_MCP"
_ENV_INJECT_SYSTEM_PROMPT = "HARNESS_ACP_INJECT_SYSTEM_PROMPT"
_ENV_CWD = "HARNESS_ACP_CWD"
_ENV_OS_ENV = "HARNESS_ACP_OS_ENV"
_ENV_ENV_PASSTHROUGH = "HARNESS_ACP_ENV_PASSTHROUGH"
_ENV_PERMISSION_MODE = "HARNESS_ACP_PERMISSION_MODE"
_DEFAULT_PERMISSION_MODE = "auto"


class AcpProbeResult(TypedDict):
    models: list[dict[str, Any]]
    permission_options: list[dict[str, str]]
    error: str | None


class _CatalogProbeExecutor(AcpExecutor):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stderr_tail = bytearray()

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while chunk := await self._proc.stderr.read(65536):
            self.stderr_tail.extend(chunk)
            del self.stderr_tail[:-65536]

    async def _read_stdout_unobserved(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                identifier = message.get("id")
                if not isinstance(identifier, int | str):
                    continue
                if "method" in message:
                    await self._send(
                        {
                            "jsonrpc": "2.0",
                            "id": identifier,
                            "error": {
                                "code": -32601,
                                "message": "Model probes do not execute agent requests",
                            },
                        }
                    )
                else:
                    future = (
                        self._pending.pop(identifier, None)
                        if isinstance(identifier, int)
                        else None
                    )
                    if future is not None and not future.done():
                        future.set_result(message)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(EOFError("ACP model probe stopped"))
            self._pending.clear()


async def _read_agy_cli_models(executor: AcpExecutor) -> list[dict[str, object]]:
    from omnigent.harnesses.antigravity_native.main import list_agy_model_options

    try:
        return await asyncio.to_thread(
            list_agy_model_options,
            executable=executor._argv[0],
            env=executor._build_spawn_env(),
            deny_exact=executor._config.env_unset,
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return []


def _catalog_probe_config(entry: AcpAgentEntry) -> AcpAgentConfig:
    return AcpAgentConfig(
        command=entry.command,
        name="model probe",
        env_passthrough=entry.env_passthrough,
        env_unset=_csv_names("OMNIGENT_ACP_ENV_UNSET"),
        omnigent_mcp=False,
    )


async def probe_agy_startup_models(entry: AcpAgentEntry) -> list[dict[str, object]]:
    """Read the CLI's launch choices without opening an ACP session."""
    if not is_antigravity_acp_command(entry.command):
        return []
    with tempfile.TemporaryDirectory(prefix="model-probe-") as cwd:
        executor = AcpExecutor(config=_catalog_probe_config(entry), cwd=cwd)
        try:
            return await _read_agy_cli_models(executor)
        finally:
            executor._cleanup_agy_runtime_temp_dir()


def _resolve_probe_timeout_s(entry: AcpAgentEntry, timeout_s: float | None) -> float:
    """Resolve the model-probe budget, keeping un-overridden defaults inside 60 s."""
    if timeout_s is not None:
        return parse_init_timeout_s(timeout_s)
    return parse_init_timeout_s(
        max(60.0, entry.init_timeout_s) if entry.has_custom_init_timeout else 60.0
    )


async def probe_acp_model_options(
    entry: AcpAgentEntry, *, timeout_s: float | None = None
) -> AcpProbeResult:
    """Ask only initialize/session-new in a disposable cwd, then stop the process."""
    models: list[dict[str, Any]] = []
    permissions: list[dict[str, str]] = []
    executor: _CatalogProbeExecutor | None = None
    stage = "startup"
    started = time.monotonic()
    timed_out_at: float | None = None
    cleanup_budget = 0.0
    effective_timeout_s = 60.0
    try:
        effective_timeout_s = _resolve_probe_timeout_s(entry, timeout_s)
        # The default leaves 55s active: 32.3s observed plus 22.7s margin, and 5s cleanup.
        cleanup_budget = min(5.0, effective_timeout_s / 5)
        with tempfile.TemporaryDirectory(prefix="model-probe-") as cwd:
            executor = _CatalogProbeExecutor(config=_catalog_probe_config(entry), cwd=cwd)
            try:
                async with asyncio.timeout(effective_timeout_s - cleanup_budget):
                    await executor._start_process()
                    if executor._proc is not None:
                        _proc.remember_process_group(executor._proc)
                    stage = "initialize"
                    initialized = await executor._rpc(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientCapabilities": {
                                "fs": {"readTextFile": False, "writeTextFile": False},
                                "terminal": False,
                            },
                        },
                    )
                    if "error" in initialized:
                        raise RuntimeError("initialize refused")
                    params: dict[str, Any] = {"cwd": cwd, "mcpServers": []}
                    if entry.session_id_mode == "client":
                        params["sessionId"] = "model-probe"
                    if entry.send_model and entry.model:
                        params["model"] = entry.model
                    stage = "session/new"
                    response = await executor._rpc("session/new", params)
                    if "error" in response:
                        raise RuntimeError("session/new refused or authentication required")
                    result = response.get("result") or {}
                    legacy = result.get("models") or {}
                    current = legacy.get("currentModelId")
                    models = [
                        {
                            "id": item["modelId"],
                            "displayName": item.get("name", item["modelId"]),
                            "isActive": item["modelId"] == current,
                            "modelSwitch": True,
                        }
                        for item in legacy.get("availableModels", [])
                        if isinstance(item, dict) and isinstance(item.get("modelId"), str)
                    ]
                    for option in result.get("configOptions") or []:
                        if not isinstance(option, dict):
                            continue
                        choices = AcpExecutor._select_choices(option.get("options"))
                        if option.get("category", option.get("id")) == "model":
                            models = [
                                {
                                    "id": choice["value"],
                                    "displayName": choice.get("name", choice["value"]),
                                    "isActive": choice["value"] == option.get("currentValue"),
                                    "modelSwitch": True,
                                }
                                for choice in choices
                            ]
                        if option.get("category", option.get("id")) == "mode":
                            permissions = [
                                {
                                    "value": choice["value"],
                                    "label": str(choice.get("name") or choice["value"]),
                                    **(
                                        {"description": choice["description"]}
                                        if isinstance(choice.get("description"), str)
                                        else {}
                                    ),
                                }
                                for choice in choices
                            ]
                    effort_option = next(
                        (
                            option
                            for option in result.get("configOptions") or []
                            if isinstance(option, dict)
                            and option.get("category") == "thought_level"
                        ),
                        {},
                    )
                    for row in models:
                        row["isDefault"] = row.get("isActive", False)
                        if row.get("isActive") and effort_option:
                            row["efforts"] = [
                                choice["value"]
                                for choice in AcpExecutor._select_choices(
                                    effort_option.get("options")
                                )
                            ]
                    if not permissions:
                        modes = result.get("modes") or {}
                        permissions = [
                            {
                                "value": item["id"],
                                "label": item.get("name", item["id"]),
                                **(
                                    {"description": item["description"]}
                                    if isinstance(item.get("description"), str)
                                    else {}
                                ),
                            }
                            for item in modes.get("availableModes", [])
                            if isinstance(item, dict) and isinstance(item.get("id"), str)
                        ]
                    start = (
                        initialized.get("result", {})
                        .get("_meta", {})
                        .get("omnigent", {})
                        .get("start_efforts")
                    )
                    if isinstance(start, list):
                        if not models:
                            models = [
                                {
                                    "id": "__default__",
                                    "displayName": "Agent's default",
                                    "isDefault": True,
                                }
                            ]
                        for row in models:
                            row["start_efforts"] = [
                                value for value in start if isinstance(value, str)
                            ]
                    caps = (
                        initialized.get("result", {})
                        .get("agentCapabilities", {})
                        .get("sessionCapabilities", {})
                    )
                    # Capture helpers before session/close can make their parent exit.
                    _proc.refresh_process_tree(executor._proc)
                    if (
                        caps.get("close") is not None
                        and caps.get("close") is not False
                        and result.get("sessionId")
                    ):
                        stage = "session/close"
                        await executor._rpc("session/close", {"sessionId": result["sessionId"]})
            except TimeoutError:
                timed_out_at = time.monotonic()
                raise
            else:
                if models and is_antigravity_acp_command(entry.command):
                    vendor = await _read_agy_cli_models(executor)
                    vendor_efforts = {item["id"]: item.get("efforts") for item in vendor}
                    for row in models:
                        levels = vendor_efforts.get(row["id"])
                        if levels and not row.get("efforts"):
                            row.setdefault("start_efforts", levels)
            finally:
                process = executor._proc
                _proc.refresh_process_tree(process)
                try:
                    try:
                        await asyncio.wait_for(executor.close(), timeout=cleanup_budget * 0.8)
                    finally:
                        if process is not None:
                            _proc.kill_tree(process)
                            await asyncio.wait_for(process.wait(), timeout=cleanup_budget * 0.2)
                except TimeoutError:
                    if timed_out_at is None:
                        stage = "cleanup"
                        timed_out_at = time.monotonic()
                    raise
    except Exception:  # noqa: BLE001 — never expose agent output in a catalog error
        diagnostic = None
        if executor is not None:
            try:
                directory = process_log_dir("acp-probe")
                directory.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".stderr-", dir=directory)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(executor.stderr_tail)
                    path = directory / "latest-stderr.log"
                    os.replace(temporary, path)
                    diagnostic = str(path.absolute())
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            except OSError:
                pass
        error = "ACP probe failed"
        if timed_out_at is not None:
            budget = cleanup_budget if stage == "cleanup" else effective_timeout_s - cleanup_budget
            error = (
                f"ACP probe timed out during {stage}: elapsed {timed_out_at - started:.2f}s, "
                f"budget {budget:.2f}s {'cleanup' if stage == 'cleanup' else 'active'} "
                f"/ {effective_timeout_s:.2f}s total"
            )
        if diagnostic is not None:
            error += f"; diagnostic: {diagnostic}"
        return {
            "models": [],
            "permission_options": [],
            "error": error,
        }
    return {
        "models": models,
        "permission_options": classify_permission_options(permissions, entry.permission_concepts),
        "error": None,
    }


def _env_enabled(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_passthrough_names() -> tuple[str, ...]:
    """Variable names the configured agent may read, from the spawn env.

    Comma-separated names (never values — the parent forwards only names, and
    the value is read from this process's own environment at spawn).
    """
    raw = os.environ.get(_ENV_ENV_PASSTHROUGH, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _csv_names(env_name: str) -> tuple[str, ...]:
    """Parse a comma-separated, deduplicated name list from the env."""
    raw = os.environ.get(env_name, "")
    names: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _resolve_os_env() -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV)


def _build_acp_executor(extension: AcpExtension = NO_ACP_EXTENSION) -> AcpExecutor:
    """Construct an :class:`AcpExecutor` from env-var config (lazily, on first turn).

    :param extension: Vendor behavior to inject, from the calling wrap. Defaults
        to protocol-only for the generic ``acp`` harness.
    """
    command = os.environ.get(_ENV_COMMAND, "").strip()
    if not command:
        raise RuntimeError(
            f"{_ENV_COMMAND} is not set — no ACP agent command configured. "
            f"Add one via `{cli_invocation()} setup` → configure harnesses → Custom ACP agent."
        )
    name = os.environ.get(_ENV_NAME, "").strip() or "ACP agent"
    model = os.environ.get(_ENV_MODEL, "").strip() or None
    session_id_mode = os.environ.get(_ENV_SESSION_ID_MODE, "").strip() or "server"
    send_model = _env_enabled(_ENV_SEND_MODEL, default=False)
    omnigent_mcp = _env_enabled(_ENV_OMNIGENT_MCP, default=True)
    inject_system_prompt = _env_enabled(_ENV_INJECT_SYSTEM_PROMPT, default=True)
    cwd = os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE") or None
    permission_mode = os.environ.get(_ENV_PERMISSION_MODE, "").strip() or _DEFAULT_PERMISSION_MODE

    config = AcpAgentConfig(
        command=command,
        name=name,
        model=model,
        default_model=os.environ.get(_ENV_DEFAULT_MODEL),
        session_id_mode=session_id_mode,
        send_model_in_session_new=send_model,
        omnigent_mcp=omnigent_mcp,
        env_passthrough=_env_passthrough_names(),
        available_models=_csv_names(_ENV_MODEL_LIST),
        env_unset=_csv_names(_ENV_ENV_UNSET),
        permission_mode=permission_mode,
        host_permission_tier=False,
        inject_system_prompt=inject_system_prompt,
        init_timeout_s=parse_init_timeout_s(
            float(os.environ.get("HARNESS_ACP_INIT_TIMEOUT_S", str(DEFAULT_ACP_INIT_TIMEOUT_S)))
        ),
        permission_concepts=parse_permission_concepts(
            json.loads(os.environ.get("HARNESS_ACP_PERMISSION_CONCEPTS", "{}"))
        ),
    )
    return AcpExecutor(config=config, cwd=cwd, os_env=_resolve_os_env(), extension=extension)


def create_app(extension: AcpExtension = NO_ACP_EXTENSION) -> FastAPI:
    """Build the generic ACP harness's FastAPI app (required entry point).

    The wrapped :class:`AcpExecutor` is constructed lazily on the first turn, so
    a missing command / absent agent binary surfaces as a request-time error
    rather than an app-boot crash.

    :param extension: Vendor behavior for the agent this process drives. A
        vendor's own wrap calls this with its extension (see
        a vendor wrap); the runner calls it with no
        argument for ``harness: acp`` and for a builtin ACP CLI row that declares
        no vendor behavior.
    :returns: The app the runner serves.
    """
    label = os.environ.get(_ENV_NAME, "").strip() or "ACP agent"
    executor: AcpExecutor | None = None

    from omnigent.usage.ag_receipts import Launch
    from omnigent.usage.ag_router import BINDING_ENV

    current: Launch | None = None
    changed = asyncio.Event()

    def observe(owner: AcpExecutor, attempt: Launch | None) -> None:
        nonlocal current, changed
        if owner is executor:
            current = attempt
            changed.set()
            changed = asyncio.Event()

    def factory() -> Executor:
        nonlocal executor
        executor = _build_acp_executor(extension)
        if os.environ.get(BINDING_ENV):
            owner = executor
            owner.ag_changed = lambda attempt: observe(owner, attempt)
            observe(owner, None)
        return executor

    adapter = ExecutorAdapter(
        executor_factory=factory,
        harness_label=label,
        startup_source="acp",
        use_default_turn_watchdogs=False,
    )
    app = adapter.build()

    # The ACP child can restart or exit while there is no turn stream.
    async def leases() -> AsyncIterator[bytes]:
        while True:
            generation, attempt = changed, current
            lease = await asyncio.to_thread(attempt.ready) if attempt else None
            if generation is changed:
                yield (json.dumps(lease) + "\n").encode()
                await generation.wait()

    if os.environ.get(BINDING_ENV):

        @app.get("/v1/sessions/{conversation_id}/ag-lease")
        async def ag_lease(conversation_id: str, request: Request) -> Response:
            if (denied := adapter._check_auth(request)) is not None:
                return denied
            adapter._check_conversation_id(request, conversation_id)
            return StreamingResponse(leases(), media_type="application/x-ndjson")

    @app.get("/v1/model-options")
    async def model_options(request: Request) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        async with adapter._lock:
            if executor is None or not executor.model_options_ready:
                return JSONResponse({"models": [], "ready": False})
            return JSONResponse({"models": executor.model_options(include_observation=True)})

    @app.post("/v1/sessions/{conversation_id}/clear")
    async def clear_session_route(conversation_id: str, request: Request) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        adapter._check_conversation_id(request, conversation_id)
        async with adapter._lock:
            if (
                adapter._active_turn_ctx is not None
                or adapter._in_flight
                or adapter._keep_warm_active
            ):
                return JSONResponse({"detail": "ACP session is running a turn."}, status_code=409)
            if executor is None:
                return JSONResponse({"cleared": True})
            try:
                cleared = await executor.clear_session(adapter._session_key)
            except RuntimeError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=409)
            if not cleared:
                return JSONResponse(
                    {"detail": "ACP session reset could not be confirmed."}, status_code=503
                )
            return JSONResponse({"cleared": True})

    @app.get("/v1/available-commands")
    async def available_commands(request: Request) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        if executor is None:
            return JSONResponse({"commands": [], "known": False, "ready": False})
        return JSONResponse(
            {
                "commands": executor.available_commands(),
                "known": executor.available_commands_known(),
                "ready": executor.has_live_session(),
            }
        )

    @app.post("/v1/sessions/{conversation_id}/acp-settings")
    async def apply_settings(conversation_id: str, request: Request) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        adapter._check_conversation_id(request, conversation_id)
        try:
            changes = await request.json()
        except ValueError:
            changes = None
        if (
            not isinstance(changes, dict)
            or not changes
            or any(
                key not in {"model", "effort", "permission_mode"}
                or (value is not None and (not isinstance(value, str) or not value.strip()))
                or (key == "permission_mode" and value is None)
                for key, value in changes.items()
            )
        ):
            return JSONResponse({"detail": "Invalid ACP settings."}, status_code=400)
        async with adapter._lock:
            if adapter._active_turn_ctx is not None:
                return JSONResponse(
                    {"error": "session_busy", "detail": "ACP session is running a turn."},
                    status_code=409,
                )
            if executor is None:
                return JSONResponse({"state": "deferred"}, status_code=202)
            try:
                applied = await executor.apply_live_settings(changes)
            except AcpLiveModelRejected as exc:
                return JSONResponse(
                    {"error": "model_rejected", "detail": str(exc)}, status_code=400
                )
            except AcpLiveSettingsRejected as exc:
                return JSONResponse({"detail": str(exc)}, status_code=400)
            except TimeoutError:
                return JSONResponse(
                    {"detail": "ACP settings readback timed out."}, status_code=504
                )
            except Exception:
                _logger.exception("Applying live ACP settings failed")
                return JSONResponse(
                    {"detail": "ACP settings could not be confirmed."}, status_code=502
                )
            if applied is None:
                return JSONResponse({"state": "deferred"}, status_code=202)
            return JSONResponse(
                {**applied, "models": executor.model_options(include_observation=True)}
            )

    return app
