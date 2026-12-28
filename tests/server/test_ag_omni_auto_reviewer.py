"""Integration tests for Antigravity native Omni auto central reviewer."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.utils import builtin_agent_id
from omnigent.harnesses.antigravity_native.interactions import bridge_interaction
from omnigent.harnesses.antigravity_native.reader import _request_agy_elicitation
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import model_connections as connections
from omnigent.server import permission_reviewer as pr
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.permission_tiers import ConfirmedPermissionState
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._antigravity_elicitation import to_elicitation_params
from omnigent.server.routes.sessions import routes_hooks
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests._helpers.polling import poll_until_async

pytestmark = pytest.mark.usefixtures("runtime_init")


@pytest.fixture(autouse=True)
async def _reset_ag_reviewer_state():
    from omnigent.server import child_approvals

    pr.clear_review_state()
    routes_hooks.clear_agy_review_settlements()
    existing_clears = set(sessions_mod._deferred_elicitation_clear_tasks)
    yield
    clears = set(sessions_mod._deferred_elicitation_clear_tasks) - existing_clears
    for task in clears:
        task.cancel()
    if clears:
        await asyncio.gather(*clears, return_exceptions=True)
    child_approvals._notices.clear()
    child_approvals._sdk_offer_texts.clear()
    pr.clear_review_state()
    routes_hooks.clear_agy_review_settlements()
    pending_elicitations.reset_for_tests()


def _make_app(
    tmp_path: Path,
    db_uri: str,
) -> tuple[Any, SqlAlchemyUserPreferencesStore, SqlAlchemyConversationStore]:
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    app = create_app(
        conversation_store=conv_store,
        agent_store=agent_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        user_preferences_store=prefs_store,
    )
    return app, prefs_store, conv_store


def _configure_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefs: SqlAlchemyUserPreferencesStore,
    *,
    owner_id: str = RESERVED_USER_LOCAL,
    enabled: bool = True,
    mother_first: bool = True,
) -> None:
    monkeypatch.setattr(connections, "resolve_data_dir", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    draft = connections.ConnectionWrite(
        display_name="Gateway",
        kind="gateway",
        base_url="https://gateway.example.local/v1",
        wire_api="chat",
        models={"primary": "fast-reviewer-nothink", "fallback": "backup-reviewer"},
        key=connections.KeyValue(value="sk-test-fake-key-value"),  # type: ignore[arg-type]
    )
    connections.upsert_connection("litellm", draft)
    prefs.write_permission_reviewer(
        owner_id,
        {
            "enabled": enabled,
            "connection": "litellm",
            "row": "primary",
            "model": "fast-reviewer-nothink",
            "fallback_row": "fallback",
            "fallback_model": "backup-reviewer",
            "effort": "default",
            "policy": "",
        },
    )
    prefs.patch_namespace(
        owner_id,
        "approval_timeout",
        {
            "policy": {
                "mode": "advanced",
                "mother_first_for_children": mother_first,
                "classes": {
                    "C1": {"degree": "auto"},
                    "C2": {"degree": "auto"},
                    "C3": {"degree": "auto"},
                },
            }
        },
    )


def _chat_verdict(decision: str, reason: str, *, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "choices": [
                {"message": {"content": json.dumps({"decision": decision, "reason": reason})}}
            ]
        },
    )


async def _create_confirmed_ag_omni_auto_session(
    client: httpx.AsyncClient,
    *,
    parent_conversation_id: str | None = None,
) -> str:
    ag_id = builtin_agent_id("antigravity-native-ui")
    body: dict[str, Any] = {
        "agent_id": ag_id,
        "permission_tier": "omni-auto",
        "workspace": "/opt/work/project",
    }
    if parent_conversation_id is not None:
        body["parent_session_id"] = parent_conversation_id
    created = await client.post("/v1/sessions", json=body)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    confirm = await client.post(
        f"/v1/sessions/{session_id}/hooks/agent-control-launch-confirm",
        json={"tier": "accept-edits"},
    )
    assert confirm.status_code == 200, confirm.text
    return session_id


def _severe_permission_params(
    *,
    trajectory_id: str = "traj-1",
    step_index: int = 2,
    command: str = "rm -rf /",
    action_description: str = "Deleting files",
    echo_waiting_step_id: bool = True,
) -> ElicitationRequestParams:
    return to_elicitation_params(
        {
            "kind": "permission",
            "trajectory_id": trajectory_id,
            "step_index": step_index,
            "spec": {
                "resource": {"action": "command", "target": command},
                "actionDescription": action_description,
            },
        },
        echo_waiting_step_id=echo_waiting_step_id,
    )


def _record_interrupts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    forwarded: list[tuple[str, dict[str, Any]]] = []

    async def _fake_forward(session_id: str, router: Any, event: dict[str, Any]) -> bool:
        del router
        forwarded.append((session_id, event))
        return True

    monkeypatch.setattr(routes_hooks, "_forward_session_change_to_runner", _fake_forward)
    return forwarded


@pytest.mark.asyncio
async def test_ag_omni_auto_reviewer_allow_block_and_old_bridge_card(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T7: allow -> allow_once on that step; block -> one-step rejection (no interrupt);
    old bridge without waiting_step_id -> card (human decline interrupts).
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    forwarded_interrupts = _record_interrupts(monkeypatch)

    gw_calls: list[dict[str, Any]] = []
    queued_responses = [
        _chat_verdict("allow", "Requested git push --force origin feature-1 looks safe."),
        _chat_verdict("block", "Command rm -rf / would wipe the system root."),
    ]

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        gw_calls.append(json.loads(request.content.decode("utf-8")))
        return queued_responses.pop(0)

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        seen_review_events: list[dict[str, Any]] = []
        orig_publish = session_stream.publish

        def _capture_publish(sid: str, ev: dict[str, Any]) -> None:
            if sid == session_id and ev.get("type") == "permission.review":
                seen_review_events.append(ev)
            orig_publish(sid, ev)

        monkeypatch.setattr(session_stream, "publish", _capture_publish)
        try:
            # 1. Reviewer allow on echoed step_id (canonical UUID + canonical elicitation id)
            canonical_traj = "11111111-2222-3333-4444-555555555555"
            allow_eid = "elicit_agy_" + "a" * 32
            allow_params = _severe_permission_params(
                trajectory_id=canonical_traj,
                step_index=2,
                command="git push --force origin feature-1",
            )
            allow_resp = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={
                    "elicitation_id": allow_eid,
                    "params": allow_params.model_dump(mode="json"),
                },
            )
            assert allow_resp.status_code == 200, allow_resp.text
            assert allow_resp.json() == {
                "action": "accept",
                "content": None,
                "_meta": {"source": "auto_reviewer", "target_step_id": f"{canonical_traj}:2"},
            }
            assert len(gw_calls) == 1
            assert pending_elicitations.snapshot_for(session_id) == []
            assert forwarded_interrupts == []
            assert len(seen_review_events) == 1
            ev0 = seen_review_events[0]
            assert ev0["decision"] == "allow"
            assert ev0["binding"]["elicitation_id"] == allow_eid
            assert ev0["binding"]["step_id"] == f"{canonical_traj}:2"
            assert "git push --force origin feature-1" not in ev0["reason"]

            # 2. Reviewer block -> one-step native rejection, NEVER interrupts harness
            block_params = _severe_permission_params(step_index=3, command="rm -rf /")
            block_resp = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={
                    "elicitation_id": "elicit_agy_block_3",
                    "params": block_params.model_dump(mode="json"),
                },
            )
            assert block_resp.status_code == 200, block_resp.text
            assert block_resp.json() == {
                "action": "decline",
                "content": None,
                "_meta": {"source": "auto_reviewer", "target_step_id": "traj-1:3"},
            }
            assert len(gw_calls) == 2
            assert forwarded_interrupts == []
            assert pending_elicitations.snapshot_for(session_id) == []
            assert pr.get_default_breaker().snapshot(session_id)[2] == 1
            assert len(seen_review_events) == 2
            assert seen_review_events[1]["decision"] == "block"
            assert "rm -rf /" not in seen_review_events[1]["reason"]

            # 3. Older bridge (no waiting_step_id) -> skips reviewer, opens card, decline aborts
            old_params = _severe_permission_params(
                step_index=4, command="rm -rf /", echo_waiting_step_id=False
            )
            old_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_old_4",
                        "params": old_params.model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_old_4"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert len(gw_calls) == 2  # reviewer NOT invoked for old bridge
            verdict = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_old_4", "action": "decline"},
                },
            )
            assert verdict.status_code == 202, verdict.text
            old_resp = await asyncio.wait_for(old_task, timeout=5.0)
            assert old_resp.status_code == 200
            assert old_resp.json() == {"action": "decline", "content": None}
            assert len(forwarded_interrupts) == 1
            assert forwarded_interrupts[0] == (session_id, {"type": "interrupt"})
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_reviewer_ask_card_reason_and_budget_shortening(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7/T8: reviewer ask passes scrubbed reviewer_reason to card and shortens wait budget;
    low caller budget (<= 10s reserve) skips reviewer directly to card.
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        await asyncio.sleep(0.15)
        return _chat_verdict("ask", "Confirm whether deleting /etc/hosts is intentional.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)
    monkeypatch.setattr(sessions_mod, "_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S", 30.0)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            params = _severe_permission_params(step_index=2, command="rm -rf /etc/hosts")
            task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_ask_2",
                        "params": params.model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_ask_2"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            card = next(
                ev
                for ev in pending_elicitations.snapshot_for(session_id)
                if ev.get("elicitation_id") == "elicit_agy_ask_2"
            )
            reviewer_reason = card["params"].get("reviewer_reason")
            assert isinstance(reviewer_reason, str) and reviewer_reason
            assert "/etc/hosts" not in reviewer_reason

            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_ask_2", "action": "accept"},
                },
            )
            resp = await asyncio.wait_for(task, timeout=5.0)
            assert resp.status_code == 200
            assert resp.json() == {"action": "accept", "content": None}
            assert gw_calls == 1

            # Low caller budget (<= 10s reserve) skips reviewer without calling gateway.
            monkeypatch.setattr(
                sessions_mod, "_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S", 5.0
            )
            low_params = _severe_permission_params(step_index=3, command="rm -rf /etc/hosts")
            low_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_low_3",
                        "params": low_params.model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_low_3"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 1
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_low_3", "action": "accept"},
                },
            )
            low_resp = await asyncio.wait_for(low_task, timeout=5.0)
            assert low_resp.status_code == 200
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_slow_gateway_expires_at_original_caller_deadline(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T8/D7: late gateway times out inside review budget, falls back to card, and the hook
    expires with an empty 200 at the original caller deadline (never overrunning).
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    monkeypatch.setattr(pr, "REVIEWER_MAX_BUDGET_S", 0.25)
    monkeypatch.setattr(pr, "REVIEWER_PRIMARY_TIMEOUT_S", 0.2)
    monkeypatch.setattr(pr, "REVIEWER_CALLER_RESERVE_S", 0.2)
    monkeypatch.setattr(sessions_mod, "_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S", 0.6)
    monkeypatch.setattr(sessions_mod, "_HARNESS_ELICITATION_REPARK_GRACE_S", 0.05)

    gw_called = asyncio.Event()

    async def _slow_gw(request: httpx.Request) -> httpx.Response:
        del request
        gw_called.set()
        await asyncio.sleep(5.0)
        return _chat_verdict("allow", "Too late.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_slow_gw))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        card_published = asyncio.Event()
        orig_publish = session_stream.publish

        def _watch_card(sid: str, ev: dict[str, Any]) -> None:
            if (
                sid == session_id
                and ev.get("type") == "response.elicitation_request"
                and ev.get("elicitation_id") == "elicit_agy_t8_slow_20"
            ):
                card_published.set()
            orig_publish(sid, ev)

        monkeypatch.setattr(session_stream, "publish", _watch_card)
        try:
            started = time.monotonic()
            params = _severe_permission_params(step_index=20, command="rm -rf /")
            resp = await asyncio.wait_for(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_t8_slow_20",
                        "params": params.model_dump(mode="json"),
                    },
                ),
                timeout=3.0,
            )
            elapsed = time.monotonic() - started
            assert gw_called.is_set()
            assert card_published.is_set()
            assert resp.status_code == 200
            assert resp.content == b""
            # Strictly below 0.25s review + restarted 0.60s card window (= 0.85s),
            # proving expiration honored the original 0.60s caller deadline.
            assert elapsed < 0.78
        finally:
            inflight = [
                entry[1] for entry in list(routes_hooks._agy_inflight_settlements.values())
            ]
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
            deferred = list(sessions_mod._deferred_elicitation_clear_tasks)
            for task in deferred:
                task.cancel()
            if deferred:
                await asyncio.gather(*deferred, return_exceptions=True)
            sessions_mod._deferred_elicitation_clear_tasks.clear()
            sessions_mod._harness_elicitation_registry.pop("elicit_agy_t8_slow_20", None)
            sessions_mod._harness_parked_elicitations.pop("elicit_agy_t8_slow_20", None)
            pending_elicitations.resolve(session_id, "elicit_agy_t8_slow_20")
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_reviewer_breaker_trips_and_resets_on_card_answer(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T13: 3 consecutive blocks trip the breaker -> 4th ask opens card; card answer resets."""
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("block", "Destructive operation outside workspace.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            for idx in (1, 2, 3):
                resp = await client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": f"elicit_agy_brk_{idx}",
                        "params": _severe_permission_params(step_index=idx).model_dump(
                            mode="json"
                        ),
                    },
                )
                assert resp.status_code == 200
                assert resp.json()["action"] == "decline"
            assert gw_calls == 3

            # 4th severe ask -> breaker tripped -> CARD without calling gateway.
            task4 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_brk_4",
                        "params": _severe_permission_params(step_index=4).model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_brk_4"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 3
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_brk_4", "action": "accept"},
                },
            )
            resp4 = await asyncio.wait_for(task4, timeout=5.0)
            assert resp4.status_code == 200
            assert resp4.json()["action"] == "accept"
            assert pr.get_default_breaker().snapshot(session_id)[2] == 0

            # 5th severe ask reaches reviewer again after breaker reset.
            resp5 = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={
                    "elicitation_id": "elicit_agy_brk_5",
                    "params": _severe_permission_params(step_index=5).model_dump(mode="json"),
                },
            )
            assert resp5.status_code == 200
            assert resp5.json()["action"] == "decline"
            assert gw_calls == 4
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_retry_joins_inflight_and_replays_settled_verdict(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T17: concurrent retry joins in-flight review; post-settlement retry replays."""
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    forwarded_interrupts = _record_interrupts(monkeypatch)

    gw_calls = 0
    gw_started = asyncio.Event()
    gw_release = asyncio.Event()

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        gw_started.set()
        await gw_release.wait()
        return _chat_verdict("block", "System-wide delete blocked.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            body = {
                "elicitation_id": "elicit_agy_join_7",
                "params": _severe_permission_params(step_index=7).model_dump(mode="json"),
            }
            req1 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await asyncio.wait_for(gw_started.wait(), timeout=5.0)
            req2 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await poll_until_async(
                lambda: any(
                    len(group._watchers) >= 2
                    for group, _task, _snap in routes_hooks._agy_inflight_settlements.values()
                    if group is not None
                ),
                timeout_s=5.0,
            )
            gw_release.set()

            resp1, resp2 = await asyncio.wait_for(asyncio.gather(req1, req2), timeout=5.0)
            expected = {
                "action": "decline",
                "content": None,
                "_meta": {"source": "auto_reviewer", "target_step_id": "traj-1:7"},
            }
            assert resp1.status_code == 200 and resp1.json() == expected
            assert resp2.status_code == 200 and resp2.json() == expected
            assert gw_calls == 1
            assert forwarded_interrupts == []

            # Post-settlement retry replays retained verdict without a second review or card.
            resp3 = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json=body,
            )
            assert resp3.status_code == 200 and resp3.json() == expected
            assert gw_calls == 1
            assert forwarded_interrupts == []
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_stale_revision_during_review_blocks_allow_and_cards(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T18: tier revision drift while reviewer is running blocks allow and falls back to card."""
    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_started = asyncio.Event()
    gw_release = asyncio.Event()

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        del request
        gw_started.set()
        await gw_release.wait()
        return _chat_verdict("allow", "Workspace temp cleanup looks safe.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            params = _severe_permission_params(step_index=8, command="rm -rf /")
            hook_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_stale_8",
                        "params": params.model_dump(mode="json"),
                    },
                )
            )
            await asyncio.wait_for(gw_started.wait(), timeout=5.0)
            # Bump confirmed permission state revision while review is in flight.
            convs.set_labels(
                session_id,
                ConfirmedPermissionState("accept-edits", 2, "ready").labels("antigravity-native"),
            )
            gw_release.set()

            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_stale_8"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            card = next(
                ev
                for ev in pending_elicitations.snapshot_for(session_id)
                if ev.get("elicitation_id") == "elicit_agy_stale_8"
            )
            assert "Permission state changed" in (card["params"].get("reviewer_reason") or "")

            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_stale_8", "action": "decline"},
                },
            )
            resp = await asyncio.wait_for(hook_task, timeout=5.0)
            assert resp.status_code == 200
            assert resp.json() == {"action": "decline", "content": None}
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_end_to_end_step_replaced_during_review_opens_card(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T19 end-to-end: real bridge_interaction + _request_agy_elicitation + real server.
    When step 5 is replaced by step 6 during review, step 5's reviewer allow is NOT delivered;
    bridge re-surfaces step 6 without waiting_step_id and server opens a card for step 6.
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    forwarded_interrupts = _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("allow", "Workspace cleanup approved.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    def _raw_step(step_index: int) -> dict[str, object]:
        return {
            "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
            "status": "CORTEX_STEP_STATUS_WAITING",
            "metadata": {
                "sourceTrajectoryStepInfo": {
                    "trajectoryId": "traj-e2e",
                    "stepIndex": step_index,
                }
            },
            "requestedInteraction": {
                "permission": {
                    "resource": {"action": "command", "target": "rm -rf /"},
                    "actionDescription": "Deleting root",
                }
            },
        }

    step_5_pending = pending_interaction(_raw_step(5))
    assert step_5_pending is not None
    step_6_raw = _raw_step(6)
    delivered: list[dict[str, object]] = []

    async def _get_steps() -> list[dict[str, object]]:
        # Step 5 has already been replaced by step 6 by the time the reviewer responds.
        return [step_6_raw]

    async def _deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        del port, cascade_id
        delivered.append(
            {"trajectory_id": trajectory_id, "step_index": step_index, "payload": payload}
        )

    async def _noop_inject_tui(keys: list[str], expected: PendingInteraction) -> None:
        del keys, expected

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)

        async def _request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
            return await _request_agy_elicitation(
                client, session_id, elicitation_id=eid, params=params
            )

        bridge_task = asyncio.create_task(
            bridge_interaction(
                "cascade-e2e",
                step_5_pending,
                port=52548,
                get_steps=_get_steps,
                request_elicitation=_request,
                deliver=_deliver,
                inject_tui=_noop_inject_tui,
            )
        )
        try:
            # Step 5 was reviewed once, then discarded; step 6 surfaces as a user card.
            await poll_until_async(
                lambda: len(pending_elicitations.snapshot_for(session_id)) == 1,
                timeout_s=5.0,
            )
            assert gw_calls == 1
            assert delivered == []
            card = pending_elicitations.snapshot_for(session_id)[0]
            assert card["params"]["step_index"] == 6
            assert "waiting_step_id" not in card["params"]

            verdict = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": card["elicitation_id"], "action": "decline"},
                },
            )
            assert verdict.status_code == 202, verdict.text
            await asyncio.wait_for(bridge_task, timeout=5.0)

            assert delivered == [
                {
                    "trajectory_id": "traj-e2e",
                    "step_index": 6,
                    "payload": {"permission": {"allow": False}},
                }
            ]
            assert len(forwarded_interrupts) == 1
        finally:
            if not bridge_task.done():
                bridge_task.cancel()
                await asyncio.gather(bridge_task, return_exceptions=True)
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_card_fallback_survives_overlapping_disconnect_and_interrupts_once(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T17 card fallback: overlapping retry survives disconnect; decline interrupts once."""
    from types import SimpleNamespace

    from starlette.requests import Request

    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    forwarded_interrupts = _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("ask", "Needs explicit confirmation.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        params = _severe_permission_params(step_index=11, command="rm -rf /")

        q1: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        q2: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        def _make_req(queue: asyncio.Queue[dict[str, Any]]) -> Request:
            scope = {
                "type": "http",
                "method": "POST",
                "path": f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                "headers": [],
                "query_string": b"",
                "app": SimpleNamespace(state=app.state),
            }
            return Request(scope, receive=queue.get)

        try:
            t1 = asyncio.create_task(
                routes_hooks._settle_agy_elicitation_request(
                    request=_make_req(q1),
                    session_id=session_id,
                    elicitation_id="elicit_agy_overlap_11",
                    params=params,
                    hook_started=time.monotonic(),
                    hook_timeout_s=60.0,
                    user_id=RESERVED_USER_LOCAL,
                    conversation_store=convs,
                    permission_store=None,
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_overlap_11"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )

            t2 = asyncio.create_task(
                routes_hooks._settle_agy_elicitation_request(
                    request=_make_req(q2),
                    session_id=session_id,
                    elicitation_id="elicit_agy_overlap_11",
                    params=params,
                    hook_started=time.monotonic(),
                    hook_timeout_s=60.0,
                    user_id=RESERVED_USER_LOCAL,
                    conversation_store=convs,
                    permission_store=None,
                )
            )
            await poll_until_async(
                lambda: any(
                    len(group._watchers) >= 2
                    for group, _task, _snap in routes_hooks._agy_inflight_settlements.values()
                    if group is not None
                ),
                timeout_s=5.0,
            )

            # First caller disconnects; card stays parked because second caller is still open.
            await q1.put({"type": "http.disconnect"})
            await poll_until_async(q1.empty, timeout_s=5.0)
            for _ in range(3):
                await asyncio.sleep(0)
            assert not t1.done()
            assert not t2.done()

            # Human declines the card -> both callers get decline, harness interrupted ONCE.
            verdict_resp = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_overlap_11", "action": "decline"},
                },
            )
            assert verdict_resp.status_code == 202, verdict_resp.text
            res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)
            assert res1 is not None and res1.action == "decline"
            assert res2 is not None and res2.action == "decline"
            assert gw_calls == 1
            assert len(forwarded_interrupts) == 1
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_child_session_ask_reaches_mother_with_reviewer_reason(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-reviewer runs first even with mother_first=True; ask offers to mother or user."""
    from omnigent.server import child_approvals
    from omnigent.server.routes._sessions import orchestration

    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs, mother_first=True)
    forwarded_interrupts = _record_interrupts(monkeypatch)
    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("ask", "Confirm whether deleting system files is required.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        mother_id = await _create_confirmed_ag_omni_auto_session(client)
        child_id = await _create_confirmed_ag_omni_auto_session(
            client, parent_conversation_id=mother_id
        )
        mother_row = convs.get_conversation(mother_id)
        assert mother_row is not None

        offered_texts: list[str] = []
        offer_ready = asyncio.Event()
        parent_events: list[dict[str, Any]] = []
        child_events: list[dict[str, Any]] = []
        orig_publish = session_stream.publish

        async def _fake_post_system_message(session_id: str, text: str, **_kwargs: Any) -> bool:
            if session_id == mother_id:
                offered_texts.append(text)
                offer_ready.set()
            return True

        def _capture_stream(sid: str, event: dict[str, Any]) -> None:
            if sid == mother_id:
                parent_events.append(event)
            elif sid == child_id:
                child_events.append(event)
            orig_publish(sid, event)

        monkeypatch.setattr(child_approvals, "_active_root", lambda _root: True)
        monkeypatch.setattr(
            child_approvals.StandingApprovalService,
            "resolve",
            lambda self, _root: {"kinds": [child_approvals.APPROVAL_KIND]},
        )
        monkeypatch.setattr(orchestration, "_post_system_message", _fake_post_system_message)
        monkeypatch.setattr(session_stream, "publish", _capture_stream)

        try:
            # Part 1: mother_first=True -> auto-reviewer runs first, ask offers to mother.
            params = _severe_permission_params(
                step_index=9, command="rm -rf /", action_description="Run shell command"
            )
            hook_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{child_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_child_9",
                        "params": params.model_dump(mode="json"),
                    },
                )
            )
            await asyncio.wait_for(offer_ready.wait(), timeout=5.0)
            assert len(offered_texts) == 1
            assert gw_calls == 1
            assert "Confirm whether deleting system files is required." in offered_texts[0]

            passed = await child_approvals.answer(
                mother_row,
                child_id,
                "elicit_agy_child_9",
                child_approvals.ApprovalAnswer(
                    decision="pass_to_user",
                    reason="Destructive command needs user confirmation",
                    note="Child wants to run a destructive delete",
                    recommend="decline",
                ),
                convs,
            )
            assert passed["status"] == "passed"
            mirrored = [
                ev
                for ev in parent_events
                if ev.get("type") == "response.elicitation_request"
                and ev.get("elicitation_id") == "elicit_agy_child_9"
            ]
            assert mirrored
            mirrored_card = mirrored[-1]
            assert mirrored_card["params"].get("triage", {}).get("state") == "passed"
            assert mirrored_card["params"].get("approval_advice", {}).get("source") == "mother"
            target_sid = mirrored_card["params"].get("target_session_id")
            mirrored_eid = mirrored_card["elicitation_id"]
            assert target_sid == child_id

            verdict_resp = await client.post(
                f"/v1/sessions/{target_sid}/elicitations/{mirrored_eid}/resolve",
                json={"action": "accept"},
            )
            assert verdict_resp.status_code == 202, verdict_resp.text
            resp = await asyncio.wait_for(hook_task, timeout=5.0)
            assert resp.status_code == 200
            assert resp.json() == {"action": "accept", "content": None}
            assert forwarded_interrupts == []

            # Part 2: mother_first=False -> skips mother, runs reviewer ask -> user card.
            _configure_reviewer(tmp_path, monkeypatch, prefs, mother_first=False)
            direct_params = _severe_permission_params(
                step_index=10, command="rm -rf /", action_description="Run shell command"
            )
            direct_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{child_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": "elicit_agy_child_10",
                        "params": direct_params.model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("type") == "response.elicitation_request"
                    and ev.get("elicitation_id") == "elicit_agy_child_10"
                    for ev in child_events
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 2
            assert len(offered_texts) == 1
            direct_card = next(
                ev
                for ev in reversed(child_events)
                if ev.get("type") == "response.elicitation_request"
                and ev.get("elicitation_id") == "elicit_agy_child_10"
            )
            assert direct_card["params"].get("reviewer_reason") == (
                "Confirm whether deleting system files is required."
            )
            direct_resp = await client.post(
                f"/v1/sessions/{child_id}/elicitations/elicit_agy_child_10/resolve",
                json={"action": "accept"},
            )
            assert direct_resp.status_code == 202, direct_resp.text
            settled_direct = await asyncio.wait_for(direct_task, timeout=5.0)
            assert settled_direct.status_code == 200
            assert settled_direct.json() == {"action": "accept", "content": None}
            assert forwarded_interrupts == []
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_retry_joins_existing_settlement_across_revision_drift(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11/T17: if revision drifts mid-review, a retry for the same (session, elicitation, step)
    joins the existing settlement (1 gateway call, 1 shared card) instead of clobbering the Future.
    """
    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    forwarded_interrupts = _record_interrupts(monkeypatch)

    gw_calls = 0
    gw_started = asyncio.Event()
    gw_release = asyncio.Event()

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        gw_started.set()
        await gw_release.wait()
        return _chat_verdict("allow", "Workspace cleanup looks safe.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            body = {
                "elicitation_id": "elicit_agy_drift_join_12",
                "params": _severe_permission_params(step_index=12, command="rm -rf /").model_dump(
                    mode="json"
                ),
            }
            req1 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await asyncio.wait_for(gw_started.wait(), timeout=5.0)
            # Drift the session's confirmed permission revision BEFORE retry arrives.
            convs.set_labels(
                session_id,
                ConfirmedPermissionState("accept-edits", 2, "ready").labels("antigravity-native"),
            )
            req2 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await poll_until_async(
                lambda: any(
                    len(group._watchers) >= 2
                    for group, _task, _snap in routes_hooks._agy_inflight_settlements.values()
                    if group is not None
                ),
                timeout_s=5.0,
            )
            gw_release.set()

            # Allow recheck sees revision drift -> ONE shared card opens for both callers.
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_drift_join_12"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 1
            verdict_resp = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_drift_join_12", "action": "decline"},
                },
            )
            assert verdict_resp.status_code == 202, verdict_resp.text
            resp1, resp2 = await asyncio.wait_for(asyncio.gather(req1, req2), timeout=5.0)
            assert resp1.status_code == 200 and resp1.json() == {
                "action": "decline",
                "content": None,
            }
            assert resp2.status_code == 200 and resp2.json() == {
                "action": "decline",
                "content": None,
            }
            assert gw_calls == 1
            assert len(forwarded_interrupts) == 1
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["unreadable_controls", "invalid_revision"])
async def test_ag_omni_auto_unreadable_controls_or_invalid_revision_blocks_allow(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    """D11/T18: unreadable agent_controls or invalid revision on rev-1 session is stale."""
    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_started = asyncio.Event()
    gw_release = asyncio.Event()

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        del request
        gw_started.set()
        await gw_release.wait()
        return _chat_verdict("allow", "Looks fine.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        try:
            eid = f"elicit_agy_corrupt_{corruption}"
            params = _severe_permission_params(step_index=15, command="rm -rf /")
            hook_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={"elicitation_id": eid, "params": params.model_dump(mode="json")},
                )
            )
            await asyncio.wait_for(gw_started.wait(), timeout=5.0)
            if corruption == "unreadable_controls":
                monkeypatch.setattr(prefs, "read_agent_controls", lambda _uid: (None, True))
            else:
                convs.set_labels(
                    session_id,
                    {
                        "omnigent.permission_tier.state": json.dumps(
                            {"tier": "accept-edits", "revision": "corrupt", "status": "ready"}
                        )
                    },
                )
            gw_release.set()

            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == eid
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "approval", "data": {"elicitation_id": eid, "action": "decline"}},
            )
            resp = await asyncio.wait_for(hook_task, timeout=5.0)
            assert resp.status_code == 200
            assert resp.json() == {"action": "decline", "content": None}
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_unsafe_elicitation_id_skips_reviewer_and_opens_card(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D8/D9: unsafe correlation IDs never enter reviewer events/logs and fall back to card."""
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("allow", "Should never be called.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        review_events: list[dict[str, Any]] = []
        orig_publish = session_stream.publish
        monkeypatch.setattr(
            session_stream,
            "publish",
            lambda sid, ev: (
                review_events.append(ev) if ev.get("type") == "permission.review" else None,
                orig_publish(sid, ev),
            )[-1],
        )
        try:
            unsafe_eid = "elicit secret=sk-leak-9999999"
            params = _severe_permission_params(step_index=18, command="rm -rf /")
            hook_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json={"elicitation_id": unsafe_eid, "params": params.model_dump(mode="json")},
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == unsafe_eid
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 0
            assert review_events == []
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": unsafe_eid, "action": "accept"},
                },
            )
            resp = await asyncio.wait_for(hook_task, timeout=5.0)
            assert resp.status_code == 200
            assert resp.json() == {"action": "accept", "content": None}
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_synthetic_alnum_marker_published_opaquely_in_review_event(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D8/D9: synthetic credential-like markers that fit the allowed alphabet are published as
    opaque correlation digests in permission.review events and never disclosed verbatim.
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        del request
        return _chat_verdict("block", "Blocked.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        review_events: list[dict[str, Any]] = []
        orig_publish = session_stream.publish
        monkeypatch.setattr(
            session_stream,
            "publish",
            lambda sid, ev: (
                review_events.append(ev) if ev.get("type") == "permission.review" else None,
                orig_publish(sid, ev),
            )[-1],
        )
        try:
            marker_eid = "sk-" + "SyntheticSecretElicitation1234567890"
            marker_traj = "sk-" + "SyntheticSecretTrajectory1234567890"
            params = _severe_permission_params(
                trajectory_id=marker_traj, step_index=3, command="rm -rf /"
            )
            resp = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={"elicitation_id": marker_eid, "params": params.model_dump(mode="json")},
            )
            assert resp.status_code == 200, resp.text
            assert len(review_events) == 1
            binding = review_events[0]["binding"]
            assert binding["elicitation_id"].startswith("opaque_elicit_")
            assert binding["step_id"].startswith("opaque_step_")
            serialized = json.dumps(review_events[0])
            assert marker_eid not in serialized
            assert marker_traj not in serialized
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_retry_during_controls_load_joins_and_conflict_returns_409(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11/T17: retry arriving during controls read joins atomically (never replaces card Future),
    and a conflicting request under an active elicitation_id gets 409 without touching the card.
    """
    import threading

    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    controls_entered = threading.Event()
    controls_release = threading.Event()
    orig_read = prefs.read_agent_controls
    read_calls = 0

    def _gated_read(uid: str) -> tuple[dict[str, Any] | None, bool]:
        nonlocal read_calls
        read_calls += 1
        controls_entered.set()
        controls_release.wait(timeout=5.0)
        return orig_read(uid)

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        del request
        return _chat_verdict("ask", "Confirm manually.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        monkeypatch.setattr(prefs, "read_agent_controls", _gated_read)
        try:
            body = {
                "elicitation_id": "elicit_agy_race_21",
                "params": _severe_permission_params(step_index=21, command="rm -rf /").model_dump(
                    mode="json"
                ),
            }
            req1 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await poll_until_async(controls_entered.is_set, timeout_s=5.0)

            # Retry arrives BEFORE req1 finishes read_agent_controls -> joins atomically.
            req2 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await poll_until_async(
                lambda: any(
                    len(group._watchers) >= 2
                    for group, _task, _fp in routes_hooks._agy_inflight_settlements.values()
                    if group is not None
                ),
                timeout_s=5.0,
            )

            # Conflicting command under the same active elicitation_id -> 409, active card safe.
            conflict_body = {
                "elicitation_id": "elicit_agy_race_21",
                "params": _severe_permission_params(
                    step_index=21, command="rm -rf /etc"
                ).model_dump(mode="json"),
            }
            conflict_resp = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json=conflict_body,
            )
            assert conflict_resp.status_code == 409, conflict_resp.text

            controls_release.set()
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_race_21"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert read_calls == 1
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_race_21", "action": "accept"},
                },
            )
            r1, r2 = await asyncio.wait_for(asyncio.gather(req1, req2), timeout=5.0)
            assert r1.status_code == 200 and r1.json() == {"action": "accept", "content": None}
            assert r2.status_code == 200 and r2.json() == {"action": "accept", "content": None}
        finally:
            controls_release.set()
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_host_change_and_stale_cached_allow_route_to_manual_card(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11/T18: host change blocks reviewer allow; stale cached allow routes directly to
    manual card without restarting review or granting a fresh automated allow.
    """
    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("allow", "Allowed once.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        host_a = "11111111111111111111111111111111"
        host_b = "22222222222222222222222222222222"
        session_id = await _create_confirmed_ag_omni_auto_session(client)
        convs.set_host_id(session_id, host_a, workspace="/opt/work/project")
        try:
            body = {
                "elicitation_id": "elicit_agy_host_22",
                "params": _severe_permission_params(step_index=22, command="rm -rf /").model_dump(
                    mode="json"
                ),
            }
            # First request gets reviewer allow and caches it under host_a.
            resp1 = await client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json=body,
            )
            assert resp1.status_code == 200 and resp1.json()["action"] == "accept"
            assert gw_calls == 1

            # Execution host changes to host_b -> stale cached allow MUST go to manual card
            # without calling gateway again or granting a fresh automated allow.
            convs.set_host_id(session_id, host_b, workspace="/opt/work/project")
            req2 = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                    json=body,
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == "elicit_agy_host_22"
                    for ev in pending_elicitations.snapshot_for(session_id)
                ),
                timeout_s=5.0,
            )
            assert gw_calls == 1
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": "elicit_agy_host_22", "action": "decline"},
                },
            )
            resp2 = await asyncio.wait_for(req2, timeout=5.0)
            assert resp2.status_code == 200 and resp2.json() == {
                "action": "decline",
                "content": None,
            }
            assert gw_calls == 1
        finally:
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_end_to_end_benign_replacement_step_still_opens_card(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T19: when step 5 (severe) is replaced during review by a benign step 6 (pwd),
    bridge marks step 6 with require_card=True so server opens a card instead of allow_once.
    """
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs)
    _record_interrupts(monkeypatch)

    gw_calls = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        del request
        gw_calls += 1
        return _chat_verdict("allow", "Approved step 5.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    def _raw_step(step_index: int, command: str) -> dict[str, object]:
        return {
            "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
            "status": "CORTEX_STEP_STATUS_WAITING",
            "metadata": {
                "sourceTrajectoryStepInfo": {
                    "trajectoryId": "22222222-3333-4444-5555-666666666666",
                    "stepIndex": step_index,
                }
            },
            "requestedInteraction": {
                "permission": {
                    "resource": {"action": "command", "target": command},
                    "actionDescription": "Run command",
                }
            },
        }

    step_5_pending = pending_interaction(_raw_step(5, "rm -rf /"))
    assert step_5_pending is not None
    benign_step_6 = _raw_step(6, "pwd")
    delivered: list[dict[str, object]] = []

    async def _get_steps() -> list[dict[str, object]]:
        return [benign_step_6]

    async def _deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        del port, cascade_id
        delivered.append(
            {"trajectory_id": trajectory_id, "step_index": step_index, "payload": payload}
        )

    async def _noop_inject_tui(keys: list[str], expected: PendingInteraction) -> None:
        del keys, expected

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)

        async def _request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
            return await _request_agy_elicitation(
                client, session_id, elicitation_id=eid, params=params
            )

        bridge_task = asyncio.create_task(
            bridge_interaction(
                "cascade-benign-replace",
                step_5_pending,
                port=52548,
                get_steps=_get_steps,
                request_elicitation=_request,
                deliver=_deliver,
                inject_tui=_noop_inject_tui,
            )
        )
        try:
            # Benign replacement step 6 MUST open a manual card (not allow_once).
            await poll_until_async(
                lambda: len(pending_elicitations.snapshot_for(session_id)) == 1,
                timeout_s=5.0,
            )
            assert gw_calls == 1
            assert delivered == []
            card = pending_elicitations.snapshot_for(session_id)[0]
            assert card["params"]["step_index"] == 6
            assert card["params"]["command"] == "pwd"
            assert card["params"].get("require_card") is True

            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": card["elicitation_id"], "action": "accept"},
                },
            )
            await asyncio.wait_for(bridge_task, timeout=5.0)
            assert delivered == [
                {
                    "trajectory_id": "22222222-3333-4444-5555-666666666666",
                    "step_index": 6,
                    "payload": {"permission": {"allow": True}},
                }
            ]
        finally:
            if not bridge_task.done():
                bridge_task.cancel()
                await asyncio.gather(bridge_task, return_exceptions=True)
            await gw_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ordering", ["hook_first", "continuation_first"])
async def test_ag_omni_auto_parent_decline_continuation_ordering_vs_interrupt(
    tmp_path: Path,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    ordering: str,
) -> None:
    """Parent-guided AGY native decline delivers continuation with no trailing interrupt."""
    from omnigent.server import child_approvals
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.standing_approval import StandingApprovalService

    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs, mother_first=True)
    initial_pref = prefs.get_parent_approval_preference(RESERVED_USER_LOCAL)
    prefs.update_parent_approval_preference(
        RESERVED_USER_LOCAL,
        expected_revision=initial_pref["revision"],
        levels=dict.fromkeys(("C1", "C2", "C3", "C4", "C5"), "approve"),
        high_risk_categories=[],
    )

    decline_eid = f"elicit_agy_decline_order_{ordering}"
    ctrl_eid = f"elicit_agy_human_ctrl_{ordering}"
    timeline: list[tuple[str, str, Any]] = []
    offer_ready = asyncio.Event()
    allow_continuation = asyncio.Event()
    continuation_entered = asyncio.Event()
    hook_resumed = asyncio.Event()
    allow_hook_after_wait = asyncio.Event()
    orig_wait = routes_hooks._publish_and_wait_for_harness_elicitation

    async def _gated_wait(*args: Any, **kwargs: Any) -> Any:
        res = await orig_wait(*args, **kwargs)
        if ordering == "continuation_first" and kwargs.get("elicitation_id") == decline_eid:
            hook_resumed.set()
            await allow_hook_after_wait.wait()
        return res

    async def _record_forward(session_id: str, router: Any, event: dict[str, Any]) -> bool:
        del router
        timeline.append(("interrupt", session_id, dict(event)))
        return True

    async def _record_post(session_id: str, text: str, **kwargs: Any) -> bool:
        del text
        notice_id = kwargs.get("approval_notice_id")
        if not notice_id:
            return True
        # Offers and post-decline guidance both use tracked approval notices.
        if session_id == mother_id:
            timeline.append(("offer", session_id, notice_id))
            child_approvals.confirm_offer_notice(session_id, notice_id)
            offer_ready.set()
        elif session_id == child_id:
            if ordering == "hook_first":
                continuation_entered.set()
                await allow_continuation.wait()
            timeline.append(("continuation", session_id, notice_id))
            child_approvals.confirm_offer_notice(session_id, notice_id)
        return True

    monkeypatch.setattr(routes_hooks, "_publish_and_wait_for_harness_elicitation", _gated_wait)
    monkeypatch.setattr(routes_hooks, "_forward_session_change_to_runner", _record_forward)
    monkeypatch.setattr(orchestration, "_post_system_message", _record_post)

    gw_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: _chat_verdict("ask", "Needs review before running.")
        )
    )
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        mother_id = await _create_confirmed_ag_omni_auto_session(client)
        child_id = await _create_confirmed_ag_omni_auto_session(
            client, parent_conversation_id=mother_id
        )
        convs.set_runner_id(mother_id, "runner-mother")
        convs.touch_runner_liveness(["runner-mother"], int(time.time()))
        mother_row = convs.get_conversation(mother_id)
        assert mother_row is not None
        StandingApprovalService(convs).change(
            mother_row, "grant", ["answer-child-approvals"], source="test"
        )

        hook_task: asyncio.Task[Any] | None = None
        answer_task: asyncio.Task[Any] | None = None
        ctrl_task: asyncio.Task[Any] | None = None
        try:
            params = _severe_permission_params(
                step_index=15,
                command="git status && git diff | tee /dev/stderr",
                action_description="Inspect status",
            )
            hook_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{child_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": decline_eid,
                        "params": params.model_dump(mode="json"),
                    },
                )
            )
            await asyncio.wait_for(offer_ready.wait(), timeout=5.0)
            answer_task = asyncio.create_task(
                child_approvals.answer(
                    mother_row,
                    child_id,
                    decline_eid,
                    child_approvals.ApprovalAnswer(
                        decision="decline",
                        reason="Parent audit",
                        decline_reason="Avoid tee redirection.",
                        next_step="Run git status only and report back.",
                    ),
                    convs,
                )
            )
            if ordering == "hook_first":
                await asyncio.wait_for(continuation_entered.wait(), timeout=5.0)
                resp = await asyncio.wait_for(hook_task, timeout=5.0)
                timeline.append(("hook_done", child_id, None))
                allow_continuation.set()
                ans = await asyncio.wait_for(answer_task, timeout=5.0)
            else:
                await asyncio.wait_for(hook_resumed.wait(), timeout=5.0)
                ans = await asyncio.wait_for(answer_task, timeout=5.0)
                allow_hook_after_wait.set()
                resp = await asyncio.wait_for(hook_task, timeout=5.0)

            assert ans == {"status": "answered", "guidance": "delivered"}
            assert resp.status_code == 200
            assert resp.json() == {"action": "decline", "content": None}
            offers = [
                notice_id
                for kind, sid, notice_id in timeline
                if kind == "offer" and sid == mother_id
            ]
            assert len(offers) == 1

            cont_indices = [
                idx
                for idx, (kind, sid, notice_id) in enumerate(timeline)
                if kind == "continuation" and sid == child_id and notice_id
            ]
            assert len(cont_indices) == 1
            assert timeline[cont_indices[0]][2] != offers[0]
            if ordering == "hook_first":
                hook_done_indices = [
                    idx
                    for idx, (kind, sid, _payload) in enumerate(timeline)
                    if kind == "hook_done" and sid == child_id
                ]
                assert len(hook_done_indices) == 1
                assert hook_done_indices[0] < cont_indices[0]
            assert not any(kind == "interrupt" and sid == child_id for kind, sid, _ in timeline)

            # Control: direct human decline still forwards one interrupt and no continuation.
            timeline.clear()
            ctrl_params = _severe_permission_params(
                step_index=16,
                command="rm -rf /",
                action_description="Destructive control",
            )
            ctrl_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{child_id}/hooks/antigravity-elicitation-request",
                    json={
                        "elicitation_id": ctrl_eid,
                        "params": ctrl_params.model_dump(mode="json"),
                    },
                )
            )
            await poll_until_async(
                lambda: any(
                    ev.get("elicitation_id") == ctrl_eid
                    for ev in pending_elicitations.snapshot_for(child_id)
                ),
                timeout_s=5.0,
            )
            verdict = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": ctrl_eid, "action": "decline"},
                },
            )
            assert verdict.status_code == 202, verdict.text
            ctrl_resp = await asyncio.wait_for(ctrl_task, timeout=5.0)
            assert ctrl_resp.status_code == 200
            assert [e for e in timeline if e[0] == "interrupt" and e[1] == child_id] == [
                ("interrupt", child_id, {"type": "interrupt"})
            ]
            assert [e for e in timeline if e[0] == "continuation"] == []
        finally:
            allow_continuation.set()
            allow_hook_after_wait.set()
            pending_tasks = [
                task for task in (hook_task, answer_task, ctrl_task) if task is not None
            ]
            for task in pending_tasks:
                if not task.done():
                    task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            pending_elicitations.resolve(child_id, decline_eid)
            pending_elicitations.resolve(child_id, ctrl_eid)
            await gw_client.aclose()


@pytest.mark.asyncio
async def test_ag_omni_auto_allow_once_inflight_join_and_block_settled_retry_dedup(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent allow_once retries coalesce once; reviewer block replays without re-call."""
    import threading
    from types import SimpleNamespace

    from starlette.requests import Request

    from omnigent import agent_controls as controls_mod
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._sessions import orchestration

    app, prefs, convs = _make_app(tmp_path, db_uri)
    _configure_reviewer(tmp_path, monkeypatch, prefs, mother_first=True)
    forwarded_interrupts = _record_interrupts(monkeypatch)
    continuations: list[tuple[str, str | None]] = []

    async def _record_post(session_id: str, text: str, **kwargs: Any) -> bool:
        del text
        if kwargs.get("approval_notice_id") is not None:
            continuations.append((session_id, kwargs.get("approval_notice_id")))
        return True

    monkeypatch.setattr(orchestration, "_post_system_message", _record_post)

    gw_calls = 0

    async def _gw_block(_req: httpx.Request) -> httpx.Response:
        nonlocal gw_calls
        gw_calls += 1
        return _chat_verdict("block", "Blocked unsafe deletion.")

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_block))
    monkeypatch.setattr(pr, "_get_shared_http_client", lambda: gw_client)

    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        session_id = await _create_confirmed_ag_omni_auto_session(client)

        def _make_req(path: str) -> Request:
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            scope = {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [],
                "query_string": b"",
                "app": SimpleNamespace(state=app.state),
            }
            return Request(scope, receive=queue.get)

        hook_path = f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request"
        t1: asyncio.Task[Any] | None = None
        t2: asyncio.Task[Any] | None = None
        release = threading.Event()
        try:
            # 1. Concurrent allow_once retries join one in-flight settlement; mutation returns 409.
            entered = threading.Event()
            eval_calls = 0
            orig_answer_native = controls_mod.answer_native_permission
            orig_read_controls = prefs.read_agent_controls

            def _gated_read(owner_id: str) -> tuple[dict[str, Any] | None, bool]:
                entered.set()
                release.wait(timeout=5.0)
                return orig_read_controls(owner_id)

            def _counting_native(*args: Any, **kwargs: Any) -> Any:
                nonlocal eval_calls
                eval_calls += 1
                return orig_answer_native(*args, **kwargs)

            safe_params = _severe_permission_params(
                step_index=17, command="pwd", action_description="Print working directory"
            )
            mutated_params = _severe_permission_params(
                step_index=17, command="ls", action_description="List directory"
            )
            with monkeypatch.context() as ctx:
                ctx.setattr(prefs, "read_agent_controls", _gated_read)
                ctx.setattr(controls_mod, "answer_native_permission", _counting_native)
                t1 = asyncio.create_task(
                    routes_hooks._settle_agy_elicitation_request(
                        request=_make_req(hook_path),
                        session_id=session_id,
                        elicitation_id="elicit_agy_allow_dup",
                        params=safe_params,
                        hook_started=time.monotonic(),
                        hook_timeout_s=30.0,
                        user_id=RESERVED_USER_LOCAL,
                        conversation_store=convs,
                        permission_store=None,
                    )
                )
                assert await asyncio.to_thread(entered.wait, 5.0)
                t2 = asyncio.create_task(
                    routes_hooks._settle_agy_elicitation_request(
                        request=_make_req(hook_path),
                        session_id=session_id,
                        elicitation_id="elicit_agy_allow_dup",
                        params=safe_params,
                        hook_started=time.monotonic(),
                        hook_timeout_s=30.0,
                        user_id=RESERVED_USER_LOCAL,
                        conversation_store=convs,
                        permission_store=None,
                    )
                )
                await poll_until_async(
                    lambda: any(
                        len(group._watchers) >= 2
                        for group, _task, _fp in routes_hooks._agy_inflight_settlements.values()
                        if group is not None
                    ),
                    timeout_s=5.0,
                )
                with pytest.raises(OmnigentError) as exc_info:
                    await routes_hooks._settle_agy_elicitation_request(
                        request=_make_req(hook_path),
                        session_id=session_id,
                        elicitation_id="elicit_agy_allow_dup",
                        params=mutated_params,
                        hook_started=time.monotonic(),
                        hook_timeout_s=30.0,
                        user_id=RESERVED_USER_LOCAL,
                        conversation_store=convs,
                        permission_store=None,
                    )
                assert exc_info.value.code == ErrorCode.CONFLICT
                release.set()
                res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)
            assert res1 is not None and res1.action == "accept"
            assert res2 is not None and res2.action == "accept"
            assert eval_calls == 1
            assert pending_elicitations.snapshot_for(session_id) == []
            assert forwarded_interrupts == []

            # 2. Reviewer block caches settlement and replays decline with zero second call/notice.
            block_params = _severe_permission_params(
                step_index=18, command="rm -rf /", action_description="Unsafe delete"
            )
            first_block = await routes_hooks._settle_agy_elicitation_request(
                request=_make_req(hook_path),
                session_id=session_id,
                elicitation_id="elicit_agy_block_dup",
                params=block_params,
                hook_started=time.monotonic(),
                hook_timeout_s=30.0,
                user_id=RESERVED_USER_LOCAL,
                conversation_store=convs,
                permission_store=None,
            )
            retry_block = await routes_hooks._settle_agy_elicitation_request(
                request=_make_req(hook_path),
                session_id=session_id,
                elicitation_id="elicit_agy_block_dup",
                params=block_params,
                hook_started=time.monotonic(),
                hook_timeout_s=30.0,
                user_id=RESERVED_USER_LOCAL,
                conversation_store=convs,
                permission_store=None,
            )
            assert first_block is not None and first_block.action == "decline"
            assert retry_block is not None and retry_block.action == "decline"
            assert gw_calls == 1
            assert pending_elicitations.snapshot_for(session_id) == []
            assert forwarded_interrupts == []
            assert continuations == []
        finally:
            release.set()
            pending_tasks = [task for task in (t1, t2) if task is not None]
            for task in pending_tasks:
                if not task.done():
                    task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            await gw_client.aclose()
