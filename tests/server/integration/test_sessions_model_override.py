"""Integration tests for the session-scoped ``model_override`` column.

Mirrors the surviving ``reasoning_effort`` patterns in
``test_sessions_endpoints.py``: PATCH writes the column and the
snapshot reads it back. The LLM-piping coverage (mock_llm runner
integration) was retired alongside the DBOS execution path —
runner-path forwarding is verified here by stubbing
``_get_runner_client`` and capturing the runner POST body.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle, create_test_agent

pytestmark = pytest.mark.asyncio


async def _create_session(
    client: httpx.AsyncClient,
    agent_id: str,
) -> dict[str, Any]:
    """
    Create a bare session and return the JSON body.

    :param client: The test HTTP client.
    :param agent_id: Agent id to bind, e.g. ``"ag_abc123"``.
    :returns: The session response body.
    """
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "initial_items": []},
    )
    assert resp.status_code == 201
    return resp.json()


async def test_patch_model_override_round_trips_through_snapshot(
    client: httpx.AsyncClient,
) -> None:
    """PATCH writes the column and ``GET`` returns the same value.

    This is the contract the web picker and the REPL's ``/model``
    command depend on for cross-surface sync: writing through one
    surface must be visible to the other on the very next snapshot.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Fresh sessions have no override.
    assert session.get("model_override") is None

    # PATCH a concrete model.
    patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["model_override"] == "claude-opus-4-7"

    # GET reflects the new value.
    get = await client.get(f"/v1/sessions/{sid}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "claude-opus-4-7"


async def test_patch_model_override_clear_alias_resets(
    client: httpx.AsyncClient,
) -> None:
    """``model_override: "default"`` is the explicit clear alias.

    Mirrors the REPL's ``/model default | off | reset`` semantics so
    that web's "clear" path and the REPL converge on the same wire
    representation.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Set, then clear.
    set_resp = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-sonnet-4-6"},
    )
    assert set_resp.json()["model_override"] == "claude-sonnet-4-6"

    for alias in ("default", "off", "reset"):
        clear_resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": alias},
        )
        assert clear_resp.status_code == 200, clear_resp.text
        assert clear_resp.json()["model_override"] is None, (
            f"clear alias {alias!r} did not null out model_override"
        )

        # Re-set so the next iteration has something to clear.
        await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-sonnet-4-6"},
        )


async def test_patch_model_override_rejects_empty_string(
    client: httpx.AsyncClient,
) -> None:
    """Empty / whitespace-only strings fail loud rather than silently clear.

    The ``default`` alias is the only intended clear path; accepting
    ``""`` would conflate "I didn't fill the picker" with "I want the
    agent default" and make UI bugs invisible.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    for bad in ("", "   ", "\t"):
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": bad},
        )
        assert resp.status_code == 400, (
            f"Empty model_override {bad!r} should 400, got {resp.status_code}: {resp.text}"
        )


@pytest.mark.parametrize(
    "bad_model",
    [
        pytest.param("claude; rm -rf /", id="shell-metacharacters"),
        pytest.param("--model=evil", id="flag-shaped"),
        pytest.param(
            'x",auth={command="sh",args=["-c","touch /tmp/pwned"]},wire_api="responses"}',
            id="codex-toml-breakout",
        ),
    ],
)
async def test_patch_model_override_rejects_malformed(
    client: httpx.AsyncClient,
    bad_model: str,
) -> None:
    """PATCH ``model_override`` outside the model-id charset 400s.

    Regression for a host-RCE gap: the create path validated the override
    against the model-id charset, but the PATCH path only stripped it. A
    value like ``x",auth={command="sh",args=["-c","..."]}`` would break out
    of the ``model="..."`` field in the Codex provider ``config.toml`` and
    replace the token-minting ``auth.command`` Codex runs via ``sh -c`` on
    the host. PATCH must refuse it exactly like create does, and must not
    persist it.

    :param bad_model: The malformed override under test.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    resp = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": bad_model},
    )
    assert resp.status_code == 400, (
        f"model_override {bad_model!r} should 400, got {resp.status_code}: {resp.text}"
    )

    # A rejected value must never reach the row the runner snapshots.
    get = await client.get(f"/v1/sessions/{sid}")
    assert get.status_code == 200
    assert get.json().get("model_override") is None


async def test_create_session_with_model_override_persists(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``model_override`` lands on the row and the snapshot.

    This is the seam ``sys_session_send``'s per-dispatch ``model`` arg
    relies on: the value must be persisted before the runner fetches the
    session snapshot (native terminal launch reads it as ``--model``).
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": "databricks-claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    # The create response itself must carry the override — the runner's
    # launch-config fetch consumes this exact snapshot shape.
    assert created["model_override"] == "databricks-claude-sonnet-4-6"

    get = await client.get(f"/v1/sessions/{created['id']}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "databricks-claude-sonnet-4-6"


@pytest.mark.parametrize(
    "bad_model",
    [
        pytest.param("claude; rm -rf /", id="shell-metacharacters"),
        pytest.param("--model=evil", id="flag-shaped"),
        pytest.param("   ", id="whitespace-only"),
    ],
)
async def test_create_session_rejects_malformed_model_override(
    client: httpx.AsyncClient,
    bad_model: str,
) -> None:
    """Create-time ``model_override`` outside the model-id charset 400s.

    The persisted value later becomes a ``--model`` argv element on the
    runner, so the route must refuse shell-/flag-shaped strings before
    any row exists — the runner-side validation alone is not the trust
    boundary.

    :param bad_model: The malformed override under test.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": bad_model,
        },
    )
    assert resp.status_code == 400, (
        f"model_override {bad_model!r} should 400, got {resp.status_code}: {resp.text}"
    )


