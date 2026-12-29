"""Session init must not reinstate a spec entry retired by a concurrent reset.

``POST /v1/sessions`` resolves the agent spec early and memoizes it into the
session-keyed spec cache only at the very end of init. An agent-cache reset
landing in between (``POST /v1/sessions/{id}/agent-cache/reset`` — issued by
the server when the user edits the session's agent or its MCP servers) pops
the entry and bumps the session's cache generation; init must not write the
superseded entry back, or every later spec read on the session serves the
pre-reset bundle (instructions, MCP servers, local tools, bundle workdir)
until the next invalidation.

Drives the runner app over real HTTP (ASGI): init is held open inside a slow
agent-spec resolution (the way a slow bundle download holds it open), the
reset is acknowledged mid-init, then a spec-derived read
(``GET /v1/sessions/{id}/skills``) must reflect the post-reset spec.

Usage::

    pytest tests/runner/test_app_session_init_cache_reset_race.py -v
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner import create_runner_app
from omnigent.runner.app import get_session_agent_id
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.native import ResolvedSpec
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.spec.types import AgentSpec, MCPServerConfig, SkillSpec, ToolGroupsConfig
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient

_SESSION_ID = "cacheinit_5f0f70bd0e9f4d92a51d8bd4a3a1c9d7"
_AGENT_ID = "agentinit_1febd0be51c94b309a6f9f19c1f6f8aa"


class _SessionSnapshotServerClient(NullServerClient):
    """Server stub whose ``GET /v1/sessions/{id}`` names the bound agent.

    The post-reset spec re-resolution reads the session snapshot to find the
    agent id; the null parent's empty body would abort that read before the
    resolver is ever consulted.
    """

    class _SnapshotResponse(NullServerClient._Response):
        """Stub 200 carrying the session→agent binding."""

        def json(self) -> dict[str, Any]:
            """Return the minimal session snapshot body."""
            return {
                "id": _SESSION_ID,
                "agent_id": _AGENT_ID,
                "created_at": 1234,
                "workspace": None,
            }

    async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Serve the session snapshot; defer everything else to the null parent.

        :param url: Request path, e.g. ``"/v1/sessions/<id>"``.
        :param kwargs: Extra keyword arguments (forwarded to the parent).
        :returns: Snapshot response for the session URL, empty 200 otherwise.
        """
        if url.split("?", 1)[0] == f"/v1/sessions/{_SESSION_ID}":
            return self._SnapshotResponse()
        return await super().get(url, **kwargs)


def _spec(version: str) -> AgentSpec:
    """Build an agent spec carrying a version-marked, user-invocable skill.

    ``skills_filter="none"`` suppresses host-skill discovery and the journal and
    memory groups are off, which drops Omnigent's own skills, so the skills read is
    exactly the bundled set — hermetic, independent of the dev's real
    ``~/.claude/skills/``.

    :param version: Marker distinguishing the pre-reset ("v1") from the
        post-reset ("v2") spec.
    :returns: The stub agent spec.
    """
    return AgentSpec(
        spec_version=1,
        name=f"cache-reset-race-{version}",
        instructions=f"instructions {version}",
        skills=[
            SkillSpec(
                name=f"marker-{version}",
                description=f"sentinel skill from the {version} bundle",
                content="noop",
            )
        ],
        skills_filter="none",
        tool_groups=ToolGroupsConfig(journal=False, memory=False),
    )


@pytest.mark.asyncio
async def test_session_init_memoizes_spec_when_no_reset_intervenes() -> None:
    """Absent a reset, init's spec-cache write must stand (no over-fencing).

    Guards the fence added for the reset race: a session that saw no
    invalidation during init must serve later spec reads from the entry init
    memoized, without re-consulting the resolver.
    """
    resolver_calls = 0

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        return _spec("v1" if resolver_calls == 1 else "v2")

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SessionSnapshotServerClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID},
        )
        assert init_resp.status_code == 201, init_resp.text
        skills_resp = await client.post(
            f"/v1/sessions/{_SESSION_ID}/skills/resolve", json={"name": "missing-skill"}
        )

    assert skills_resp.status_code == 404, skills_resp.text
    names = set(skills_resp.json()["available"])
    assert resolver_calls == 1, (
        f"spec read after an uninterrupted init re-consulted the resolver "
        f"({resolver_calls} calls): init's memoization was wrongly suppressed"
    )
    assert names == {"marker-v1"}, f"init's resolved spec not served; skills = {sorted(names)}"


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", ["skills", "mcp"])
async def test_lazy_metadata_policy_failure_is_structured_and_recovers(
    metadata: str, monkeypatch: pytest.MonkeyPatch, pinned_runner_log: Path
) -> None:
    from omnigent.runner import app as runner_app
    from omnigent.runner.mcp_manager import McpSchemasResult
    from omnigent.runner.policy import AgentStartPolicyError

    broken = False

    async def gate(spec: AgentSpec, harness: str) -> AgentSpec:
        if broken:
            raise AgentStartPolicyError("private_policy_name", "private failure detail")
        return spec

    monkeypatch.setattr(runner_app, "_apply_agent_start_gate", gate)
    resolver = AsyncMock(return_value=_spec("v1"))
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    mcp = AsyncMock()
    mcp.schemas_for.return_value = McpSchemasResult(schemas=[], tool_names=set(), failures={})
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=_SessionSnapshotServerClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
        mcp_manager=mcp,
    )
    path, body = (
        ("skills/resolve", {"name": "marker-v1"})
        if metadata == "skills"
        else ("mcp/execute", {"method": "tools/list"})
    )
    async with _runner_client(app) as client:
        initialized = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert initialized.status_code == 201, initialized.text
        assert (
            await client.post(f"/v1/sessions/{_SESSION_ID}/{path}", json=body)
        ).status_code == 200
        calls_before_failure = mcp.schemas_for.await_count
        broken = True
        reset = await client.post(f"/v1/sessions/{_SESSION_ID}/agent-cache/reset")
        assert reset.status_code == 200, reset.text
        rejected = await client.post(f"/v1/sessions/{_SESSION_ID}/{path}", json=body)
        assert rejected.status_code == 403, rejected.text
        assert rejected.json() == {
            "error": "agent_start_policy_unevaluable",
            "detail": (
                "Request failed on the runner; "
                f"see the runner log for details: {pinned_runner_log}"
            ),
        }
        assert mcp.schemas_for.await_count == calls_before_failure
        broken = False
        reset = await client.post(f"/v1/sessions/{_SESSION_ID}/agent-cache/reset")
        assert reset.status_code == 200, reset.text
        recovered = await client.post(f"/v1/sessions/{_SESSION_ID}/{path}", json=body)
        assert recovered.status_code == 200, recovered.text
        assert len(manager.get_client_calls) == 1


