"""
``harness: pi`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the
shared :mod:`omnigent.runtime.harnesses._runner` invokes after
the parent process resolves ``"pi"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Internally, instantiates :class:`omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter`
around a :class:`omnigent.inner.pi_executor.PiExecutor`
configured from env vars the parent process sets before spawning.
Mirrors the claude-sdk wrap (``claude_sdk_harness.py``) and codex
wrap (``codex_harness.py``); see the claude-sdk module's docstring
for the v1 config-flow rationale (env vars vs per-request).

Env vars read at startup:

- ``HARNESS_PI_MODEL``: model identifier, e.g.
  ``"databricks-claude-sonnet-4-6"``. ``None`` falls back to the
  Databricks default model on the profile-derived gateway path,
  else to Pi's own default.
- ``HARNESS_PI_GATEWAY``: ``"1"`` / ``"true"`` to write a
  ``models.json`` pointing Pi at a vendor-neutral gateway (base
  URLs + bearer-token command + model). The Databricks Unity Gateway
  is one producer of this transport; generic ``key`` / ``gateway``
  providers are another. Otherwise the executor uses Pi's built-in
  API path.
- ``HARNESS_PI_DATABRICKS_PROFILE``: Databricks-specific
  ``~/.databrickscfg`` profile name, used by the executor for
  Databricks credential resolution / token refresh when the
  gateway transport was fed from a Databricks profile, e.g.
  ``"<your-profile>"``.
- ``HARNESS_PI_GATEWAY_BASE_URLS``: JSON object of gateway base
  URLs keyed by model family, e.g.
  ``{"claude": "https://example.databricks.com/ai-gateway/anthropic"}``.
- ``HARNESS_PI_GATEWAY_OPENAI_WIRE_API``: ``"responses"`` or ``"chat"``
  for a configured generic OpenAI-compatible provider.
- ``HARNESS_PI_CWD``: working directory the executor launches
  the Pi CLI in. ``None`` falls back to ``OMNIGENT_RUNNER_WORKSPACE`` if set,
  then to the subprocess's inherited cwd.
- ``OMNIGENT_PI_PATH``: absolute path to a ``pi`` CLI binary.
  ``None`` searches ``PATH``. (Legacy ``HARNESS_PI_PATH`` still honored,
  deprecated.)
- ``HARNESS_PI_OS_ENV``: JSON-encoded :class:`OSEnvSpec`
  (from :func:`dataclasses.asdict`). When unset, the wrap
  falls back to a default
  ``OSEnvSpec(type="caller_process", sandbox=type="none")`` so
  Omnigent mode parity with the legacy non-AP path holds for
  specs that don't declare an ``os_env:`` block.
- ``HARNESS_PI_SKILLS_FILTER``: JSON-encoded
  ``str | list[str]`` carrying ``spec.skills_filter``. When
  unset, falls back to ``"all"``. The Pi executor translates
  the filter into Pi CLI args at construction time:
  ``"all"`` adds ``--skill <path>`` for every bundled skill
  while leaving auto-discovery on, ``"none"`` adds
  ``--no-skills`` to suppress everything, and a list adds
  ``--no-skills`` plus ``--skill <path>`` for each named
  bundle skill.
- ``HARNESS_PI_BUNDLE_DIR``: Absolute path to the agent
  bundle's extracted root. When set, the executor sources
  bundled skills from ``<bundle>/skills/<dir>/`` and
  ``<bundle>/.pi/skills/<dir>/`` for the ``"all"`` and named-list
  cases, loads ``<bundle>/.pi/extensions`` via ``--extension``, and
  appends a bundle-root context file (``AGENTS.md`` et al.) to the
  system prompt. Unset for agents without a bundle directory.
- ``HARNESS_PI_CONTEXT_FILES``: Whether Pi automatically loads context files
  such as ``AGENTS.md`` and ``CLAUDE.md``, including the bundle-root one.
  Defaults to true.
- ``HARNESS_PI_SYSTEM_PROMPT_MODE``: ``append`` (default) or ``replace`` Pi's
  base prompt with Omnigent's composed instructions.
- ``HARNESS_PI_AGENT_NAME``: Agent display name. Reserved for
  future use; currently unused by Pi.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from omnigent.harness_startup_config import resolve_harness_path
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import Executor, ExecutorConfig
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.inner.pi_executor import (
    PiExecutor,
    PiLiveModelRejected,
    PiPermissionBootstrapError,
    _pi_thinking_from_config,
    _PiScopedLauncher,
)
from omnigent.inner.pi_settings import PiSdkLoaderUnavailableError
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.util.json_types import JsonValue
from omnigent.util.reasoning_effort import PI_EFFORTS

_logger = logging.getLogger(__name__)

# Env-var keys the wrap reads at executor construction time. See
# the module docstring for semantics. Centralizing as constants
# so misconfigurations surface as a single grep target.
_ENV_MODEL = "HARNESS_PI_MODEL"
_ENV_PRESERVE_MODEL_IDS = "HARNESS_PI_PRESERVE_MODEL_IDS"
_ENV_GATEWAY = "HARNESS_PI_GATEWAY"
_ENV_DATABRICKS_PROFILE = "HARNESS_PI_DATABRICKS_PROFILE"
_ENV_GATEWAY_HOST = "HARNESS_PI_GATEWAY_HOST"
_ENV_CWD = "HARNESS_PI_CWD"
_ENV_PI_PATH = "OMNIGENT_PI_PATH"
# Deprecated alias — read via resolve_harness_path() which warns on use.
# Remove this constant and the HARNESS_PI_PATH read in v0.8.0.
_LEGACY_ENV_PI_PATH = "HARNESS_PI_PATH"
_ENV_OS_ENV = "HARNESS_PI_OS_ENV"
_ENV_SKILLS_FILTER = "HARNESS_PI_SKILLS_FILTER"
_ENV_CONTEXT_FILES = "HARNESS_PI_CONTEXT_FILES"
_ENV_SYSTEM_PROMPT_MODE = "HARNESS_PI_SYSTEM_PROMPT_MODE"
_ENV_BUNDLE_DIR = "HARNESS_PI_BUNDLE_DIR"
_ENV_AGENT_NAME = "HARNESS_PI_AGENT_NAME"
_ENV_GATEWAY_BASE_URL = "HARNESS_PI_GATEWAY_BASE_URL"
_ENV_GATEWAY_BASE_URLS = "HARNESS_PI_GATEWAY_BASE_URLS"
_ENV_GATEWAY_OPENAI_WIRE_API = "HARNESS_PI_GATEWAY_OPENAI_WIRE_API"
_ENV_GATEWAY_AUTH_COMMAND = "HARNESS_PI_GATEWAY_AUTH_COMMAND"
_ENV_GATEWAY_AUTH_REFRESH_INTERVAL_MS = "HARNESS_PI_GATEWAY_AUTH_REFRESH_INTERVAL_MS"

# Truthy strings the wrap accepts for boolean env vars. Must
# match the claude-sdk and codex wraps' parsers for consistency
# — operators learn one set of conventions, not five.
_TRUTHY_STRINGS = ("1", "true", "yes")


def _parse_truthy(env_var: str, default: bool) -> bool:
    """
    Parse a boolean-style env var the same way the claude-sdk
    and codex wraps do.

    :param env_var: The env-var name (e.g. ``HARNESS_PI_GATEWAY``).
    :param default: The fallback when the env var is unset or
        empty.
    :returns: ``True`` if the value is in :data:`_TRUTHY_STRINGS`
        (case-insensitive); ``False`` for any other non-empty
        value; *default* when unset or empty.
    """
    raw = os.environ.get(env_var, "").strip().lower()
    if not raw:
        return default
    return raw in _TRUTHY_STRINGS


def _resolve_gateway_base_urls() -> dict[str, str] | None:
    """
    Decode Pi gateway base URLs from the gateway transport env var.

    :returns: Mapping of Pi provider family to base URL, or ``None`` when
        unset or invalid.
    """
    raw = os.environ.get(_ENV_GATEWAY_BASE_URLS, "").strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("Ignoring invalid %s JSON", _ENV_GATEWAY_BASE_URLS)
        return None
    if not isinstance(value, dict):
        _logger.warning("Ignoring non-object %s value", _ENV_GATEWAY_BASE_URLS)
        return None
    return {str(key): str(item) for key, item in value.items() if isinstance(item, str)}


def _resolve_os_env() -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV)


def _build_pi_executor() -> Executor:
    """
    Construct a :class:`PiExecutor` from env-var config.

    Called lazily by the :class:`ExecutorAdapter` on the first
    turn. CLI discovery happens at this point; credentials resolve
    asynchronously before the first request. Operators
    see the failure surface as a startup error on the first
    request, not at FastAPI app boot.

    :returns: A configured :class:`PiExecutor` instance.
    :raises ImportError: If the ``pi`` CLI isn't on PATH and
        ``OMNIGENT_PI_PATH`` (legacy ``HARNESS_PI_PATH``) isn't set — the inner executor's
        constructor surfaces this as a clear ImportError.
    :raises OSError: If a gateway host is configured without an auth command.
    """
    bundle_dir_raw = os.environ.get(_ENV_BUNDLE_DIR, "").strip()
    bundle_dir = Path(bundle_dir_raw) if bundle_dir_raw else None
    agent_name_raw = os.environ.get(_ENV_AGENT_NAME, "").strip()
    agent_name = agent_name_raw or None
    return PiExecutor(
        preserve_model_ids=os.environ.get(_ENV_PRESERVE_MODEL_IDS) == "true",
        cwd=os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE"),
        os_env=_resolve_os_env(),
        model=os.environ.get(_ENV_MODEL),
        default_model=os.environ.get("HARNESS_PI_DEFAULT_MODEL"),
        model_allowlist=json.loads(os.environ.get("HARNESS_PI_MODEL_ALLOWLIST", "null")),
        model_metadata=json.loads(os.environ.get("HARNESS_PI_MODEL_METADATA", "{}")),
        pi_path=resolve_harness_path("pi"),
        gateway=_parse_truthy(_ENV_GATEWAY, default=False),
        databricks_profile=os.environ.get(_ENV_DATABRICKS_PROFILE),
        gateway_host=os.environ.get(_ENV_GATEWAY_HOST) or None,
        base_url_override=os.environ.get(_ENV_GATEWAY_BASE_URL) or None,
        base_urls_override=_resolve_gateway_base_urls(),
        openai_wire_api=os.environ.get(_ENV_GATEWAY_OPENAI_WIRE_API) or None,
        gateway_auth_command=os.environ.get(_ENV_GATEWAY_AUTH_COMMAND) or None,
        gateway_auth_refresh_interval_ms=os.environ.get(_ENV_GATEWAY_AUTH_REFRESH_INTERVAL_MS)
        or None,
        bundle_dir=bundle_dir,
        agent_name=agent_name,
        skills_filter=_resolve_skills_filter(),
        context_files=_parse_truthy(_ENV_CONTEXT_FILES, default=True),
        system_prompt_mode=os.environ.get(_ENV_SYSTEM_PROMPT_MODE, "append"),
        permission_controlled=True,
    )


async def _post_pi_session_usage(
    session_id: str, data: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """Use only this session's owner-only loopback relay for Pi usage."""
    from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id
    from omnigent.native.native_policy_hook import read_relay_policy_config

    relay = read_relay_policy_config(bridge_dir_for_session_id(session_id))
    if relay is None:
        raise RuntimeError("Pi session usage relay unavailable")
    relay_url, token, bound_session_id = relay
    try:
        parsed = urlsplit(relay_url)
        valid_url = (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "::1"}
            and parsed.port is not None
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/"}
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid_url = False
    if not valid_url or not token or bound_session_id != session_id:
        raise RuntimeError("Pi session usage relay binding invalid")
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        response = await client.post(
            f"{relay_url.rstrip('/')}/pi/session-usage",
            json=data,
            headers={"Authorization": f"Bearer {token}"},
        )
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise RuntimeError("Pi session usage relay response invalid")
    if (
        data == {"pi_cache_warming_probe": True}
        and type(result.get("pi_cache_warming_allowed")) is not bool
    ):
        raise RuntimeError("Pi session usage relay decision unavailable")
    return result