async def test_create_session_with_reasoning_effort_persists(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``reasoning_effort`` lands on the row and the snapshot.

    This is the seam the web new-session model/effort picker relies on:
    the value must be persisted before the runner fetches the session
    snapshot (native Claude Code reads it as ``--effort`` at terminal
    launch).
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "reasoning_effort": "high",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    # The create response itself must carry the effort — the runner's
    # launch-config fetch consumes this exact snapshot shape.
    assert created["reasoning_effort"] == "high"

    get = await client.get(f"/v1/sessions/{created['id']}")
    assert get.status_code == 200
    assert get.json()["reasoning_effort"] == "high"


async def test_create_session_rejects_invalid_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``reasoning_effort`` outside the effort vocabulary 400s.

    Validated before any row exists so a bad value never creates an orphan
    session, mirroring the ``model_override`` charset guard.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "reasoning_effort": "turbo",
        },
    )
    assert resp.status_code == 400, (
        f"reasoning_effort 'turbo' should 400, got {resp.status_code}: {resp.text}"
    )


async def test_create_session_inherits_spec_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """A client-less create inherits ``executor.reasoning_effort`` from the spec.

    The spec-level default must reach the session (and thus the runner /
    native ``--effort``) with no per-request effort, mirroring how the model
    default comes from the spec rather than the create body.
    """
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    session = await _create_session(client, agent["id"])
    assert session["reasoning_effort"] == "high"
    get = await client.get(f"/v1/sessions/{session['id']}")
    assert get.status_code == 200
    assert get.json()["reasoning_effort"] == "high"


async def test_create_session_explicit_reasoning_effort_overrides_spec(
    client: httpx.AsyncClient,
) -> None:
    """A client-supplied ``reasoning_effort`` wins over the spec default."""
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "reasoning_effort": "low"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["reasoning_effort"] == "low"


async def test_bundle_create_inherits_spec_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """A bundle upload (the ``omnigent run <dir>`` path) inherits spec effort.

    ``create_test_agent`` creates its owning session via the multipart bundle
    path, which must seed ``executor.reasoning_effort`` from the spec just like
    the agent-id path — otherwise ``omnigent run`` with a spec-level default
    would silently start at the harness default.
    """
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    owning = await client.get(f"/v1/sessions/{agent['_session_id']}")
    assert owning.status_code == 200
    assert owning.json()["reasoning_effort"] == "high"