class _MetadataReadsServerClient(NullServerClient):
    """
    Server stub whose session metadata reads fail until ``readable`` is set, while
    its file store always accepts uploads and records their bytes.
    """

    def __init__(self, workspace: Path) -> None:
        """
        :param workspace: The session's stored workspace, e.g. ``Path("/repo")``.
        """
        self.readable = False
        self.workspace = workspace
        self.uploaded: list[bytes] = []

    async def get(self, url: str, **kwargs: Any) -> Any:
        """Answer the session metadata read, failing it until it is readable."""
        if url != f"/v1/sessions/{_SESSION_ID}":
            return await super().get(url, **kwargs)
        if not self.readable:
            return httpx.Response(503)
        body = {"id": _SESSION_ID, "agent_id": _AGENT_ID, "workspace": str(self.workspace)}
        return httpx.Response(200, json=body)

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Accept a session file upload, recording its bytes."""
        if url != f"/v1/sessions/{_SESSION_ID}/resources/files":
            return await super().post(url, **kwargs)
        self.uploaded.append(kwargs["files"]["file"][1])
        return httpx.Response(201, json={"id": "file_1"})


@pytest.mark.asyncio
async def test_upload_refuses_while_the_session_workspace_is_unreadable(tmp_path: Path) -> None:
    """
    While the session's metadata can't be read, its workspace is unknown: an upload
    is refused instead of reading the runner's workspace, though the file store
    would accept it. Before session init has cached the spec, the spec can't be
    resolved either, so the refusal is that the file tools aren't known to be on.
    Once the metadata reads, the session uploads its own file.
    """
    runner_root = tmp_path / "runner"
    session_root = tmp_path / "session"
    for root, content in ((runner_root, "runner copy"), (session_root, "session copy")):
        root.mkdir()
        (root / "report.md").write_text(content)
    server = _MetadataReadsServerClient(session_root)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=AsyncMock(
            return_value=AgentSpec(
                spec_version=1, skills_filter="none", tool_groups=ToolGroupsConfig(files=True)
            )
        ),
        server_client=server,  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(
            runner_workspace=runner_root, terminal_registry=None
        ),
        runner_workspace=runner_root,
    )
    call = {
        "method": "tools/call",
        "params": {"name": "sys_files_upload", "arguments": {"path": "report.md"}},
    }
    async with _runner_client(app) as client:
        spec_less = await client.post(f"/v1/sessions/{_SESSION_ID}/mcp/execute", json=call)
        init = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert init.status_code == 201, init.text
        refused = await client.post(f"/v1/sessions/{_SESSION_ID}/mcp/execute", json=call)
        uploaded_while_unreadable = list(server.uploaded)
        server.readable = True
        shared = await client.post(f"/v1/sessions/{_SESSION_ID}/mcp/execute", json=call)

    assert "tool_groups.files setting can't be checked" in spec_less.text, spec_less.text
    assert "the session workspace is unknown" in refused.text, refused.text
    assert uploaded_while_unreadable == []
    assert "file_1" in shared.text, shared.text
    assert server.uploaded == [b"session copy"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_path", "pause_at"),
    [
        ("session-init", "resolver"),
        ("direct-stream", "resolver"),
        ("direct-stream", "snapshot"),
        ("background", "gate"),
    ],
    ids=["session-init", "direct-stream", "direct-stream-snapshot", "background-gate"],
)
async def test_session_init_does_not_reinstate_spec_superseded_by_reset(
    setup_path: str, pause_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reset during session or turn setup wins over its cache write.

    Pause resolution, snapshot lookup, or background gating, reset, then release
    setup. Both versions declare the same harness so provenance checks cannot
    hide a stale cache write.
    """
    from omnigent.runner import app as runner_app

    lookup_entered = asyncio.Event()
    release_lookup = asyncio.Event()
    resolver_calls = 0
    background_task: asyncio.Task[Any] | None = None
    original_gate = runner_app._apply_agent_start_gate

    async def gate(spec: AgentSpec, harness: str) -> AgentSpec:
        nonlocal background_task
        gated_spec = await original_gate(spec, harness)
        if pause_at == "gate" and not lookup_entered.is_set():
            background_task = asyncio.current_task()
            lookup_entered.set()
            await release_lookup.wait()
        return gated_spec

    monkeypatch.setattr(runner_app, "_apply_agent_start_gate", gate)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        if resolver_calls == 1 and pause_at == "resolver":
            lookup_entered.set()
            await release_lookup.wait()
        spec = _spec("v1" if resolver_calls == 1 else "v2")
        spec.executor.config["harness"] = "claude-sdk"
        return spec

    class SnapshotClient(_SessionSnapshotServerClient):
        async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            if pause_at == "snapshot" and url == f"/v1/sessions/{_SESSION_ID}":
                lookup_entered.set()
                await release_lookup.wait()
            return await super().get(url, **kwargs)

    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=SnapshotClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    is_turn = setup_path != "session-init"
    stream = setup_path == "direct-stream"
    async with _runner_client(app) as client:
        setup_task = asyncio.create_task(
            client.post(
                (
                    f"/v1/sessions/{_SESSION_ID}/events" + ("?stream=true" if stream else "")
                    if is_turn
                    else "/v1/sessions"
                ),
                json=(
                    {
                        "type": "message",
                        "role": "user",
                        "agent_id": _AGENT_ID,
                        "harness_override": "claude-sdk",
                    }
                    if is_turn
                    else {"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
                ),
            )
        )
        await asyncio.wait_for(lookup_entered.wait(), timeout=10)

        reset_resp = await client.post(
            f"/v1/sessions/{_SESSION_ID}/agent-cache/reset",
            json={"agent_id": _AGENT_ID},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["reset"] is True

        release_lookup.set()
        setup_resp = await asyncio.wait_for(setup_task, timeout=30)
        assert setup_resp.status_code == (
            202 if setup_path == "background" else 200 if stream else 201
        ), setup_resp.text
        if setup_path == "background":
            assert background_task is not None
            await asyncio.wait_for(background_task, timeout=10)
        if stream:
            assert "response.failed" not in setup_resp.text, setup_resp.text
        if is_turn:
            assert manager.get_client_calls

        skills_resp = await client.post(
            f"/v1/sessions/{_SESSION_ID}/skills/resolve", json={"name": "missing-skill"}
        )

    assert skills_resp.status_code == 404, skills_resp.text
    names = set(skills_resp.json()["available"])

    # The acknowledged reset retired the v1 entry: the next spec read must
    # consult the resolver again rather than be served init's stale write.
    assert resolver_calls == 2, (
        "spec read after an acknowledged agent-cache reset was served from the "
        "session spec cache: session setup reinstated the superseded entry "
        f"(resolver consulted {resolver_calls} time(s), expected 2)"
    )
    assert "marker-v2" in names, f"post-reset spec not served; skills = {sorted(names)}"
    assert "marker-v1" not in names, (
        f"superseded pre-reset spec still served after reset; skills = {sorted(names)}"
    )


_NEW_AGENT_ID = "agentswitch_9c2c1f5f0e5a4a76a1d2b3c4d5e6f708"


class _SwitchableSnapshotServerClient(NullServerClient):
    """Server stub whose session snapshot names a switchable agent.

    Mutating :attr:`agent_id` mid-test mimics the server-side agent edit that
    accompanies a mid-init agent-cache reset, so the runner's snapshot
    fallback observably disagrees with the binding init resolved.
    """

    class _SnapshotResponse(NullServerClient._Response):
        """Stub 200 carrying a caller-supplied session snapshot body."""

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            """Return the session snapshot body supplied at construction."""
            return self._payload

    def __init__(self, session_id: str, agent_id: str) -> None:
        self._session_id = session_id
        self.agent_id = agent_id

    async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Serve the current snapshot; defer everything else to the null parent.

        :param url: Request path, e.g. ``"/v1/sessions/<id>"``.
        :param kwargs: Extra keyword arguments (forwarded to the parent).
        :returns: Snapshot response for the session URL, empty 200 otherwise.
        """
        if url.split("?", 1)[0] == f"/v1/sessions/{self._session_id}":
            return self._SnapshotResponse(
                {
                    "id": self._session_id,
                    "agent_id": self.agent_id,
                    "created_at": 1234,
                    "workspace": None,
                }
            )
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
async def test_session_init_does_not_reinstate_agent_binding_superseded_by_reset() -> None:
    """A reset acknowledged during init also wins over the agent-id binding.

    ``_clear_session_agent_caches`` retires ``_session_agent_ids`` alongside
    the spec entry, and two reset paths later read that binding to pick which
    agent's shared spec-cache entry to drop (``reset_session_agent_cache``'s
    no-body fallback and ``reset_session_state``). An init that reinstated a
    superseded binding would misdirect them at the old agent, so the write is
    fenced by the same generation guard as the spec-cache memoization.

    Steps (over the runner's HTTP API, plus the module-level binding
    accessor):

    1. ``POST /v1/sessions`` with the old agent — init starts; agent-spec
       resolution blocks, holding init open.
    2. The server-side agent switch lands: the snapshot now names the new
       agent, and the accompanying ``POST /v1/sessions/{id}/agent-cache/reset``
       retires the old agent's caches mid-init.
    3. Resolution completes; init finishes on the old agent's spec.
    4. The binding must not have been reinstated, and a body-less reset must
       fall back to the fresh snapshot's (new) agent rather than pop the old
       agent's shared entry.
    """
    session_id = "cachebindrace_7a41c3d0b52e4f8fa6c1de92b30a54e1"
    resolver_entered = asyncio.Event()
    release_resolver = asyncio.Event()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        resolver_entered.set()
        await release_resolver.wait()
        return _spec("v1")

    server_client = _SwitchableSnapshotServerClient(session_id, _AGENT_ID)
    process_manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_task = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": _AGENT_ID},
            )
        )
        await asyncio.wait_for(resolver_entered.wait(), timeout=10)

        # The user's agent edit lands mid-init: the server now binds the new
        # agent and invalidates the old agent's runner-side caches.
        server_client.agent_id = _NEW_AGENT_ID
        reset_resp = await client.post(
            f"/v1/sessions/{session_id}/agent-cache/reset",
            json={"agent_id": _AGENT_ID},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["reset"] is True

        release_resolver.set()
        init_resp = await asyncio.wait_for(init_task, timeout=30)
        assert init_resp.status_code == 201, init_resp.text

        assert get_session_agent_id(session_id) is None, (
            "init reinstated the agent-id binding retired by the mid-init "
            f"reset (bound {get_session_agent_id(session_id)!r})"
        )

        # The reset could not release the harness (init had not registered
        # it yet), and with the binding absent the next turn's prior-binding
        # teardown would skip release, so a new agent sharing the harness
        # and model would reuse the superseded spec's baked environment.
        # Init itself must release the process it spawned mid-race.
        assert process_manager.released == [session_id], (
            "init did not release the harness spawned from the superseded "
            f"spec after a raced reset (released: {process_manager.released})"
        )
        assert process_manager.release_calls[-1][1] is not None, (
            "the fence-fired release was unconditional: it must carry the "
            "idle cutoff so a concurrent consumer of the shared entry is "
            "never torn down mid-turn"
        )

        # The just-created session must stay readable after the fence-fired
        # release: no subprocess is registered, but the session is live, so
        # the runner GET serves it (idle) with the authoritative binding
        # from the post-switch server snapshot.
        get_resp = await client.get(f"/v1/sessions/{session_id}")
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json()["agent_id"] == _NEW_AGENT_ID, (
            "runner GET did not serve the snapshot binding after the "
            f"fence-fired release (got {get_resp.json()['agent_id']!r})"
        )
        assert get_resp.json()["status"] == "idle"

        fallback_resp = await client.post(
            f"/v1/sessions/{session_id}/agent-cache/reset",
            json={},
        )

    assert fallback_resp.status_code == 200
    assert fallback_resp.json()["agent_id"] == _NEW_AGENT_ID, (
        "body-less reset was misdirected at the superseded agent binding "
        f"instead of the fresh snapshot's agent (got "
        f"{fallback_resp.json()['agent_id']!r})"
    )


@pytest.mark.asyncio
async def test_session_init_memoizes_agent_binding_when_no_reset_intervenes() -> None:
    """Absent a reset, init's agent-id binding must stand (no over-fencing).

    Guards the fence added for the binding: a session that saw no
    invalidation during init must keep the binding init wrote, and a later
    body-less reset must be served from it rather than the session snapshot.
    """
    session_id = "cachebindkeep_2e95abf04c47d5a08b3c6d19e7f2ab41"

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return _spec("v1")

    server_client = _SwitchableSnapshotServerClient(session_id, _AGENT_ID)
    process_manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": _AGENT_ID},
        )
        assert init_resp.status_code == 201, init_resp.text
        assert get_session_agent_id(session_id) == _AGENT_ID, (
            "uninterrupted init failed to memoize the agent-id binding: "
            "the fence was wrongly applied without a reset"
        )
        assert process_manager.released == [], (
            "uninterrupted init released the harness it just spawned: "
            "the fence-fired release was wrongly applied without a reset"
        )

        # Even if the snapshot were to disagree, the reset must be served
        # from the binding init memoized.
        server_client.agent_id = _NEW_AGENT_ID
        reset_resp = await client.post(
            f"/v1/sessions/{session_id}/agent-cache/reset",
            json={},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["agent_id"] == _AGENT_ID, (
            "body-less reset ignored the binding memoized by an uninterrupted "
            f"init (got {reset_resp.json()['agent_id']!r})"
        )

        # That reset retired the binding while the session (and its harness
        # process) stays live. The runner GET must not 500 on the transiently
        # unbound session: it serves the authoritative binding from the
        # server snapshot instead.
        get_resp = await client.get(f"/v1/sessions/{session_id}")

    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["agent_id"] == _NEW_AGENT_ID, (
        "runner GET did not serve the server snapshot binding for a "
        f"reset-unbound session (got {get_resp.json()['agent_id']!r})"
    )


class _BlockingVersionServerClient(_SwitchableSnapshotServerClient):
    """Snapshot stub whose ``GET /api/version`` probe blocks until released.

    The legacy (no-envelope) init path awaits the server-version probe before
    the agent spec is ever resolved; holding that probe open exposes the
    earliest await of init to a concurrent reset.
    """

    def __init__(self, session_id: str, agent_id: str) -> None:
        super().__init__(session_id, agent_id)
        self.version_probe_entered = asyncio.Event()
        self.release_version_probe = asyncio.Event()

    async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Block the version probe; defer everything else to the parent.

        :param url: Request path, e.g. ``"/api/version"``.
        :param kwargs: Extra keyword arguments (forwarded to the parent).
        :returns: Empty 200 for the version probe (parsed as an unknown
            version), snapshot/empty responses otherwise.
        """
        if url.split("?", 1)[0] == "/api/version":
            self.version_probe_entered.set()
            await self.release_version_probe.wait()
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
async def test_session_init_fences_reset_during_legacy_context_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reset landing during the legacy-init version probe is also fenced.

    Init's first await on the no-envelope path is ``_get_server_version``'s
    ``GET /api/version`` network probe, which runs *before* the agent spec is
    resolved. The cache generation must therefore be captured before that
    load: captured any later, a reset acknowledged during the probe bumps the
    generation before the capture, the fence sees a "current" generation, and
    init reinstates the superseded spec entry and agent binding after all.

    Steps (over the runner's HTTP API):

    1. ``POST /v1/sessions`` with no init envelope — init blocks inside the
       ``/api/version`` probe, before the resolver is consulted.
    2. ``POST /v1/sessions/{id}/agent-cache/reset`` — the invalidation lands
       during that earliest await.
    3. The probe releases; init resolves the pre-reset ("v1") spec and
       finishes.
    4. A spec-derived read must re-resolve and serve the post-reset ("v2")
       spec, and the agent-id binding must not have been reinstated.
    """
    session_id = "cachelegacy_8d3f2a614b7c4e0f9a25c6d1e8b74f03"
    resolver_calls = 0

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        return _spec("v1" if resolver_calls == 1 else "v2")

    server_client = _BlockingVersionServerClient(session_id, _AGENT_ID)
    # The version probe is module-memoized once it succeeds; force the miss so
    # the legacy context load genuinely awaits the (blocked) network probe.
    monkeypatch.setattr("omnigent.runner.app._server_version", None)

    process_manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_task = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": _AGENT_ID},
            )
        )
        await asyncio.wait_for(server_client.version_probe_entered.wait(), timeout=10)

        reset_resp = await client.post(
            f"/v1/sessions/{session_id}/agent-cache/reset",
            json={"agent_id": _AGENT_ID},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["reset"] is True

        server_client.release_version_probe.set()
        init_resp = await asyncio.wait_for(init_task, timeout=30)
        assert init_resp.status_code == 201, init_resp.text

        assert get_session_agent_id(session_id) is None, (
            "init reinstated the agent-id binding retired by a reset during "
            "the legacy context load"
        )
        assert process_manager.released == [session_id], (
            "init did not release the harness spawned from the superseded "
            f"spec after a reset during the legacy context load "
            f"(released: {process_manager.released})"
        )

        skills_resp = await client.post(
            f"/v1/sessions/{session_id}/skills/resolve", json={"name": "missing-skill"}
        )

    assert skills_resp.status_code == 404, skills_resp.text
    names = set(skills_resp.json()["available"])
    assert resolver_calls == 2, (
        "spec read after a reset acknowledged during the legacy context load "
        "was served from the session spec cache: the generation was captured "
        f"after init's first await (resolver consulted {resolver_calls} "
        "time(s), expected 2)"
    )
    assert "marker-v2" in names, f"post-reset spec not served; skills = {sorted(names)}"
    assert "marker-v1" not in names, (
        f"superseded pre-reset spec still served after reset; skills = {sorted(names)}"
    )


class _BlockingSpawnProcessManager(_FakeProcessManager):
    """Process-manager stub whose harness spawn blocks until released.

    Init's eager ``get_client`` call runs *after* the spec-cache write, so
    holding the spawn open exposes the window in which the spec entry is
    already memoized when the reset lands.
    """

    def __init__(self, client: _ScriptedHarnessClient) -> None:
        super().__init__(client)
        self.spawn_entered = asyncio.Event()
        self.second_request_entered = asyncio.Event()
        self.release_spawn = asyncio.Event()

    async def get_client(
        self, conversation_id: str, harness: str, env: Any = None
    ) -> _ScriptedHarnessClient:
        """Block the first spawn until the test releases it.

        :param conversation_id: Session/conversation id being spawned for.
        :param harness: Harness name (forwarded to the parent).
        :param env: Spawn environment (forwarded to the parent).
        :returns: The scripted client, once released.
        """
        if self.spawn_entered.is_set():
            self.second_request_entered.set()
        self.spawn_entered.set()
        await self.release_spawn.wait()
        return await super().get_client(conversation_id, harness, env)


@pytest.mark.asyncio
async def test_session_init_fences_reset_during_harness_spawn() -> None:
    """A reset landing during init's harness spawn still loses to the fence.

    Unlike the resolver- and version-probe races, here the reset lands
    *after* init's fenced spec-cache write has executed: the reset pops that
    entry and bumps the generation, so init must not reinstate the agent-id
    binding afterwards, must release the harness it spawned from the
    superseded spec, and the next spec read must re-resolve.
    """
    session_id = "cachespawn_4b81c9e2d63f4a07b5a2c8f1d90e6b72"
    resolver_calls = 0

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        return _spec("v1" if resolver_calls == 1 else "v2")

    server_client = _SwitchableSnapshotServerClient(session_id, _AGENT_ID)
    process_manager = _BlockingSpawnProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_task = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": _AGENT_ID},
            )
        )
        await asyncio.wait_for(process_manager.spawn_entered.wait(), timeout=10)

        reset_resp = await client.post(
            f"/v1/sessions/{session_id}/agent-cache/reset",
            json={"agent_id": _AGENT_ID},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["reset"] is True

        process_manager.release_spawn.set()
        init_resp = await asyncio.wait_for(init_task, timeout=30)
        assert init_resp.status_code == 201, init_resp.text

        assert get_session_agent_id(session_id) is None, (
            "init reinstated the agent-id binding retired by a reset during the harness spawn"
        )
        assert process_manager.released == [session_id], (
            "init did not release the harness spawned from the superseded "
            f"spec after a reset during the spawn "
            f"(released: {process_manager.released})"
        )

        get_resp = await client.get(f"/v1/sessions/{session_id}")
        assert get_resp.status_code == 200, get_resp.text

        skills_resp = await client.post(
            f"/v1/sessions/{session_id}/skills/resolve", json={"name": "missing-skill"}
        )

    assert skills_resp.status_code == 404, skills_resp.text
    names = set(skills_resp.json()["available"])
    # The reset popped the spec entry init memoized just before the spawn:
    # the next spec read must consult the resolver again.
    assert resolver_calls == 2, (
        "spec read after a reset acknowledged during the harness spawn was "
        "served from the session spec cache "
        f"(resolver consulted {resolver_calls} time(s), expected 2)"
    )
    assert "marker-v2" in names, f"post-reset spec not served; skills = {sorted(names)}"


def _advertised_tool_names(posted_body: dict[str, Any]) -> set[str]:
    """Return all function/tool names sent to the harness on a turn."""
    names: set[str] = set()
    for entry in posted_body.get("tools", []):
        if not isinstance(entry, dict):
            continue
        function = entry.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
        elif isinstance(entry.get("name"), str):
            names.add(entry["name"])
    return names


async def _wait_for_turn_completion(
    harness_client: _ScriptedHarnessClient,
    session_id: str,
    expected_turns: int,
) -> set[str]:
    """Await the background turn task for *session_id* and return its advertised tools."""
    turn_task = next(
        (t for t in asyncio.all_tasks() if t.get_name() == f"turn-{session_id}"),
        None,
    )
    if turn_task is not None:
        await asyncio.wait_for(asyncio.shield(turn_task), timeout=10.0)
    assert len(harness_client.posted_bodies) >= expected_turns, (
        f"turn {expected_turns} for {session_id} never posted to the harness"
    )
    return _advertised_tool_names(harness_client.posted_bodies[expected_turns - 1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("init_revisions", "overlap", "override_on_reinit", "expected_resolves", "expect_release"),
    [
        (("agentinit/bundle-v1",), False, False, 1, False),
        (("agentinit/bundle-v1",), True, False, 1, False),
        (("agentinit/bundle-v0",), True, False, 2, True),
        ((None,), False, False, 2, False),
        (("agentinit/bundle-v1", "agentinit/bundle-v0"), False, False, 3, False),
        (("agentinit/bundle-v0", "agentinit/bundle-v1"), False, False, 3, False),
        (("agentinit/bundle-v1", None), False, False, 3, False),
        ((None, "agentinit/bundle-v1"), False, True, 3, False),
    ],
    ids=[
        "after-init",
        "during-spawn",
        "new-revision-during-spawn",
        "unstamped-init",
        "re-init-turn-matches-old",
        "re-init-turn-matches-new",
        "unstamped-re-init",
        "override-on-re-init",
    ],
)
async def test_first_turn_checks_init_spec_revision(
    init_revisions: tuple[str | None, ...],
    overlap: bool,
    override_on_reinit: bool,
    expected_resolves: int,
    expect_release: bool,
    request: pytest.FixtureRequest,
) -> None:
    session_id = f"cachefirstturn_{request.node.callspec.id}"
    revision = "agentinit/bundle-v1"
    resolver = AsyncMock(
        side_effect=[
            *[
                ResolvedSpec(
                    spec=_spec(f"init-{index}"), workdir=None, agent_revision=init_revision
                )
                for index, init_revision in enumerate(init_revisions)
            ],
            ResolvedSpec(spec=_spec("turn"), workdir=None, agent_revision=revision),
        ],
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> ResolvedSpec:
        return await resolver(agent_id, session_id)

    harness_client = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    process_manager = _BlockingSpawnProcessManager(harness_client)
    app = create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=_SwitchableSnapshotServerClient(session_id, _AGENT_ID),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    async with _runner_client(app) as client:
        init_payload: dict[str, Any] = {"session_id": session_id, "agent_id": _AGENT_ID}
        skills_path = f"/v1/sessions/{session_id}/skills/resolve"
        for _ in init_revisions[:-1]:
            process_manager.release_spawn.set()
            init_resp = await client.post("/v1/sessions", json=init_payload)
            assert init_resp.status_code == 201, init_resp.text
            skills = await client.post(skills_path, json={"name": "missing-skill"})
            assert skills.json()["available"] == ["marker-init-0"]
        if override_on_reinit:
            init_payload = build_runner_session_init_payload(
                Conversation(
                    id=session_id,
                    agent_id=_AGENT_ID,
                    harness_override="openai-agents",
                    created_at=1234,
                    updated_at=1234,
                    root_conversation_id=session_id,
                ),
                server_version="0.24.0.dev0",
            )
        init_task = asyncio.create_task(client.post("/v1/sessions", json=init_payload))
        try:
            await asyncio.wait_for(process_manager.spawn_entered.wait(), timeout=10)
            if not overlap:
                process_manager.release_spawn.set()
                init_resp = await asyncio.wait_for(asyncio.shield(init_task), timeout=10)
                assert init_resp.status_code == 201, init_resp.text
            response = await client.post(
                f"/v1/sessions/{session_id}/events?stream=false",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": _AGENT_ID,
                    "agent_revision": revision,
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            )
            assert response.status_code == 202, response.text
            await asyncio.wait_for(process_manager.second_request_entered.wait(), timeout=10)
        finally:
            process_manager.release_spawn.set()
            init_resp = await asyncio.wait_for(init_task, timeout=10)
        assert init_resp.status_code == 201, init_resp.text
        await _wait_for_turn_completion(harness_client, session_id, 1)
        if len(init_revisions) > 1:
            skills = await client.post(skills_path, json={"name": "missing-skill"})
            assert skills.json()["available"] == ["marker-turn"]

    assert resolver.await_count == expected_resolves
    assert [session for session, _ in process_manager.release_calls] == (
        [session_id] if expect_release else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("init_kind", ["envelope", "legacy"])
async def test_session_init_during_mcp_discovery_keeps_builtin_and_mcp_tools(
    init_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session init arriving during MCP discovery must not drop built-in tools.

    Reproduces the message-before-init race: a turn starts before
    ``POST /v1/sessions``, populates built-in tool schemas, then pauses inside
    ``ProxyMcpManager.schemas_for``. While that await is open,
    ``POST /v1/sessions`` invalidates the built-in tool surface. The turn must
    still advertise built-in and MCP tools on both that turn and the next turn,
    and an envelope init's newly enabled peer-messaging tools must take effect.
    """
    session_id = f"toolcacheinit_{init_kind}_8e4f9a21b3c64d7e9f01a2b3c4d5e6f7"
    agent_id = f"agenttoolcache_{init_kind}_1a2b3c4d5e6f708192a3b4c5d6e7f809"
    mcp_entered = asyncio.Event()
    release_mcp = asyncio.Event()
    paused_once = False

    spec = AgentSpec(
        spec_version=1,
        name=f"tool-cache-race-{init_kind}",
        spawn=True,
        skills_filter="none",
        mcp_servers=[MCPServerConfig(name="tracker", transport="registry")],
    )

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return spec

    async def _schemas_for(self: ProxyMcpManager, _spec: AgentSpec) -> McpSchemasResult:
        nonlocal paused_once
        del self, _spec
        if not paused_once:
            paused_once = True
            mcp_entered.set()
            await release_mcp.wait()
        return McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": "mcp__tracker__ping",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={"mcp__tracker__ping"},
            failures={},
        )

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)

    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SwitchableSnapshotServerClient(session_id, agent_id),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    message = {
        "type": "message",
        "role": "user",
        "agent_id": agent_id,
        "harness": "openai-agents",
        "content": [{"type": "input_text", "text": "hello"}],
    }
    if init_kind == "envelope":
        conv = Conversation(
            id=session_id,
            agent_id=agent_id,
            runner_id="runner_test",
            created_at=1234,
            updated_at=1234,
            root_conversation_id=session_id,
        )
        init_payload: dict[str, Any] = build_runner_session_init_payload(
            conv,
            server_version="0.24.0.dev0",
            peer_messaging_enabled=True,
        )
    else:
        init_payload = {"session_id": session_id, "agent_id": agent_id}

    async with _runner_client(app) as client:
        turn1_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn1_resp.status_code == 202, turn1_resp.text
        await asyncio.wait_for(mcp_entered.wait(), timeout=10)

        init_resp = await client.post("/v1/sessions", json=init_payload)
        assert init_resp.status_code == 201, init_resp.text

        release_mcp.set()
        turn1_tools = await _wait_for_turn_completion(harness_client, session_id, 1)

        turn2_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn2_resp.status_code == 202, turn2_resp.text
        turn2_tools = await _wait_for_turn_completion(harness_client, session_id, 2)

    for turn_label, tools in (("turn 1", turn1_tools), ("turn 2", turn2_tools)):
        assert "sys_list_models" in tools, f"{turn_label} lost built-in tools: {sorted(tools)}"
        assert "mcp__tracker__ping" in tools, f"{turn_label} lost MCP tools: {sorted(tools)}"
        if init_kind == "envelope":
            assert "sys_session_send" in tools, (
                f"{turn_label} missed envelope peer-messaging tool: {sorted(tools)}"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mcp_only", "at_publish"), [(True, False), (False, False), (True, True)])
async def test_agent_cache_reset_during_mcp_discovery_keeps_builtins_and_refreshes_next_turn(
    monkeypatch: pytest.MonkeyPatch,
    mcp_only: bool,
    at_publish: bool,
) -> None:
    """An agent-cache reset during MCP discovery keeps turn-1 built-ins and refreshes turn 2.

    The in-flight turn must not drop built-in tools on turn 1, and it must not
    cache the superseded v1 built-in or MCP schemas over the acknowledged reset,
    so turn 2 picks up the v2 spec's built-ins and MCP tools.
    """
    session_id = "toolcachereset_3f7c8a12b4d54e6f8a90b1c2d3e4f5a6"
    agent_id = "agentcachereset_9a8b7c6d5e4f30211223344556677889"
    mcp_entered = asyncio.Event()
    release_mcp = asyncio.Event()
    resolver_version = "v1"

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        is_v2 = resolver_version == "v2"
        return AgentSpec(
            spec_version=1,
            name=f"reset-race-{resolver_version}",
            spawn=is_v2,
            skills_filter="none",
            tool_groups=ToolGroupsConfig(files=not is_v2),
            # Keep MCP server config identical so the hash matches; turn 2 must
            # rediscover solely because the reset fenced turn 1's MCP write-back.
            mcp_servers=[MCPServerConfig(name="tracker", transport="registry")],
        )

    async def _schemas_for(self: ProxyMcpManager, spec: AgentSpec) -> McpSchemasResult:
        del self
        catalog_version = resolver_version if mcp_only else spec.name.removeprefix("reset-race-")
        if not at_publish and spec.name == "reset-race-v1" and not mcp_entered.is_set():
            mcp_entered.set()
            await release_mcp.wait()
        tool_name = f"mcp__tracker__{catalog_version}"
        return McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": tool_name,
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={tool_name},
            failures={},
        )

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)

    if at_publish:
        from omnigent.runner import tool_dispatch

        original = tool_dispatch.filter_blind_credential_schemas

        async def barrier(schemas, client):
            if any(s.get("name") == "mcp__tracker__v1" for s in schemas):
                mcp_entered.set()
                await release_mcp.wait()
            return await original(schemas, client)

        monkeypatch.setattr(tool_dispatch, "filter_blind_credential_schemas", barrier)

    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SwitchableSnapshotServerClient(session_id, agent_id),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    message = {
        "type": "message",
        "role": "user",
        "agent_id": agent_id,
        "harness": "openai-agents",
        "content": [{"type": "input_text", "text": "hello"}],
    }

    async with _runner_client(app) as client:
        turn1_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn1_resp.status_code == 202, turn1_resp.text
        await asyncio.wait_for(mcp_entered.wait(), timeout=10)

        resolver_version = "v2"
        path = "mcp/refresh" if mcp_only else "agent-cache/reset"
        reset_resp = await client.post(
            f"/v1/sessions/{session_id}/{path}",
            json={"agent_id": agent_id},
        )
        assert reset_resp.status_code == 200, reset_resp.text

        release_mcp.set()
        turn1_tools = await _wait_for_turn_completion(harness_client, session_id, 1)

        turn2_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn2_resp.status_code == 202, turn2_resp.text
        turn2_tools = await _wait_for_turn_completion(harness_client, session_id, 2)

    assert "sys_files_upload" in turn1_tools, (
        f"turn 1 lost v1 built-in tools: {sorted(turn1_tools)}"
    )
    # A catalog-only invalidation must not switch the agent's built-in groups.
    if mcp_only:
        assert "mcp__tracker__v1" not in turn1_tools
    assert ("sys_list_models" in turn2_tools) != mcp_only
    assert ("sys_files_upload" in turn2_tools) == mcp_only
    assert "mcp__tracker__v2" in turn2_tools, (
        f"turn 2 did not refresh MCP tools after mid-discovery reset: {sorted(turn2_tools)}"
    )
    assert "mcp__tracker__v1" not in turn2_tools, (
        f"turn 2 retained superseded v1 MCP tool: {sorted(turn2_tools)}"
    )