def _resolve_skills_filter() -> str | list[str]:
    """
    Resolve the inner-executor ``skills_filter`` from env config.

    Reads :data:`_ENV_SKILLS_FILTER` and decodes the JSON-encoded
    ``str | list[str]`` (``"all"``, ``"none"``, or a list of skill
    names). Falls back to ``"all"`` on missing or malformed input
    — matches the SDK default behavior.

    :returns: ``"all"``, ``"none"``, or a list of skill names.
    """
    raw = os.environ.get(_ENV_SKILLS_FILTER, "").strip()
    if not raw:
        return "all"
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        _logger.warning(
            "%s is not valid JSON (%s); falling back to 'all'",
            _ENV_SKILLS_FILTER,
            exc,
        )
        return "all"
    if isinstance(decoded, str) and decoded in ("all", "none"):
        return decoded
    if isinstance(decoded, list) and all(isinstance(s, str) for s in decoded):
        return decoded
    _logger.warning(
        "%s decoded to unsupported shape %r; falling back to 'all'",
        _ENV_SKILLS_FILTER,
        decoded,
    )
    return "all"


def create_app() -> FastAPI:
    """
    Build the pi harness's FastAPI app.

    Required entry point per the harness contract — the runner
    imports this module (resolved from
    :data:`omnigent.runtime.harnesses._HARNESS_MODULES`) and
    invokes ``create_app()`` to get the app it serves.

    :returns: The FastAPI app from :class:`ExecutorAdapter`'s
        :meth:`build` method, with all routes from the harness
        API subset wired up. The wrapped :class:`PiExecutor`
        is constructed lazily on the first turn (so an absent
        ``pi`` CLI surfaces as a request-time error, not a
        FastAPI app-boot crash).
    """

    scoped_launcher: _PiScopedLauncher | None = None

    def build_executor() -> Executor:
        # A restarted harness has not seen bootstrap; its runner binding is stable.
        session_id = getattr(app.state, "conversation_id", None)
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Pi requires a trusted conversation binding")
        adapter._session_key = session_id
        executor = _build_pi_executor()
        bound_session_id = session_id

        async def report_pi_session_event(
            session_id: str, data: dict[str, JsonValue]
        ) -> dict[str, JsonValue]:
            if session_id != bound_session_id:
                raise RuntimeError("Pi session usage belongs to another session")
            return await _post_pi_session_usage(bound_session_id, data)

        if isinstance(executor, PiExecutor):
            executor._pi_session_event = report_pi_session_event
            if scoped_launcher is not None:
                executor._scoped_launchers[session_id] = scoped_launcher
        return executor

    adapter = ExecutorAdapter(executor_factory=build_executor)
    app = adapter.build()

    @app.get("/v1/model-options")
    async def live_model_options(request: Request) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        async with adapter._lock:
            executor = adapter._executor
            if adapter._in_flight:
                return JSONResponse({"models": []}, status_code=503)
            if not isinstance(executor, PiExecutor):
                return JSONResponse({"models": []})
            try:
                rows = await executor.live_pi_model_options(adapter._session_key)
            except (ValueError, RuntimeError, OSError):
                return JSONResponse({"models": []}, status_code=503)
            return JSONResponse({"models": rows or []})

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
                return JSONResponse(
                    {"error": "session_busy", "detail": "Pi is running a turn."},
                    status_code=409,
                )
            executor = adapter._executor
            if executor is None:
                return JSONResponse({"cleared": True})
            await executor.close_session(adapter._session_key)
            return JSONResponse({"cleared": True})

    @app.post("/v1/sessions/{conversation_id}/pi-settings")
    async def apply_live_settings(
        conversation_id: str, body: PiLiveSettingsRequest, request: Request
    ) -> Response:
        if (denied := adapter._check_auth(request)) is not None:
            return denied
        adapter._check_conversation_id(request, conversation_id)
        changes = body.model_dump(exclude_unset=True)
        if (
            not changes
            or (body.model is not None and not body.model.strip())
            or (body.effort is not None and body.effort not in PI_EFFORTS)
            or (body.preserve_effort is not None and body.preserve_effort not in PI_EFFORTS)
        ):
            return JSONResponse({"detail": "Invalid Pi model or effort."}, status_code=400)
        async with adapter._lock:
            if (
                adapter._active_turn_ctx is not None
                or adapter._in_flight
                or adapter._keep_warm_active
            ):
                return JSONResponse({"detail": "Pi is running a turn."}, status_code=409)
            executor = adapter._executor
            if not isinstance(executor, PiExecutor):
                return JSONResponse({"state": "deferred"}, status_code=202)
            try:
                result = await executor.apply_live_pi_settings(adapter._session_key, changes)
            except PiLiveModelRejected as exc:
                return JSONResponse(
                    {"error": "model_rejected", "detail": str(exc)}, status_code=400
                )
            except ValueError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=400)
            except TimeoutError:
                return JSONResponse({"detail": "Pi settings readback timed out."}, status_code=504)
            except (RuntimeError, OSError):
                return JSONResponse(
                    {"detail": "Pi settings could not be confirmed."}, status_code=503
                )
            if result is None:
                return JSONResponse({"state": "deferred"}, status_code=202)
            return JSONResponse(result)

    @app.post("/v1/sessions/{conversation_id}/settings")
    async def update_settings(
        conversation_id: str, body: PiSettingsRequest, request: Request
    ) -> Response:
        denied = adapter._check_auth(request)
        if denied is not None:
            return denied
        adapter._check_conversation_id(request, conversation_id)
        try:
            thinking = _pi_thinking_from_config(
                ExecutorConfig(extra={"reasoning_effort": body.effort})
            )
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        # The scaffold uses this lock when registering turns. Holding it while
        # idle keeps a new turn from consuming this settings request's response.
        async with adapter._lock:
            if adapter._in_flight or adapter._executor is None:
                return JSONResponse({"applied": False})
            executor = adapter._executor
            assert isinstance(executor, PiExecutor)
            state = executor._session_states.get(adapter._session_key)
            if state is None or state.rpc is None:
                return JSONResponse({"applied": False})
            try:
                await executor._apply_thinking_level(state, state.rpc, thinking, spawned=False)
            except (OSError, RuntimeError) as exc:
                _logger.warning("Pi settings update failed: %s", exc)
                return JSONResponse(
                    {"detail": "Pi did not apply the reasoning effort."}, status_code=503
                )
            return JSONResponse({"applied": True})

    async def bootstrap_permission_tier(request: Request) -> Response:
        nonlocal scoped_launcher
        denied = adapter._check_auth(request)
        if denied is not None:
            return denied
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"installed": False}, status_code=400)
        session_id = payload.get("session_id") if isinstance(payload, dict) else None
        if not isinstance(session_id, str) or not session_id:
            return JSONResponse({"installed": False}, status_code=400)
        adapter._check_conversation_id(request, session_id)
        adapter._session_key = session_id
        try:
            executor = adapter._ensure_executor()
            if payload.get("phase") == "configure":
                descriptor = payload.get("launcher")
                if (
                    adapter._in_flight
                    or not isinstance(executor, PiExecutor)
                    or not isinstance(descriptor, dict)
                ):
                    return JSONResponse({"installed": False}, status_code=400)
                await executor.configure_scoped_bootstrap(session_id, descriptor)
            if payload.get("phase") == "prepare":
                locator = payload.get("handoff")
                if not isinstance(executor, PiExecutor) or not isinstance(locator, str):
                    return JSONResponse({"installed": False}, status_code=400)
                return JSONResponse(
                    await executor.prepare_scoped_bootstrap(session_id, Path(locator))
                )
            if payload.get("phase") not in (None, "confirm", "configure"):
                return JSONResponse({"installed": False}, status_code=400)
            installed = isinstance(
                executor, PiExecutor
            ) and await executor.bootstrap_permission_tier(session_id)
            if installed and isinstance(executor, PiExecutor):
                scoped_launcher = executor._scoped_launchers.get(session_id)
        except PiPermissionBootstrapError as exc:
            _logger.warning("Pi permission bootstrap failed: %s", exc)
            return JSONResponse(
                {"installed": False, "error": exc.code, "reason": exc.reason}, status_code=503
            )
        except PiSdkLoaderUnavailableError:
            _logger.warning("Pi permission bootstrap failed", exc_info=True)
            return JSONResponse(
                {"installed": False, "error": PiSdkLoaderUnavailableError.code}, status_code=503
            )
        except Exception:
            _logger.warning("Pi permission bootstrap failed", exc_info=True)
            installed = False
        return JSONResponse({"installed": installed}, status_code=200 if installed else 503)

    app.add_api_route("/v1/permission-tier/bootstrap", bootstrap_permission_tier, methods=["POST"])
    return app


class PiSettingsRequest(BaseModel):
    """An idle-time effort update; active turns use the next request's value."""

    effort: str | None = None


class PiLiveSettingsRequest(BaseModel):
    """An idle RPC selection, distinguishing reset from omitted controls."""

    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    effort: str | None = None
    preserve_effort: str | None = None