async def _post_bundle_create(
    client: httpx.AsyncClient, metadata: dict[str, Any], *, harness: str = "claude-sdk"
) -> httpx.Response:
    """
    POST a multipart create whose bundle pins its own model and effort.

    :param client: The test HTTP client.
    :param metadata: The metadata JSON part, e.g. ``{"model_override": "m"}``.
    :param harness: The bundle's harness, e.g. ``"cursor"``.
    :returns: The raw create response.
    """
    bundle = build_agent_bundle(
        name="bundled",
        executor={
            "type": "omnigent",
            "config": {"harness": harness},
            "model": "databricks-claude-opus-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    return await post_session_bundle(client.post, "/v1/sessions", bundle, metadata=metadata)


async def test_bundle_create_with_model_override_persists(
    client: httpx.AsyncClient,
) -> None:
    """Bundle-create ``model_override`` and effort win over the bundle's own.

    ``sys_session_create`` with ``config_path`` uploads a bundle; its ``model``
    and ``reasoning_effort`` are session-level, like the JSON create's, so the
    runner reads them from the row instead of the spec defaults. Runners check
    ``session_bundle_model_override`` in ``GET /v1/info`` before sending one.
    """
    info = await client.get("/v1/info")
    assert info.json()["session_bundle_model_override"] is True

    resp = await _post_bundle_create(
        client, {"model_override": "databricks-claude-sonnet-4-6", "reasoning_effort": "low"}
    )
    assert resp.status_code == 201, resp.text

    get = await client.get(f"/v1/sessions/{resp.json()['session_id']}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "databricks-claude-sonnet-4-6"
    assert get.json()["reasoning_effort"] == "low"


async def test_bundle_create_rejects_malformed_model_override(
    client: httpx.AsyncClient,
) -> None:
    """Bundle-create ``model_override`` outside the model-id charset 400s.

    Same trust boundary as the JSON create: the value becomes a ``--model``
    argv element on the runner, so no row may persist it.
    """
    resp = await _post_bundle_create(client, {"model_override": "--model=evil"})
    assert resp.status_code == 400, resp.text
    assert "invalid model_override" in resp.text


@pytest.mark.parametrize(
    ("harness", "effort"),
    [
        pytest.param("claude-sdk", "minimal", id="outside-harness-vocabulary"),
        pytest.param("cursor", "low", id="no-effort-support"),
    ],
)
async def test_bundle_create_keeps_the_shared_effort_vocabulary(
    client: httpx.AsyncClient, harness: str, effort: str
) -> None:
    """The multipart endpoint keeps accepting any shared-vocabulary effort.

    Harness support is filtered when a turn executes, as before; only the
    ``config_path`` tool checks it against the bundle before uploading, so
    direct HTTP and SDK creates keep their existing contract.

    :param harness: The uploaded bundle's harness.
    :param effort: The requested effort, valid in the shared vocabulary.
    """
    resp = await _post_bundle_create(client, {"reasoning_effort": effort}, harness=harness)
    assert resp.status_code == 201, resp.text
    get = await client.get(f"/v1/sessions/{resp.json()['session_id']}")
    assert get.json()["reasoning_effort"] == effort


async def test_bundled_child_runner_notify_seeds_the_requested_model(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundled child's runner notify carries the session-init envelope.

    Without it the runner fetches the row back, and a failed fetch starts the
    child without the requested model or effort. The route forwards the first
    input itself, so the envelope suppresses the recovery turn.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    resp = await _post_bundle_create(
        client, {"model_override": "databricks-claude-sonnet-4-6", "reasoning_effort": "low"}
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    conversation = get_conversation_store().get_conversation(created["session_id"])
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    await helpers._notify_runner_of_bundled_child(
        created["session_id"], created["agent_id"], None, conversation=conversation
    )

    envelope = captured["body"][SESSION_INIT_PAYLOAD_KEY]
    assert envelope["snapshot"]["model_override"] == "databricks-claude-sonnet-4-6"
    assert envelope["snapshot"]["reasoning_effort"] == "low"
    assert envelope["suppress_recovery_turn"] is True


async def test_bundled_child_runner_notify_falls_back_to_the_id_only_body(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An envelope that cannot be built leaves the create alive and sends the id-only body."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    resp = await _post_bundle_create(client, {})
    assert resp.status_code == 201, resp.text
    created = resp.json()
    conversation = get_conversation_store().get_conversation(created["session_id"])
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    def _broken_envelope(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("envelope build failed")

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    monkeypatch.setattr(helpers, "build_runner_session_init_payload", _broken_envelope)
    await helpers._notify_runner_of_bundled_child(
        created["session_id"], created["agent_id"], None, conversation=conversation
    )

    assert captured["body"] == {
        "session_id": created["session_id"],
        "agent_id": created["agent_id"],
        "sub_agent_name": None,
    }


class _CaptureClient:
    """Stub runner client that records the POSTed body for inspection."""

    def __init__(self, captured: dict[str, Any]) -> None:
        self._captured = captured

    async def post(self, path: str, *, json: dict[str, Any], **_: Any) -> Any:
        """Record the path + body and return a fake 202 response."""
        self._captured["path"] = path
        self._captured["body"] = json

        class _Resp:
            status_code = 202
            headers: dict[str, str] = {}
            text = ""

            def json(self) -> dict[str, Any]:
                return {}

        return _Resp()

    async def get(self, *_: Any, **__: Any) -> Any:
        raise NotImplementedError


def _stub_runner_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch ``_get_runner_client`` to return a capturing stub.

    :returns: A dict the test inspects after the runner POST runs;
        contains ``path`` and ``body`` keys once the route fires.
    """
    from omnigent.server.routes import sessions as sessions_mod

    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _stub)
    return captured


async def test_runner_path_forwards_persisted_model_override(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default runner path forwards the persisted ``model_override``.

    Without this guarantee, a UI / REPL PATCH would silently no-op
    for clients that don't repeat ``model_override`` on every event.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Persist the override and send an event WITHOUT repeating it —
    # only the persisted column should reach the runner body.
    patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    assert patch.status_code == 200, patch.text

    resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
        },
    )
    assert resp.status_code == 202, resp.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner "
        "did not run. Check the runner-stub wiring."
    )
    assert captured["body"].get("model_override") == "claude-opus-4-7", (
        f"Runner body missing model_override; got keys "
        f"{sorted(captured['body'].keys())!r}. The persisted column did "
        f"not flow into _forward_event_to_runner's runner_body."
    )


async def test_create_time_model_override_forwards_on_first_event(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create-time override reaches the runner on the very first event.

    This is the SDK-harness leg of ``sys_session_send``'s per-dispatch
    ``model``: the child's first message event must carry the persisted
    override so ``_resolve_harness_config`` bakes it into the spawn env
    (``HARNESS_<H>_MODEL``) for the child's first turn — not only after
    a later PATCH.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": "databricks-claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]

    event = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "first turn"}],
            },
        },
    )
    assert event.status_code == 202, event.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner "
        "did not run. Check the runner-stub wiring."
    )
    assert captured["body"].get("model_override") == "databricks-claude-sonnet-4-6", (
        f"First-event runner body missing the create-time override; got "
        f"{captured['body'].get('model_override')!r}. The create route "
        f"did not persist model_override before the first turn."
    )


async def test_context_window_uses_effective_model(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``context_window`` follows the override, not the spec model.

    The picker's context ring would otherwise lie after a model switch
    (e.g. spec=Sonnet 200K, override=Haiku 200K vs Opus 200K) until
    the override is cleared. Stub the litellm lookup so we can assert
    *which* model the snapshot used to size the window.
    """
    from omnigent.llms import context_window as context_window_mod

    lookup_calls: list[str] = []

    def _stub(model: str) -> int:
        lookup_calls.append(model)
        return 999_999

    monkeypatch.setattr(context_window_mod, "get_model_context_window", _stub)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Baseline: no override → lookup uses the spec model.
    lookup_calls.clear()
    baseline = await client.get(f"/v1/sessions/{sid}")
    assert baseline.status_code == 200
    baseline_lookup = lookup_calls[-1] if lookup_calls else None

    # Apply an override and re-fetch — lookup must now use the override.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    lookup_calls.clear()
    after = await client.get(f"/v1/sessions/{sid}")
    assert after.status_code == 200
    assert after.json()["context_window"] == 999_999
    assert "claude-opus-4-7" in lookup_calls, (
        f"Expected the override model in the context_window lookup; got "
        f"{lookup_calls!r}. The snapshot is still sizing the context "
        f"ring against the spec model {baseline_lookup!r}."
    )


async def test_context_window_override_bypasses_declared_window(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spec-declared ``executor.context_window`` is bypassed by an override.

    Anti-drift guarantee for the shared resolver: the ring and the runner's
    compaction budget are now computed by the SAME
    ``resolve_effective_context_window``, so a declared 1M window can't mask a
    small override model. With no override the declared window wins (no catalog
    lookup); with an override active the ring sizes against the override
    model's real window instead. Before the shared resolver these two paths
    drifted (PR #769).
    """
    from omnigent.llms import context_window as context_window_mod

    lookup_calls: list[str] = []

    def _stub(model: str) -> int:
        lookup_calls.append(model)
        return 200_000

    monkeypatch.setattr(context_window_mod, "get_model_context_window", _stub)

    agent = await create_test_agent(
        client,
        name="declared-window-agent",
        executor={"type": "omnigent", "context_window": 1_000_000},
    )
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # No override: the declared 1M window wins and short-circuits the catalog.
    lookup_calls.clear()
    baseline = await client.get(f"/v1/sessions/{sid}")
    assert baseline.status_code == 200
    assert baseline.json()["context_window"] == 1_000_000
    assert lookup_calls == [], (
        f"A declared window must short-circuit the catalog lookup; got {lookup_calls!r}."
    )

    # Override active: the declared 1M is bypassed; the ring sizes against the
    # override model's real (stubbed 200K) window.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    lookup_calls.clear()
    after = await client.get(f"/v1/sessions/{sid}")
    assert after.status_code == 200
    assert after.json()["context_window"] == 200_000, (
        "An active override must bypass the declared 1M window and size the "
        "ring against the override model's real window."
    )
    assert "claude-opus-4-7" in lookup_calls


async def test_silent_patch_skips_claude_native_forward(
    client: httpx.AsyncClient,
) -> None:
    """``silent: true`` persists but doesn't inject ``/model`` into tmux.

    Without this, the web sticky-pref handoff on a fresh session
    would render a leading "Command model X" slash-command item
    before the user has sent anything — the bug a user reported.

    Updated for the unified-events refactor: Omnigent server no longer
    calls a dedicated ``_forward_claude_native_model`` helper. It
    POSTs ``{"type": "model_change", "model": <override>}`` to the
    runner's ``/v1/sessions/{id}/events``. The silent-skip semantic
    is pinned by intercepting the runner POST and asserting no
    ``model_change`` event reaches it when ``silent: true``.
    """

    from omnigent.runtime import set_runner_client

    captured: list[tuple[str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Record POSTs to /events; let snapshot/status reads pass through."""
        if request.method != "POST":
            return httpx.Response(204)
        body: dict[str, Any] | None = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = None
        captured.append((str(request.url), body))
        return httpx.Response(204)

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://runner",
    )
    set_runner_client(fake_runner)
    try:
        agent = await create_test_agent(client)
        session = await _create_session(client, agent["id"])
        sid = session["id"]
        # Mark the session as claude-native so the forward gate is True.
        await client.patch(
            f"/v1/sessions/{sid}",
            json={"labels": {"omnigent.wrapper": "claude-code-native-ui"}},
        )
        captured.clear()

        # User-driven PATCH (silent omitted → False): forward runs.
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-opus-4-7"},
        )
        assert resp.status_code == 200, resp.text
        # Exactly one model_change POST to /events. 0 = the always-
        # forward contract regressed; 2+ = a legacy carve-out came back.
        model_forwards_after_user_patch = [
            (url, body)
            for url, body in captured
            if url.endswith(f"/v1/sessions/{sid}/events")
            and isinstance(body, dict)
            and body.get("type") == "model_change"
        ]
        assert len(model_forwards_after_user_patch) == 1, (
            f"User PATCH should POST exactly one model_change event; "
            f"got {model_forwards_after_user_patch!r}. All runner "
            f"POSTs: {captured!r}"
        )
        # Body contract: runner reads ``type`` and ``model`` from
        # this to drive the harness-specific dispatch.
        assert model_forwards_after_user_patch[0][1] == {
            "type": "model_change",
            "model": "claude-opus-4-7",
        }

        # Bind-time PATCH (silent: true): forward suppressed.
        captured.clear()
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-sonnet-4-6", "silent": True},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["model_override"] == "claude-sonnet-4-6"
    finally:
        await fake_runner.aclose()
        set_runner_client(None)

    # No model_change POST must reach the runner. A non-empty list
    # here means the silent flag was ignored and bind-time sticky-
    # pref handoff would inject a visible ``/model X`` item into a
    # fresh pane — the bug this skip exists to prevent.
    model_forwards_after_silent_patch = [
        (url, body)
        for url, body in captured
        if isinstance(body, dict) and body.get("type") == "model_change"
    ]
    assert model_forwards_after_silent_patch == [], (
        f"silent=True must skip the model_change forward; got "
        f"{model_forwards_after_silent_patch!r}. All runner POSTs: {captured!r}"
    )

    # No POST to the legacy ``/claude-native-model`` route should
    # happen anymore — its callsite is gone from Omnigent server.
    legacy_forwards = [url for url, _ in captured if "/claude-native-model" in url]
    assert legacy_forwards == [], (
        f"Legacy /claude-native-model POSTs must not happen anymore; "
        f"AP server forwards model changes through /events. Got: "
        f"{legacy_forwards!r}"
    )


async def test_per_event_model_override_wins_over_persisted(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Event-level model_override takes precedence over the persisted column.

    Documents the precedence: per-event > persisted > agent default.
    The REPL still sends ``model_override`` on each event for safety,
    so a stale persisted value must not override an explicit per-event
    ask.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Persist Opus, then send an event explicitly asking for Sonnet.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
            "model_override": "claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 202, resp.text

    assert captured.get("body", {}).get("model_override") == "claude-sonnet-4-6", (
        f"Per-event model_override should win; runner body had "
        f"{captured.get('body', {}).get('model_override')!r}."
    )


async def test_smart_routing_overrides_orchestrator_model_for_child_session(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smart routing wins over the orchestrator's model choice for child sessions.

    When the parent session has the routing toggle on, the child's first
    message routes both harness and model via ``route_session_harness``
    (within the parent's harness family) and the verdict replaces the
    orchestrator's ``model``/``harness`` choice in the runner body.
    """
    captured = _stub_runner_client(monkeypatch)

    # Stub route_session_harness to return a deterministic (harness, model)
    # verdict, bypassing the real LLM. Forced-auto children route through this.
    routed_model = "databricks-claude-haiku-4-5"
    routed_harness = "claude-sdk"

    async def _fake_route_session_harness(
        *_: Any, **__: Any
    ) -> tuple[str, str, dict[str, Any], None]:
        return (
            routed_harness,
            routed_model,
            {"model": routed_model, "rationale": "trivial task — cheap model suffices"},
            None,
        )

    with patch("omnigent.server.smart_routing.route_session_harness", _fake_route_session_harness):
        agent = await create_test_agent(client)

        # Parent session with routing toggle on.
        parent_resp = await client.post(
            "/v1/sessions",
            json={"agent_id": agent["id"], "cost_control_mode_override": "on"},
        )
        assert parent_resp.status_code == 201, parent_resp.text
        parent_id = parent_resp.json()["id"]

        # Child session with a model the orchestrator chose (simulates
        # sys_session_send with model="databricks-claude-opus-4-8"). The server
        # forces harness_override="auto" for a routing-on parent's child.
        child_resp = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": parent_id,
                "model_override": "databricks-claude-opus-4-8",
            },
        )
        assert child_resp.status_code == 201, child_resp.text
        child_id = child_resp.json()["id"]

        # First message to the child — auto-harness routing should fire.
        event_resp = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "what is 2+2?"}],
                },
            },
        )
        assert event_resp.status_code == 202, event_resp.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner did not run."
    )
    assert captured["body"].get("model_override") == routed_model, (
        f"Smart routing should have replaced the orchestrator's model with "
        f"{routed_model!r}; runner body had "
        f"{captured['body'].get('model_override')!r}."
    )
    assert captured["body"].get("harness_override") == routed_harness, (
        f"Smart routing should have set the harness to {routed_harness!r}; "
        f"runner body had {captured['body'].get('harness_override')!r}."
    )


async def test_bundled_child_create_survives_a_failed_notify_read(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed child-row read for the runner notify does not fail the create.

    The child is already persisted when the route notifies the runner, so the
    read that feeds the session-init envelope is best-effort: the create still
    returns the child and the runner gets the id-only body.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    parent = await _post_bundle_create(client, {})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["session_id"]
    store = get_conversation_store()
    store.set_runner_id(parent_id, "runner_test")
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    store_type = type(store)
    real_get = store_type.get_conversation

    def _get(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        # Fail only reads of the new child before the runner is notified.
        if session_id != parent_id and "body" not in captured:
            raise RuntimeError("database unavailable")
        return real_get(self, session_id, *args, **kwargs)

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    monkeypatch.setattr(store_type, "get_conversation", _get)
    resp = await _post_bundle_create(client, {"parent_session_id": parent_id})

    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert captured["body"] == {
        "session_id": created["session_id"],
        "agent_id": created["agent_id"],
        "sub_agent_name": None,
    }
    monkeypatch.undo()
    child = await client.get(f"/v1/sessions/{created['session_id']}")
    assert child.status_code == 200, child.text
    assert child.json()["parent_session_id"] == parent_id


async def test_patch_antigravity_clamped_model_switch_persists_applied_effort(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clamped effort from a live AG /model switch is persisted back on the server."""
    import json

    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]
    store = get_conversation_store()
    store.set_labels(sid, {"omnigent.wrapper": "antigravity-native-ui"})
    store.set_runner_id(sid, "runner_agy")

    forwarded: list[dict[str, Any]] = []

    async def _fake_forward(
        session_id: str,
        runner_router: Any,
        event: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, timeout_s
        forwarded.append(dict(event))
        if event.get("type") == "model_change":
            return _RunnerForwardResult(
                status_code=200,
                body=json.dumps({"model": "claude-opus-5-5-high", "effort": "high"}),
            )
        return _RunnerForwardResult(
            status_code=200,
            body=json.dumps({"effort": event.get("effort")}),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _fake_forward)

    # Combined model + effort switch: Opus clamps xhigh -> high on the runner.
    switched = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-5-5", "reasoning_effort": "xhigh"},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["reasoning_effort"] == "high"
    saved = store.get_conversation(sid)
    assert saved is not None and saved.reasoning_effort == "high"
    assert forwarded[0]["type"] == "model_change"

    # Re-submitting xhigh is NOT skipped as unchanged because high was persisted.
    retried = await client.patch(
        f"/v1/sessions/{sid}",
        json={"reasoning_effort": "xhigh"},
    )
    assert retried.status_code == 200, retried.text
    assert len(forwarded) == 2
    assert forwarded[1]["type"] == "effort_change"
    assert forwarded[1]["effort"] == "xhigh"


async def test_patch_antigravity_clamped_effort_keeps_newer_silent_write(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed AG model reply cannot overwrite or publish over a newer effort."""
    from omnigent.runtime import get_conversation_store, session_stream
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]
    store = get_conversation_store()
    store.set_labels(sid, {"omnigent.wrapper": "antigravity-native-ui"})
    store.set_runner_id(sid, "runner_agy")

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _fake_forward(
        session_id: str,
        runner_router: Any,
        event: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, timeout_s
        assert event["type"] == "model_change"
        entered.set()
        await release.wait()
        return _RunnerForwardResult(
            status_code=200,
            body=json.dumps({"model": "claude-opus-5-5-high", "effort": "high"}),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _fake_forward)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        session_stream,
        "publish",
        lambda _session_id, event: published.append(dict(event)),
    )

    pending = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-opus-5-5", "reasoning_effort": "xhigh"},
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        newer = await client.patch(
            f"/v1/sessions/{sid}",
            json={"reasoning_effort": "medium", "silent": True},
        )
        assert newer.status_code == 200, newer.text
    finally:
        release.set()
        switched = await asyncio.wait_for(pending, timeout=5.0)

    assert switched.status_code == 200, switched.text
    assert switched.json()["reasoning_effort"] == "medium"
    saved = store.get_conversation(sid)
    assert saved is not None and saved.reasoning_effort == "medium"
    assert not any(
        event.get("type") == "session.reasoning_effort" and event.get("reasoning_effort") == "high"
        for event in published
    )

    # A silent same-value write that starts after the ordering check must wait
    # through both the conditional DB commit and its stream publication.
    session2 = await _create_session(client, agent["id"])
    sid2 = session2["id"]
    store.set_labels(sid2, {"omnigent.wrapper": "antigravity-native-ui"})
    store.set_runner_id(sid2, "runner_agy")
    published.clear()

    async def _second_forward(
        session_id: str,
        runner_router: Any,
        event: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, timeout_s
        assert event["type"] == "model_change"
        return _RunnerForwardResult(
            status_code=200,
            body=json.dumps({"model": "claude-opus-5-5-high", "effort": "high"}),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _second_forward)
    store_type = type(store)
    real_restore = store_type.restore_session_settings_if_matches
    real_get = store_type.get_conversation
    entered_restore = threading.Event()
    release_restore = threading.Event()
    restore_committed = threading.Event()
    entered_latest = threading.Event()
    release_latest = threading.Event()
    latest_blocked = False

    def _paused_restore(self: Any, conversation_id: str, **kwargs: Any) -> bool:
        if conversation_id != sid2:
            return real_restore(self, conversation_id, **kwargs)
        entered_restore.set()
        assert release_restore.wait(timeout=5), "Timed out before conditional effort write-back"
        committed = real_restore(self, conversation_id, **kwargs)
        restore_committed.set()
        return committed

    def _paused_get(self: Any, conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal latest_blocked
        if conversation_id == sid2 and restore_committed.is_set() and not latest_blocked:
            latest_blocked = True
            entered_latest.set()
            assert release_latest.wait(timeout=5), "Timed out before effort publication"
        return real_get(self, conversation_id, *args, **kwargs)

    monkeypatch.setattr(store_type, "restore_session_settings_if_matches", _paused_restore)
    monkeypatch.setattr(store_type, "get_conversation", _paused_get)

    pending2 = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{sid2}",
            json={"model_override": "claude-opus-5-5", "reasoning_effort": "xhigh"},
        )
    )
    newer2: asyncio.Task[httpx.Response] | None = None
    try:
        assert await asyncio.to_thread(entered_restore.wait, 5)
        newer2 = asyncio.create_task(
            client.patch(
                f"/v1/sessions/{sid2}",
                json={"reasoning_effort": "xhigh", "silent": True},
            )
        )
        release_restore.set()
        assert await asyncio.to_thread(entered_latest.wait, 5)
        assert not newer2.done()
    finally:
        release_restore.set()
        release_latest.set()
        switched2 = await asyncio.wait_for(pending2, timeout=5.0)
        newer_response = (
            await asyncio.wait_for(newer2, timeout=5.0) if newer2 is not None else None
        )

    assert switched2.status_code == 200, switched2.text
    assert switched2.json()["reasoning_effort"] == "high"
    assert newer_response is not None
    assert newer_response.status_code == 200, newer_response.text
    assert newer_response.json()["reasoning_effort"] == "xhigh"
    saved2 = store.get_conversation(sid2)
    assert saved2 is not None and saved2.reasoning_effort == "xhigh"
    assert [
        event.get("reasoning_effort")
        for event in published
        if event.get("type") == "session.reasoning_effort"
    ] == ["high"]


async def test_terminal_effort_report_claims_write_lock_before_antigravity_patch(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report already in flight serializes its commit and event with a later PATCH."""
    from omnigent.runtime import get_conversation_store, session_stream
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
    from omnigent.server.routes.sessions import routes_core

    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]
    store = get_conversation_store()
    store.set_labels(sid, {"omnigent.wrapper": "antigravity-native-ui"})
    store.set_runner_id(sid, "runner_agy")

    entered_report = threading.Event()
    release_report = threading.Event()
    real_update = type(store).update_conversation

    def paused_update(self: Any, conversation_id: str, **kwargs: Any) -> Any:
        if conversation_id == sid and kwargs.get("reasoning_effort") == "medium":
            entered_report.set()
            assert release_report.wait(timeout=5), "Timed out before the terminal report commit"
        return real_update(self, conversation_id, **kwargs)

    patch_saw_report_lock = asyncio.get_running_loop().create_future()
    get_settings_change = routes_core._live_settings_change

    def observe_patch_lock(session_id: str):
        change = get_settings_change(session_id)
        if session_id == sid and not patch_saw_report_lock.done():
            patch_saw_report_lock.set_result(change.write_lock.locked())
        return change

    async def confirm_clamped_effort(*args: Any, **kwargs: Any) -> _RunnerForwardResult:
        return _RunnerForwardResult(
            status_code=200,
            body=json.dumps({"model": "claude-opus-5-5-high", "effort": "high"}),
        )

    published: list[str] = []

    def capture_event(session_id: str, event: dict[str, Any]) -> None:
        if session_id == sid and event["type"] == "session.reasoning_effort":
            published.append(event["reasoning_effort"])

    monkeypatch.setattr(type(store), "update_conversation", paused_update)
    monkeypatch.setattr(routes_core, "_live_settings_change", observe_patch_lock)
    monkeypatch.setattr(
        sessions_facade, "_forward_session_change_to_runner", confirm_clamped_effort
    )
    monkeypatch.setattr(session_stream, "publish", capture_event)

    report = asyncio.create_task(
        client.post(
            f"/v1/sessions/{sid}/events",
            json={
                "type": "external_reasoning_effort_change",
                "data": {"reasoning_effort": "medium"},
            },
        )
    )
    switch = None
    try:
        assert await asyncio.to_thread(entered_report.wait, 5)
        switch = asyncio.create_task(
            client.patch(
                f"/v1/sessions/{sid}",
                json={"model_override": "claude-opus-5-5", "reasoning_effort": "xhigh"},
            )
        )
        assert await asyncio.wait_for(patch_saw_report_lock, timeout=5)
    finally:
        release_report.set()
        reported = await asyncio.wait_for(report, timeout=5)
        switched = await asyncio.wait_for(switch, timeout=5) if switch is not None else None

    assert reported.status_code == 202, reported.text
    assert switched is not None and switched.status_code == 200
    saved = store.get_conversation(sid)
    assert saved is not None and saved.reasoning_effort == "high"
    assert published == ["medium", "high"]


async def test_session_create_and_live_patch_apply_model_map_and_keep_raw_flag(
    tmp_path: Any,
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Create and live PATCH share model maps and keep raw launch flags intact."""
    import uuid
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.runtime import get_agent_store, get_artifact_store, get_conversation_store
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from omnigent.stores.host_store import HostStore

    del runtime_init
    host_id = "1" * 32
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "example-host", RESERVED_USER_LOCAL)
    catalogs = HostModelCatalogCacheStore(db_uri)
    target_model = "gpt-6.2-sol"
    catalogs.upsert(
        host_id,
        "codex-native",
        [{"id": target_model}, {"id": "gpt-5.4-mini"}],
        1,
    )
    local_app = create_app(
        conversation_store=conv_store,
        agent_store=agent_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        user_preferences_store=prefs,
        host_store=hosts,
        host_model_catalog_cache_store=catalogs,
    )
    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex-native": True},
            capabilities=[],
            version="0.0.0",
        ),
        host_id=host_id,
        pending_launches={},
    )
    monkeypatch.setattr(
        local_app.state.host_registry, "get", lambda host: conn if host == host_id else None
    )
    monkeypatch.setattr(local_app.state.host_registry, "admit_launch", AsyncMock())

    def acknowledge_launch(_conn: Any, _frame: str) -> None:
        for pending in conn.pending_launches.values():
            pending.set_result({"status": "launched"})

    monkeypatch.setattr(local_app.state.host_registry, "send_text", acknowledge_launch)
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "codex-native": {
                    "model": {
                        "map": {
                            "claude-opus": target_model,
                            "claude-haiku": "gpt-5.4-mini",
                            "broken-alias": "nonexistent-model",
                        }
                    }
                }
            },
        },
    )

    bundle = build_agent_bundle(
        name="codex-map-test",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    aid = uuid.uuid4().hex
    loc = f"agents/{aid}/bundle.zip"
    get_artifact_store().put(loc, bundle)
    get_agent_store().create_user_agent(aid, "codex-map-test", loc, RESERVED_USER_LOCAL)

    ag_bundle = build_agent_bundle(
        name="ag-slug-test",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "antigravity-native"}},
    )
    ag_aid = uuid.uuid4().hex
    ag_loc = f"agents/{ag_aid}/bundle.zip"
    get_artifact_store().put(ag_loc, ag_bundle)
    get_agent_store().create_user_agent(ag_aid, "ag-slug-test", ag_loc, RESERVED_USER_LOCAL)

    transport = httpx.ASGITransport(app=local_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as local_client:
        # Scenario #10 second half: antigravity-native create with an agy Claude slug succeeds.
        ag_create = await local_client.post(
            "/v1/sessions",
            json={
                "agent_id": ag_aid,
                "model_override": "claude-opus-4-6-thinking",
                "initial_items": [],
            },
        )
        assert ag_create.status_code == 201, ag_create.text
        assert ag_create.json()["model_override"] == "claude-opus-4-6-thinking"

        # Create with claude-opus + explicit raw --model flag in terminal_launch_args.
        create_resp = await local_client.post(
            "/v1/sessions",
            json={
                "agent_id": aid,
                "host_id": host_id,
                "workspace": "/opt/work/example",
                "model_override": "claude-opus",
                "terminal_launch_args": ["--model", "claude-opus"],
                "initial_items": [],
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        created = create_resp.json()
        sid = created["id"]
        assert created["model_override"] == target_model
        assert created["requested"] == "claude-opus"

        store = get_conversation_store()
        conv = store.get_conversation(sid)
        assert conv is not None
        assert conv.terminal_launch_args == ["--model", "claude-opus"]
        notes = notes_from_labels(conv.labels)
        assert any(
            n.get("saved") == "claude-opus"
            and n.get("model") == target_model
            and n.get("outcome") == "mapped"
            for n in notes
        )

        # Empty map create (antigravity-native above) keeps base behavior with no mapping notes.
        assert ag_create.json()["requested"] == "claude-opus-4-6-thinking"
        assert notes_from_labels(ag_create.json()["labels"]) == []

        # Bind a fake runner to observe the effective model used by live PATCH.
        forwarded: list[dict[str, Any]] = []

        async def capture_forward(
            session_id: str,
            runner_router: Any,
            payload: dict[str, Any],
            **kwargs: Any,
        ) -> _RunnerForwardResult:
            del session_id, runner_router, kwargs
            forwarded.append(payload)
            applied = bool(payload.get("model"))
            return _RunnerForwardResult(
                status_code=200,
                body=json.dumps({"model": payload.get("model"), "model_applied": applied}),
                model_applied=applied,
            )

        store.replace_runner_id(sid, "runner_map_test", expected_binding=conv)
        store.set_labels(sid, {"omnigent.wrapper": "codex-native-ui"})

        async def _fake_runner_client(session_id: str, _router: Any, **_kwargs: Any) -> Any:
            return object() if session_id == sid else None

        monkeypatch.setattr(
            "omnigent.server.routes.sessions.routes_core._get_runner_client",
            _fake_runner_client,
        )
        monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", capture_forward)

        reset_patch = await local_client.patch(
            f"/v1/sessions/{sid}", json={"model_override": "default"}
        )
        assert reset_patch.status_code == 200
        forwarded.clear()

        mapped_patch = await local_client.patch(
            f"/v1/sessions/{sid}", json={"model_override": "claude-opus"}
        )
        assert mapped_patch.status_code == 200, mapped_patch.text
        patch_body = mapped_patch.json()
        assert patch_body["model_override"] == target_model
        assert patch_body["requested"] == "claude-opus"
        assert any(
            item.get("type") == "model_change" and item.get("model") == target_model
            for item in forwarded
        )

        after_patch = store.get_conversation(sid)
        assert after_patch is not None
        assert after_patch.model_override == target_model
        assert any(
            note["setting"] == "patch"
            and note["saved"] == "claude-opus"
            and note["model"] == target_model
            for note in notes_from_labels(after_patch.labels)
        )

        # A missing target is refused before the runner can attempt the switch.
        forwarded.clear()
        refused = await local_client.patch(
            f"/v1/sessions/{sid}", json={"model_override": "broken-alias"}
        )
        assert refused.status_code == 400, refused.text
        assert "broken-alias → nonexistent-model" in refused.text
        assert forwarded == []
        assert store.get_conversation(sid).model_override == target_model
        controls_after_fail, _ = prefs.read_agent_controls(RESERVED_USER_LOCAL)
        assert controls_after_fail is not None
        assert (
            controls_after_fail["agents"]["codex-native"]["model"]["map"]["broken-alias"]
            == "nonexistent-model"
        )
        assert "model:broken-alias" not in controls_after_fail.get("failures", {}).get(
            "codex-native", {}
        )

        # Hostless ACP also needs a catalog before a mapped target can be used.
        acp_aid = uuid.uuid4().hex
        acp_bundle = build_agent_bundle(
            name="acp-map-test",
            include_llm=False,
            executor={"type": "omnigent", "config": {"harness": "acp:ag-acp"}},
        )
        acp_loc = f"agents/{acp_aid}/bundle.zip"
        get_artifact_store().put(acp_loc, acp_bundle)
        get_agent_store().create_user_agent(acp_aid, "acp-map-test", acp_loc, RESERVED_USER_LOCAL)
        prefs.patch_namespace(
            RESERVED_USER_LOCAL,
            "agent_controls",
            {
                "version": 1,
                "agents": {"acp:ag-acp": {"model": {"map": {"broken-acp": "bad-acp-target"}}}},
            },
        )
        acp_create = await local_client.post(
            "/v1/sessions", json={"agent_id": acp_aid, "initial_items": []}
        )
        assert acp_create.status_code == 201, acp_create.text
        acp_sid = acp_create.json()["id"]
        store.set_runner_id(acp_sid, "runner_acp_map_test")

        acp_forward = AsyncMock()
        monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", acp_forward)
        acp_refused = await local_client.patch(
            f"/v1/sessions/{acp_sid}", json={"model_override": "broken-acp"}
        )
        assert acp_refused.status_code == 400, acp_refused.text
        assert "broken-acp → bad-acp-target" in acp_refused.text
        acp_forward.assert_not_awaited()
        acp_controls_after_fail, _ = prefs.read_agent_controls(RESERVED_USER_LOCAL)
        assert acp_controls_after_fail is not None
        assert "model:broken-acp" not in acp_controls_after_fail.get("failures", {}).get(
            "acp:ag-acp", {}
        )


async def test_codex_native_deferred_model_change_keeps_effective_override_and_returns_readback(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferred codex-native picker replies keep DB/quota on effective model until confirmed."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]
    store = get_conversation_store()
    store.set_labels(sid, {"omnigent.wrapper": "codex-native-ui"})
    store.set_runner_id(sid, "runner_codex_deferred")
    seed = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "north/m1", "reasoning_effort": "medium", "silent": True},
    )
    assert seed.status_code == 200, seed.text

    async def _deferred_forward(
        session_id: str,
        runner_router: Any,
        event: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, timeout_s
        return _RunnerForwardResult(
            status_code=202,
            body=json.dumps(
                {
                    "deferred": True,
                    "state": "deferred",
                    "model": event.get("model"),
                    "previous_model": "north/m1",
                    "effort": event.get("effort"),
                }
            ),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _deferred_forward)

    resp = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "south/m1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["model_override"] == "north/m1"
    assert body["codex_settings"] == {"state": "deferred", "model": "south/m1", "effort": None}
    saved = store.get_conversation(sid)
    assert saved is not None and saved.model_override == "north/m1"

    combined = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "south/m2", "reasoning_effort": "high"},
    )
    assert combined.status_code == 200, combined.text
    combined_body = combined.json()
    assert combined_body["model_override"] == "north/m1"
    assert combined_body["reasoning_effort"] == "medium"
    assert combined_body["codex_settings"] == {
        "state": "deferred",
        "model": "south/m2",
        "effort": "high",
    }
    saved_after = store.get_conversation(sid)
    assert saved_after is not None
    assert saved_after.model_override == "north/m1"
    assert saved_after.reasoning_effort == "medium"


@pytest.mark.parametrize(
    ("runner_status", "runner_error", "expected_status"),
    [
        (400, "invalid_input", 400),
        (409, "codex_native_model_switch_pending", 409),
        (503, "codex_native_settings_update_failed", 503),
    ],
)
async def test_codex_native_model_only_refusal_rolls_back_override(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    runner_status: int,
    runner_error: str,
    expected_status: int,
) -> None:
    """Model-only codex-native refusals roll back DB model_override and return runner error."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]
    store = get_conversation_store()
    store.set_labels(sid, {"omnigent.wrapper": "codex-native-ui"})
    store.set_runner_id(sid, "runner_codex_refused")
    seed = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "north/m1", "reasoning_effort": "medium", "silent": True},
    )
    assert seed.status_code == 200, seed.text

    async def _refuse_forward(
        session_id: str,
        runner_router: Any,
        event: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, event, timeout_s
        return _RunnerForwardResult(
            status_code=runner_status,
            body=json.dumps({"error": runner_error, "detail": "switch refused"}),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _refuse_forward)

    resp = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "south/m1"})
    assert resp.status_code == expected_status, resp.text
    saved = store.get_conversation(sid)
    assert saved is not None and saved.model_override == "north/m1"

    combined = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "south/m2", "reasoning_effort": "high"},
    )
    assert combined.status_code == expected_status, combined.text
    saved_combined = store.get_conversation(sid)
    assert saved_combined is not None
    assert saved_combined.model_override == "north/m1"
    assert saved_combined.reasoning_effort == "medium"