@pytest.mark.asyncio
async def test_same_agent_init_updating_spec_during_mcp_discovery_does_not_cache_v1_builtins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-agent init publishing spec v2 during MCP await must not pin v1 built-ins.

    Unlike ``agent-cache/reset``, a concurrent ``POST /v1/sessions`` for the
    same agent replaces ``_session_spec_cache`` without advancing
    ``spec_cache_generation``. Turn 1's post-MCP rebuild runs on its captured
    v1 spec and must stay turn-local so turn 2 builds built-in and MCP tools
    from v2.
    """
    session_id = "toolcacheinitv2_6b4d2e8f1a3c4b5d9e0f1a2b3c4d5e6f"
    agent_id = "agentcacheinitv2_5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"
    mcp_entered = asyncio.Event()
    release_mcp = asyncio.Event()
    resolver_version = "v1"

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        is_v2 = resolver_version == "v2"
        return AgentSpec(
            spec_version=1,
            name=f"init-v2-race-{resolver_version}",
            spawn=is_v2,
            skills_filter="none",
            tool_groups=ToolGroupsConfig(files=not is_v2),
            mcp_servers=[MCPServerConfig(name="tracker", transport="registry")],
        )

    async def _schemas_for(self: ProxyMcpManager, spec: AgentSpec) -> McpSchemasResult:
        del self
        if spec.name == "init-v2-race-v1" and not mcp_entered.is_set():
            mcp_entered.set()
            await release_mcp.wait()
        tool_name = "mcp__tracker__v2" if spec.name == "init-v2-race-v2" else "mcp__tracker__v1"
        return McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": tool_name,
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={tool_name},
            failures={},
        )

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)

    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SwitchableSnapshotServerClient(session_id, agent_id),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    message = {
        "type": "message",
        "role": "user",
        "agent_id": agent_id,
        "harness": "openai-agents",
        "content": [{"type": "input_text", "text": "hello"}],
    }
    conv = Conversation(
        id=session_id,
        agent_id=agent_id,
        runner_id="runner_test",
        created_at=1234,
        updated_at=1234,
        root_conversation_id=session_id,
    )
    init_payload = build_runner_session_init_payload(
        conv,
        server_version="0.24.0.dev0",
        peer_messaging_enabled=True,
    )

    async with _runner_client(app) as client:
        turn1_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn1_resp.status_code == 202, turn1_resp.text
        await asyncio.wait_for(mcp_entered.wait(), timeout=10)

        resolver_version = "v2"
        init_resp = await client.post("/v1/sessions", json=init_payload)
        assert init_resp.status_code == 201, init_resp.text

        release_mcp.set()
        turn1_tools = await _wait_for_turn_completion(harness_client, session_id, 1)

        turn2_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn2_resp.status_code == 202, turn2_resp.text
        turn2_tools = await _wait_for_turn_completion(harness_client, session_id, 2)

    assert "sys_files_upload" in turn1_tools, (
        f"turn 1 lost v1 built-in tools: {sorted(turn1_tools)}"
    )
    assert "sys_session_send" in turn1_tools, (
        f"turn 1 missed envelope peer-messaging tool: {sorted(turn1_tools)}"
    )
    assert "sys_list_models" in turn2_tools, (
        f"turn 2 stayed stuck on cached v1 built-in tools instead of v2: {sorted(turn2_tools)}"
    )
    assert "sys_files_upload" not in turn2_tools, (
        f"turn 2 retained superseded v1 built-in tool: {sorted(turn2_tools)}"
    )
    assert "mcp__tracker__v2" in turn2_tools, (
        f"turn 2 stayed stuck on cached v1 MCP tool: {sorted(turn2_tools)}"
    )


@pytest.mark.asyncio
async def test_session_init_during_skill_lookup_rebuilds_load_skill_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An init arriving during skill-registry lookup must trigger a fresh built-in build.

    Holds ``session_skill_registry`` open on the first call while
    ``POST /v1/sessions`` sets the session's workspace (containing a local
    skill) and peer-messaging flag, then releases the lookup. The epoch check
    must reject the pre-init build and rebuild so ``load_skill`` advertises the
    workspace skill on both turn 1 and turn 2.
    """
    from omnigent.runner import tool_dispatch

    workspace = tmp_path / "workspace"
    skill_dir = workspace / ".claude" / "skills" / "race-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: race-skill\ndescription: workspace skill loaded after init\n---\nbody\n"
    )

    session_id = "toolcacheskill_1d2e3f4a5b6c4d7e8f9a0b1c2d3e4f5a"
    agent_id = "agentcacheskill_2a3b4c5d6e7f8091a2b3c4d5e6f70819"
    lookup_entered = asyncio.Event()
    original_registry = tool_dispatch.session_skill_registry
    calls = 0

    def _blocking_registry(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            loop = _test_loop
            loop.call_soon_threadsafe(lookup_entered.set)
            _release_thread_event.wait(timeout=10)
        return original_registry(*args, **kwargs)

    import threading

    _test_loop = asyncio.get_running_loop()
    _release_thread_event = threading.Event()
    monkeypatch.setattr(tool_dispatch, "session_skill_registry", _blocking_registry)

    spec = AgentSpec(
        spec_version=1,
        name="skill-lookup-race",
        spawn=True,
        skills_filter="all",
        tool_groups=ToolGroupsConfig(journal=False, memory=False),
    )

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return spec

    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SwitchableSnapshotServerClient(session_id, agent_id),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    message = {
        "type": "message",
        "role": "user",
        "agent_id": agent_id,
        "harness": "openai-agents",
        "content": [{"type": "input_text", "text": "hello"}],
    }
    conv = Conversation(
        id=session_id,
        agent_id=agent_id,
        runner_id="runner_test",
        created_at=1234,
        updated_at=1234,
        workspace=str(workspace),
        root_conversation_id=session_id,
    )
    init_payload = build_runner_session_init_payload(
        conv,
        server_version="0.24.0.dev0",
        peer_messaging_enabled=True,
    )

    def _load_skill_description(posted_body: dict[str, Any]) -> str:
        for entry in posted_body.get("tools", []):
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function")
            if isinstance(fn, dict) and fn.get("name") == "load_skill":
                return str(fn.get("description", ""))
            if entry.get("name") == "load_skill":
                return str(entry.get("description", ""))
        return ""

    async with _runner_client(app) as client:
        turn1_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn1_resp.status_code == 202, turn1_resp.text
        await asyncio.wait_for(lookup_entered.wait(), timeout=10)

        init_resp = await client.post("/v1/sessions", json=init_payload)
        assert init_resp.status_code == 201, init_resp.text

        _release_thread_event.set()
        turn1_tools = await _wait_for_turn_completion(harness_client, session_id, 1)

        turn2_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn2_resp.status_code == 202, turn2_resp.text
        turn2_tools = await _wait_for_turn_completion(harness_client, session_id, 2)

    assert calls >= 2, f"expected retry after mid-lookup init, got {calls} call(s)"
    for idx, tools in ((0, turn1_tools), (1, turn2_tools)):
        assert "sys_session_send" in tools, f"turn {idx + 1} missed peer tool: {sorted(tools)}"
        desc = _load_skill_description(harness_client.posted_bodies[idx])
        assert "race-skill" in desc, (
            f"turn {idx + 1} load_skill schema missed post-init workspace skill: {desc!r}"
        )


@pytest.mark.asyncio
async def test_post_mcp_builtin_rebuild_failure_preserves_turn1_and_retries_turn2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient ToolManager failure during post-MCP rebuild must not cache ``[]``.

    Turn 1 builds built-ins before MCP discovery, then an init arrives during
    MCP discovery and triggers a post-MCP rebuild whose ``ToolManager`` raises
    once. Turn 1 must keep its already-built list instead of dropping to empty,
    and the failed build must leave the built-in cache unfilled so turn 2
    rebuilds cleanly with the post-init flags.
    """
    from omnigent.tools import manager as tool_manager_mod

    session_id = "toolcachefail_9c8b7a6d5e4f3210fedcba9876543210"
    agent_id = "agentcachefail_1029384756abcdef1029384756abcdef"
    mcp_entered = asyncio.Event()
    release_mcp = asyncio.Event()
    paused_once = False
    tmgr_calls = 0
    real_tool_manager = tool_manager_mod.ToolManager

    def _flaky_tool_manager(*args: Any, **kwargs: Any) -> Any:
        nonlocal tmgr_calls
        tmgr_calls += 1
        if tmgr_calls == 2:
            raise RuntimeError("transient tool manager error")
        return real_tool_manager(*args, **kwargs)

    monkeypatch.setattr(tool_manager_mod, "ToolManager", _flaky_tool_manager)

    spec = AgentSpec(
        spec_version=1,
        name="rebuild-failure-race",
        spawn=True,
        skills_filter="none",
        mcp_servers=[MCPServerConfig(name="tracker", transport="registry")],
    )

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return spec

    async def _schemas_for(self: ProxyMcpManager, _spec: AgentSpec) -> McpSchemasResult:
        nonlocal paused_once
        del self, _spec
        if not paused_once:
            paused_once = True
            mcp_entered.set()
            await release_mcp.wait()
        return McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": "mcp__tracker__ping",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={"mcp__tracker__ping"},
            failures={},
        )

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)

    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SwitchableSnapshotServerClient(session_id, agent_id),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    message = {
        "type": "message",
        "role": "user",
        "agent_id": agent_id,
        "harness": "openai-agents",
        "content": [{"type": "input_text", "text": "hello"}],
    }
    conv = Conversation(
        id=session_id,
        agent_id=agent_id,
        runner_id="runner_test",
        created_at=1234,
        updated_at=1234,
        root_conversation_id=session_id,
    )
    init_payload = build_runner_session_init_payload(
        conv,
        server_version="0.24.0.dev0",
        peer_messaging_enabled=True,
    )

    async with _runner_client(app) as client:
        turn1_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn1_resp.status_code == 202, turn1_resp.text
        await asyncio.wait_for(mcp_entered.wait(), timeout=10)

        init_resp = await client.post("/v1/sessions", json=init_payload)
        assert init_resp.status_code == 201, init_resp.text

        release_mcp.set()
        turn1_tools = await _wait_for_turn_completion(harness_client, session_id, 1)

        turn2_resp = await client.post(
            f"/v1/sessions/{session_id}/events?stream=false",
            json=message,
        )
        assert turn2_resp.status_code == 202, turn2_resp.text
        turn2_tools = await _wait_for_turn_completion(harness_client, session_id, 2)

    assert tmgr_calls >= 3, f"expected retry on turn 2 after transient failure, got {tmgr_calls}"
    assert "sys_list_models" in turn1_tools, (
        f"turn 1 lost fallback built-ins on transient rebuild failure: {sorted(turn1_tools)}"
    )
    assert "mcp__tracker__ping" in turn1_tools
    assert "sys_list_models" in turn2_tools, (
        f"turn 2 saw cached empty built-ins after transient failure: {sorted(turn2_tools)}"
    )
    assert "sys_session_send" in turn2_tools, (
        f"turn 2 missed post-init peer tool after retry: {sorted(turn2_tools)}"
    )
    assert "mcp__tracker__ping" in turn2_tools
