"""Exercise final input receipts through the runner's real SSE relay."""

import asyncio
import contextlib
import json
import threading
import time
from typing import cast
from uuid import uuid4

import httpx
import pytest
import uvicorn

from omnigent.entities.subagent_retry import InputExecutionClaim, InputExecutionReceipt, RetryInput
from omnigent.runner import create_runner_app
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.schemas import InputExecutionClaimEvent
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient
from tests.runner.test_runner_dispatch import _runner_test_client, _sse_text_turn


class _ScriptedAdmissionServer(NullServerClient):
    class _AdmissionResponse(NullServerClient._Response):
        def __init__(self, accepted: bool):
            self.result = (
                InputExecutionReceipt(state="accepted", reason="accepted")
                if accepted
                else InputExecutionReceipt(reason="input_closed")
            )

        def json(self):
            return self.result.model_dump()

    def __init__(self, *accepted_ids: str):
        self.accepted_ids = set(accepted_ids)
        self.claims: list[InputExecutionClaim] = []
        self.resolutions: list[tuple[InputExecutionClaim, str]] = []

    async def post(self, url: str, **kwargs) -> NullServerClient._Response:
        if url.endswith("/input-admission"):
            claim = InputExecutionClaim.model_validate(kwargs["json"])
            self.claims.append(claim)
            return self._AdmissionResponse(claim.input_id in self.accepted_ids)
        if url.endswith("/input-admission/resolve"):
            claim = InputExecutionClaim.model_validate(kwargs["json"])
            self.resolutions.append((claim, kwargs["params"]["close"]))
            return self._AdmissionResponse(claim.input_id in self.accepted_ids)
        return await super().post(url, **kwargs)


@contextlib.asynccontextmanager
async def _receiver(journal, production_http):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.subagent_retry_admission import SubagentRetryAdmission
    from tests.server.routes.test_session_event_batches import _make_client

    token = "test-child-receiver"
    receiver = token_bound_runner_id(token)
    journal.conversations.set_runner_id(journal.child, receiver)
    service = SubagentRetryAdmission(
        journal.store, journal.conversations, host_store=None, host_registry=None
    )
    server = _make_client(journal.conversations)
    server.app.state.subagent_retry_admission = service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://server",
        headers=dict(server.headers),
    ) as client:

        async def post(claim):
            if production_http:
                response = await client.post(
                    f"/sessions/{journal.child}/input-admission",
                    json=claim.model_dump(mode="json"),
                    headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
                )
                response.raise_for_status()
                return InputExecutionReceipt.model_validate(response.json())
            return await service.admit_execution(journal.child, claim, runner_id=receiver)

        async def resolve(claim, *, close):
            response = await client.post(
                f"/sessions/{journal.child}/input-admission/resolve",
                params={"close": str(close).lower()},
                json=claim.model_dump(mode="json"),
                headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
            )
            response.raise_for_status()
            return InputExecutionReceipt.model_validate(response.json())

        yield post, resolve


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["accepted", "lost_ack", "late_receipt", "replacement", "expired"]
)
async def test_admission_relay_reconciles_one_id_and_fences_late_replacement(outcome, caplog):
    entered, release = asyncio.Event(), asyncio.Event()
    deadline = time.time() + 30
    input_id, session_id, turn_id = "a" * 32, "child", "resp_multiturn"
    claim = InputExecutionClaim(input_id=input_id, turn_id=turn_id, admission_deadline=deadline)
    accepted = InputExecutionReceipt(
        state="accepted",
        reason="accepted",
        receipt=RetryInput(
            input_id=input_id,
            chain_id=None,
            target_id=session_id,
            kind="human",
            attempt=0,
            state="accepted",
            payload={},
            version=1,
            turn_id=turn_id,
            input_generation=2,
            reason=None,
        ),
    )
    admissions, lookups = [], []

    class Server(NullServerClient):
        async def post(self, url, **kwargs):
            if url.endswith("/input-admission"):
                admissions.append(kwargs["json"])
                entered.set()
                await release.wait()
                if outcome in {"lost_ack", "late_receipt"}:
                    raise httpx.ReadTimeout("Accepted input response lost")
                return httpx.Response(
                    200,
                    json=(
                        InputExecutionReceipt(reason="input_expired").model_dump()
                        if outcome == "expired"
                        else accepted.model_dump()
                    ),
                    request=httpx.Request("POST", "http://server" + url),
                )
            if url.endswith("/input-admission/resolve"):
                lookups.append(kwargs["json"])
                assert kwargs["params"] == {"close": "false"}
                return httpx.Response(
                    200,
                    json=(
                        InputExecutionReceipt(state="pending", reason="acceptance_unknown")
                        if outcome == "late_receipt" and len(lookups) == 1
                        else accepted
                    ).model_dump(),
                    request=httpx.Request("POST", "http://server" + url),
                )
            return await super().post(url, **kwargs)

    frames = _sse_text_turn("done")
    event = InputExecutionClaimEvent(claim_id="claim", claim=claim)
    frames.insert(
        1, "event: input.execution.claim\ndata: " + json.dumps(event.model_dump()) + "\n\n"
    )
    harness = _ScriptedHarnessClient(frames)
    app = create_runner_app(process_manager=_FakeProcessManager(harness), server_client=Server())
    replacement = {"turn_id": "replacement", "input_id": "replacement", "input_generation": 3}
    async with _runner_test_client(app) as client:
        task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/events?stream=true",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test",
                    "content": [{"type": "input_text", "text": "retry"}],
                    "input_id": input_id,
                    "input_admission_required": True,
                    "input_admission_deadline": deadline,
                },
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if outcome == "replacement":
                app.state.turn_bind_epoch[session_id] += 1
                app.state.live_response_id[session_id] = "replacement"
                app.state.turn_identities[session_id] = dict(replacement)
        finally:
            release.set()
            response = await asyncio.wait_for(task, 5)
    assert response.status_code == 200
    assert len(admissions) == 1 and admissions[0]["input_id"] == input_id
    assert len(lookups) == (2 if outcome == "late_receipt" else int(outcome == "lost_ack"))
    if lookups:
        assert lookups[0] == admissions[0]
    results = [
        event for event in harness.patched_events if event.get("type") == "input_execution_result"
    ]
    assert len(results) == 1
    assert results[0]["result"]["accepted"] is (outcome not in {"replacement", "expired"})
    if outcome == "expired":
        assert results[0]["result"]["reason"] == "input_expired"
        refused = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "input_execution_admission_refused"
        ]
        assert len(refused) == 1
        assert refused[0].attributes["state"] == "refused"
        assert refused[0].attributes["reason"] == "input_expired"
        from omnigent.process_logging import RedactingLogFormatter

        rendered = RedactingLogFormatter(use_colors=False).format(refused[0])
        assert f"input_id={input_id}" in rendered
        assert f"deadline_remaining_s={refused[0].attributes['deadline_remaining_s']}" in rendered
    if outcome == "replacement":
        assert results[0]["result"]["reason"] == "superseded"
        assert app.state.turn_identities[session_id] == replacement


@pytest.mark.asyncio
async def test_workflow_answer_replay_keeps_first_admission_deadline():
    waiting, release = asyncio.Event(), asyncio.Event()
    session_id, input_id = "workflow-replay", "a" * 32
    digest, deadline = "b" * 64, time.time() + 30
    claim = InputExecutionClaimEvent(
        claim_id="workflow",
        claim=InputExecutionClaim(
            input_id=input_id, turn_id="resp_multiturn", admission_deadline=deadline
        ),
    )
    frames = _sse_text_turn("done")
    frames.insert(1, "event: input.execution.claim\ndata: " + claim.model_dump_json() + "\n\n")

    class Harness(_ScriptedHarnessClient):
        @contextlib.asynccontextmanager
        async def stream(self, *args, **kwargs):
            async with super().stream(*args, **kwargs) as response:
                original = response.aiter_text

                async def hold_before_admission():
                    async for frame in original():
                        if frame == frames[1]:
                            waiting.set()
                            await release.wait()
                        yield frame

                response.aiter_text = hold_before_admission
                yield response

    harness = Harness(frames)
    server = _ScriptedAdmissionServer(input_id)
    app = create_runner_app(process_manager=_FakeProcessManager(harness), server_client=server)
    events = f"/v1/sessions/{session_id}/events"
    body = {
        "type": "message",
        "role": "user",
        "model": "test",
        "content": [{"type": "input_text", "text": "The user's answer."}],
        "stable_id": input_id,
        "input_id": input_id,
        "input_admission_required": True,
        "input_admission_deadline": deadline,
        "workflow_answer": True,
        "workflow_answer_digest": digest,
    }
    async with _runner_test_client(app) as client:
        first = asyncio.create_task(client.post(events + "?stream=true", json=body))
        try:
            await asyncio.wait_for(waiting.wait(), 3)
            replay = await client.post(
                events, json={**body, "input_admission_deadline": deadline + 5}
            )
            assert replay.status_code == 202 and replay.json()["status"] == "duplicate"
            changed = await client.post(events, json={**body, "workflow_answer_digest": "c" * 64})
            assert changed.status_code == 409
        finally:
            release.set()
            assert (await asyncio.wait_for(first, 5)).status_code == 200
    assert [entry.admission_deadline for entry in server.claims] == [deadline]
    assert [entry.workflow_answer_digest for entry in server.claims] == [digest]


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("opening", ["accepted", "notice", "sender"])
# A steered input's refusal in the same response must not change the opener's outcome.
@pytest.mark.parametrize("steered", [False, True])
async def test_refused_turn_input_ends_turn_without_failure_or_result(
    monkeypatch, native, opening, steered
):
    from omnigent.runner import app as runner_app
    from omnigent.runner.subagent_work import _SubagentDeliveryAck
    from omnigent.runtime.harnesses._scaffold import _format_sse_event

    terminals, started = [], []

    def record_terminal(child, **_kwargs):
        terminals.append(child)
        return _SubagentDeliveryAck(entry=None, delivered=True, delivered_now=False, reason="test")

    monkeypatch.setattr(runner_app, "is_native_harness", lambda _harness: native)
    monkeypatch.setattr(runner_app, "mark_subagent_work_terminal", record_terminal)
    monkeypatch.setattr(runner_app, "mark_subagent_work_started", started.append)
    deadline = int(time.time()) + 30.1234567
    input_id, session_id = "f" * 32, "child"
    status = "failed" if opening == "sender" else "completed"
    terminal = {
        "type": f"response.{status}",
        "response": {"id": "resp_multiturn", "status": status},
    }
    if opening == "sender":
        terminal["response"]["error"] = {
            "code": "RuntimeError",
            "message": "Input execution admission refused",
        }

    class Harness(_ScriptedHarnessClient):
        def stream(self, method, url, *, json, timeout):
            if json.get("input_admission_required") is True:
                claim = InputExecutionClaim(
                    input_id=json["input_id"],
                    turn_id="resp_multiturn",
                    admission_deadline=json["input_admission_deadline"],
                )
                opener = InputExecutionClaimEvent(claim_id="opener", claim=claim)
                self._sse_frames = [_sse_text_turn("")[0], _format_sse_event(opener).decode()]
                if steered:
                    # An unregistered steered input is refused without a server call.
                    steer = InputExecutionClaimEvent(
                        claim_id="steer", claim=claim.model_copy(update={"input_id": "b" * 32})
                    )
                    self._sse_frames.append(_format_sse_event(steer).decode())
                self._sse_frames.append(terminal_frame)
            return super().stream(method, url, json=json, timeout=timeout)

    terminal_frame = f"event: response.{status}\ndata: {json.dumps(terminal)}\n\n"
    harness = Harness([])
    server = _ScriptedAdmissionServer(*([input_id] if opening == "accepted" else []))
    app = create_runner_app(
        process_manager=cast(HarnessProcessManager, _FakeProcessManager(harness)),
        server_client=cast(httpx.AsyncClient, server),
    )
    monkeypatch.setitem(app.state.session_event_queues, session_id, asyncio.Queue())
    async with _runner_test_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "content": [{"type": "input_text", "text": "[System: host load] notice"}],
                "input_id": input_id,
                "input_admission_required": True,
                "input_admission_deadline": deadline,
                **({"stable_id": input_id} if opening == "sender" else {}),
            },
        )
        assert [(claim.input_id, claim.admission_deadline) for claim in server.claims] == [
            (input_id, deadline)
        ]
        replies = [
            (event["claim_id"], event["result"]["state"])
            for event in harness.patched_events
            if event.get("type") == "input_execution_result"
        ]
        assert replies == [
            ("opener", "accepted" if opening == "accepted" else "refused"),
            *([("steer", "refused")] if steered else []),
        ]
        if opening != "accepted":
            harness._sse_frames = _sse_text_turn("accepted")
            await client.post(
                f"/v1/sessions/{session_id}/events?stream=true",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test",
                    "content": [{"type": "input_text", "text": "legal follow-up"}],
                },
            )
            assert "[System: host load] notice" not in json.dumps(harness.posted_bodies[-1])
    assert response.status_code == 200
    queue = app.state.session_event_queues.get(session_id)
    statuses, skips = [], []
    while queue is not None and not queue.empty():
        published = queue.get_nowait()
        if published.get("type") == "session.status":
            statuses.append(published.get("status"))
        if published.get("input_execution_skipped"):
            skips.append(published["input_execution_skipped"])
    assert "failed" not in statuses
    if not native:
        assert statuses[-1:] == ["idle"]
    assert (started, terminals) == (([session_id], []) if native else ([], [session_id]))
    assert skips == ([] if opening == "accepted" else ["refused"])
    assert app.state.refused_turn_inputs == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True], ids=["refused-opener", "running-turn"])
async def test_stop_background_turn_respects_opening_admission(monkeypatch, accepted):
    from omnigent.runner import app as runner_app
    from omnigent.runner.subagent_work import _SubagentDeliveryAck

    session_id, response_id = "stop-admission-child", "resp_multiturn"
    input_id, deadline = uuid4().hex, float(int(time.time()) + 30)
    waiting = asyncio.Event()
    terminals = []

    def record_terminal(child, *, status, **_kwargs):
        terminals.append((child, status))
        return _SubagentDeliveryAck(
            entry=None, delivered=False, delivered_now=False, reason="test"
        )

    monkeypatch.setattr(runner_app, "mark_subagent_work_terminal", record_terminal)
    monkeypatch.setitem(runner_app._session_histories_ref, session_id, [])

    def claim_frame(claim_id, claimed_input):
        event = InputExecutionClaimEvent(
            claim_id=claim_id,
            claim=InputExecutionClaim(
                input_id=claimed_input, turn_id=response_id, admission_deadline=deadline
            ),
        )
        return "event: input.execution.claim\ndata: " + event.model_dump_json() + "\n\n"

    created, delta, _ = _sse_text_turn("execution began")
    frames = [created, claim_frame("opener", input_id)]
    if accepted:
        # Stop after execution starts, while an unrelated steered input is refused.
        frames.extend([delta, claim_frame("steer", uuid4().hex)])

    class Harness(_ScriptedHarnessClient):
        async def post(self, url, *, json, timeout=None):
            if json.get("claim_id") == ("steer" if accepted else "opener"):
                assert json["result"]["state"] == "refused"
                waiting.set()
                await asyncio.Future()
            return await super().post(url, json=json, timeout=timeout)

    harness = Harness(frames)
    manager = _FakeProcessManager(harness)
    server = _ScriptedAdmissionServer(*([input_id] if accepted else []))
    app = create_runner_app(
        process_manager=cast(HarnessProcessManager, manager),
        server_client=cast(httpx.AsyncClient, server),
    )
    url = f"/v1/sessions/{session_id}/events"
    body = {
        "type": "message",
        "role": "user",
        "model": "test",
        "content": [{"type": "input_text", "text": "input being stopped"}],
    }
    async with _runner_test_client(app) as client:
        posted = await client.post(
            url,
            json={
                **body,
                "input_id": input_id,
                "input_admission_required": True,
                "input_admission_deadline": deadline,
            },
        )
        assert posted.status_code == 202, posted.text
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert [claim.input_id for claim in server.claims] == [input_id]
        assert "input being stopped" in json.dumps(runner_app._session_histories_ref[session_id])
        stopped = await client.post(url, json={"type": "stop_session"})
        assert stopped.status_code == 204
        assert terminals == ([(session_id, "cancelled")] if accepted else [])
        assert session_id not in app.state.active_turns
        assert session_id in manager.cleared_in_flight
        assert app.state.refused_turn_inputs == set()

        if not accepted:
            harness._sse_frames = _sse_text_turn("done")
            followup = await client.post(
                url + "?stream=true",
                json={**body, "content": [{"type": "input_text", "text": "legal follow-up"}]},
            )
            assert followup.status_code == 200, followup.text
            assert server.resolutions == [(server.claims[0], "true")]
            assert "input being stopped" not in json.dumps(
                runner_app._session_histories_ref[session_id]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("later_post", [False, True], ids=["buffered-pair", "post-during-drain"])
async def test_buffered_openers_admit_in_order_and_refusal_keeps_accepted_history(
    monkeypatch, later_post
):
    from omnigent.runner import app as runner_app
    from tests._helpers.polling import poll_until_async

    session_id = "buffered-admissions"
    accepted_id, refused_id, later_id = (uuid4().hex for _ in range(3))
    deadline = float(int(time.time()) + 30)
    started, release = asyncio.Event(), asyncio.Event()
    started_b, release_b = asyncio.Event(), asyncio.Event()
    resolving_d, release_d = asyncio.Event(), asyncio.Event()

    resolve_content = runner_app._resolve_forwarded_message_content

    async def resolve_after_b(content, **kwargs):
        if content == [{"type": "input_text", "text": "later D"}]:
            resolving_d.set()
            await release_d.wait()
        return await resolve_content(content, **kwargs)

    monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", resolve_after_b)

    class Harness(_ScriptedHarnessClient):
        @contextlib.asynccontextmanager
        async def stream(self, method, url, *, json, timeout):
            input_id = json.get("input_id")
            response_id = f"resp_{input_id or len(self.posted_bodies)}"
            created, delta, completed = [
                frame.replace("resp_multiturn", response_id) for frame in _sse_text_turn("done")
            ]
            if input_id is not None:
                claim = InputExecutionClaimEvent(
                    claim_id=input_id,
                    claim=InputExecutionClaim(
                        input_id=input_id,
                        turn_id=response_id,
                        admission_deadline=json["input_admission_deadline"],
                    ),
                )
                self._sse_frames = [
                    created,
                    "event: input.execution.claim\ndata: " + claim.model_dump_json() + "\n\n",
                    *([delta] if input_id != refused_id else []),
                    completed,
                ]
            else:
                self._sse_frames = [created, delta, completed]
            async with super().stream(method, url, json=json, timeout=timeout) as response:
                first = len(self.posted_bodies) == 1
                if first or (later_post and input_id == accepted_id):
                    frames = response.aiter_text
                    entered, unblock = (started, release) if first else (started_b, release_b)

                    async def hold_turn():
                        async for frame in frames():
                            yield frame
                            if frame == created:
                                entered.set()
                                await unblock.wait()

                    response.aiter_text = hold_turn
                yield response

    def body(text):
        return {
            "type": "message",
            "role": "user",
            "model": "test",
            "content": [{"type": "input_text", "text": text}],
        }

    harness = Harness([])
    server = _ScriptedAdmissionServer(accepted_id, later_id)
    app = create_runner_app(
        process_manager=cast(HarnessProcessManager, _FakeProcessManager(harness)),
        server_client=cast(httpx.AsyncClient, server),
    )
    url = f"/v1/sessions/{session_id}/events"
    async with _runner_test_client(app) as client:

        async def post_admitted(input_id, text):
            return await client.post(
                url,
                json={
                    **body(text),
                    "input_id": input_id,
                    "input_admission_required": True,
                    "input_admission_deadline": deadline,
                },
            )

        assert (await client.post(url, json=body("opening input"))).status_code == 202
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            for input_id, text in [(accepted_id, "buffered B"), (refused_id, "buffered C")]:
                buffered = await post_admitted(input_id, text)
                assert buffered.json()["status"] == "buffered"
        finally:
            release.set()
        if later_post:
            post_d = None
            try:
                await asyncio.wait_for(started_b.wait(), timeout=5)
                turn_b = app.state.active_turns[session_id]
                post_d = asyncio.create_task(post_admitted(later_id, "later D"))
                await asyncio.wait_for(resolving_d.wait(), timeout=5)
                release_b.set()
                await asyncio.wait_for(asyncio.shield(turn_b), timeout=5)
                # D owns the ingest slot. B has freed the turn slot, and C is waiting.
                assert session_id not in app.state.active_turns
                assert [
                    item["input_id"] for item in app.state.session_message_buffers[session_id]
                ] == [refused_id]
            finally:
                release_b.set()
                release_d.set()
                if post_d is not None:
                    response_d = await asyncio.wait_for(post_d, timeout=5)
            assert response_d.status_code == 202
            assert response_d.json()["status"] == "buffered"
        await poll_until_async(
            lambda: (
                not app.state.session_message_buffers.get(session_id)
                and session_id not in app.state.active_turns
            ),
            timeout_s=5,
        )
        expected_ids = [accepted_id, refused_id, *([later_id] if later_post else [])]
        assert [(claim.input_id, claim.turn_id) for claim in server.claims] == [
            (input_id, f"resp_{input_id}") for input_id in expected_ids
        ]
        followup = await client.post(url, json=body("legal follow-up"))
        assert followup.status_code == 202, followup.text
        await poll_until_async(lambda: session_id not in app.state.active_turns, timeout_s=5)
        warm_history = json.dumps(harness.posted_bodies[-1])
        assert "legal follow-up" in warm_history
        assert "buffered B" in warm_history
        assert "buffered C" not in warm_history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "same_attempt", "outcome"),
    [
        ("input_closed", True, "refused"),
        ("input_expired", True, "unknown"),
        ("input_identity_conflict", True, "unknown"),
        ("input_closed", False, "unknown"),
    ],
)
async def test_pi_peer_admission_reports_only_its_own_proven_refusal(
    reason, same_attempt, outcome
):
    deadline = time.time() + 30
    peer_id, attempt_id = uuid4().hex, uuid4().hex
    input_id = attempt_id if same_attempt else uuid4().hex
    session_id = f"child-{attempt_id}"
    claim = InputExecutionClaimEvent(
        claim_id="claim",
        claim=InputExecutionClaim(
            input_id=input_id, turn_id="resp_peer", admission_deadline=deadline
        ),
    )
    receipt = asyncio.Future()
    exits = []
    closed = (
        RetryInput(
            input_id=input_id,
            chain_id=None,
            target_id=session_id,
            kind="human",
            attempt=0,
            state="closed",
            payload={},
            version=0,
            turn_id="resp_peer",
            input_generation=None,
            reason={"code": "acceptance_unknown"},
        )
        if reason == "input_closed"
        else None
    )

    class Server(NullServerClient):
        async def post(self, url, **kwargs):
            if url.endswith("/input-admission"):
                return httpx.Response(
                    200,
                    json=InputExecutionReceipt(reason=reason, receipt=closed).model_dump(),
                    request=httpx.Request("POST", "http://server" + url),
                )
            body = kwargs.get("json", {})
            if body.get("type") == "sdk_peer_delivery_receipt" and not receipt.done():
                receipt.set_result(body["data"])
            if body.get("type") == "external_session_status":
                exits.append(body)
            return await super().post(url, **kwargs)

    frames = [
        'event: response.created\ndata: {"type":"response.created",'
        '"response":{"id":"resp_peer"}}\n\n',
        f"event: input.execution.claim\ndata: {claim.model_dump_json()}\n\n",
        'event: response.failed\ndata: {"type":"response.failed",'
        '"response":{"id":"resp_peer","status":"failed",'
        '"error":{"code":"RuntimeError","message":"Input execution admission refused"}}}\n\n',
    ]
    harness = _ScriptedHarnessClient(_sse_text_turn("ready"))
    app = create_runner_app(process_manager=_FakeProcessManager(harness), server_client=Server())
    async with _runner_test_client(app) as client:
        ready = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "harness_override": "pi",
                "content": [{"type": "input_text", "text": "start Pi"}],
            },
        )
        assert ready.status_code == 200, ready.text
        harness._sse_frames = frames
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "harness_override": "pi",
                "content": [{"type": "input_text", "text": "peer input"}],
                "input_id": input_id,
                "input_admission_required": True,
                "input_admission_deadline": deadline,
                "peer_delivery": {"peer_id": peer_id, "attempt_id": attempt_id},
                "peer_delivery_start": True,
            },
        )
        assert response.status_code == 200, response.text
        result = await asyncio.wait_for(receipt, timeout=2)
    assert (result["peer_id"], result["attempt_id"], result["outcome"]) == (
        peer_id,
        attempt_id,
        outcome,
    )
    assert exits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["terminal", "no_terminal"])
async def test_refusal_marker_is_owned_by_its_turn_and_cleared_on_every_end(monkeypatch, end):
    deadline = time.time() + 30
    input_id, session_id = "f" * 32, "child"
    newer = (session_id, "resp_newer", "b" * 32)
    claim = InputExecutionClaim(
        input_id=input_id, turn_id="resp_multiturn", admission_deadline=deadline
    )

    class Server(NullServerClient):
        async def post(self, url, **kwargs):
            if url.endswith("/input-admission"):
                return httpx.Response(
                    200,
                    json=InputExecutionReceipt(reason="input_closed").model_dump(),
                    request=httpx.Request("POST", "http://server" + url),
                )
            return await super().post(url, **kwargs)

    class Harness(_ScriptedHarnessClient):
        async def post(self, url, *, json, timeout=None):
            if end == "no_terminal" and json.get("type") == "input_execution_result":
                # The receipt reply is lost, so the turn ends without a terminal frame.
                raise httpx.ReadTimeout("receipt reply lost")
            return await super().post(url, json=json, timeout=timeout)

    event = InputExecutionClaimEvent(claim_id="claim", claim=claim)
    frames = [
        'event: response.created\ndata: {"type":"response.created",'
        '"response":{"id":"resp_multiturn"}}\n\n',
        "event: input.execution.claim\ndata: " + json.dumps(event.model_dump()) + "\n\n",
        'event: response.completed\ndata: {"type":"response.completed",'
        '"response":{"id":"resp_multiturn","status":"completed"}}\n\n',
    ]
    app = create_runner_app(
        process_manager=_FakeProcessManager(Harness(frames)), server_client=Server()
    )
    monkeypatch.setitem(app.state.session_event_queues, session_id, asyncio.Queue())
    # A newer turn's marker, recorded before this older stream ends.
    app.state.refused_turn_inputs.add(newer)
    async with _runner_test_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "content": [{"type": "input_text", "text": "notice"}],
                "input_id": input_id,
                "input_admission_required": True,
                "input_admission_deadline": deadline,
            },
        )
    assert app.state.refused_turn_inputs == {newer}
    assert '"input_execution_skipped": "refused"' in response.text
    assert "response.failed" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accepted", "refused", "unknown", "superseded"])
async def test_injection_reservation_releases_only_definite_refusal(db_uri, outcome):
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests.stores.test_subagent_retry_execution import _journal

    journal = _journal(db_uri, SqlAlchemyConversationStore(db_uri))
    async with _receiver(journal, True) as (receive, _resolve):
        main = InputExecutionClaim(input_id=uuid4().hex, turn_id="active")
        assert (await receive(main)).accepted
        injection = InputExecutionClaim(
            input_id=uuid4().hex,
            turn_id="active",
            boundary="injection_reserve",
            admission_deadline=time.time() + 30,
        )
        assert (await receive(injection)).state == "reserved"
        # A second delivery attempt on the same turn must not enter the executor.
        assert (await receive(injection)).state == "refused"
        wrong_turn = injection.model_copy(update={"turn_id": "other"})
        assert (await receive(wrong_turn)).state == "refused"
        if outcome == "superseded":
            assert (
                await receive(
                    main.model_copy(update={"input_id": uuid4().hex, "turn_id": "replacement"})
                )
            ).accepted
        if outcome in {"accepted", "refused"}:
            settled = await receive(
                injection.model_copy(
                    update={
                        "boundary": "injection_accept"
                        if outcome == "accepted"
                        else "injection_refuse"
                    }
                )
            )
            assert settled.accepted is (outcome == "accepted")
        successor = injection.model_copy(update={"boundary": "receiver", "turn_id": "next"})
        assert (await receive(successor)).accepted is (outcome == "refused")
        # Late acknowledgements cannot settle a refused/replayed attempt.
        late = injection.model_copy(update={"boundary": "injection_accept"})
        assert (await receive(late)).accepted is (outcome in {"accepted", "unknown"})
        stale = journal.store.admit_execution(journal.child, late, runner_id="stale-runner")
        assert stale.reason == "stale_runner"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["accepted", "refused", "ambiguous", "error", "cancelled", "settlement_cancel"]
)
async def test_live_injection_survives_long_turn_without_duplicate_delivery(
    db_uri, monkeypatch, outcome, caplog
):
    from omnigent.inner.executor import Executor, InjectionDeliveryAmbiguous
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.live_server import reserve_port
    from tests._helpers.polling import poll_until_async
    from tests.stores.test_subagent_retry_execution import _journal

    journal = _journal(db_uri, SqlAlchemyConversationStore(db_uri))
    main_id, followup_id = uuid4().hex, uuid4().hex
    started, release, continued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    settling, watcher_done = asyncio.Event(), asyncio.Event()
    executed, delivered, admissions = [], [], []
    wall_time = time.time

    class Inner(Executor):
        async def enqueue_session_message(self, session_key, content):
            delivered.append(content)
            if outcome == "ambiguous":
                raise InjectionDeliveryAmbiguous("Delivery acknowledgement lost")
            if outcome == "error":
                raise RuntimeError("Transport failed after submission")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            return outcome in {"accepted", "settlement_cancel"}

    inner = Inner()

    class Harness(ExecutorAdapter):
        async def run_turn(self, request, ctx):
            executed.append((request.input_id, ctx.response_id))
            if request.input_id != main_id:
                continued.set()
                return
            watcher = asyncio.create_task(self._watch_injections(ctx, inner))
            started.set()
            try:
                await release.wait()
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                watcher_done.set()

    harness = Harness(executor_factory=lambda: inner)
    app = harness.build()
    app.state.conversation_id = journal.child
    app.state.harness_auth_token = "test-harness"
    with reserve_port() as sock:
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await poll_until_async(lambda: server.started, timeout_s=5)
            async with _receiver(journal, True) as (receive, _resolve):

                class Server(NullServerClient):
                    async def post(self, url, **kwargs):
                        if not url.endswith("/input-admission"):
                            return await super().post(url, **kwargs)
                        claim = InputExecutionClaim.model_validate(kwargs["json"])
                        admissions.append(claim)
                        result = await receive(claim)
                        if outcome == "settlement_cancel" and claim.boundary == "injection_accept":
                            settling.set()
                            await asyncio.wait_for(watcher_done.wait(), 5)
                        return httpx.Response(
                            200,
                            json=result.model_dump(),
                            request=httpx.Request("POST", "http://server" + url),
                        )

                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
                    headers={"Authorization": "Bearer test-harness"},
                ) as hc:
                    runner = create_runner_app(
                        process_manager=_FakeProcessManager(hc), server_client=Server()
                    )
                    async with _runner_test_client(runner) as client:
                        body = {
                            "type": "message",
                            "role": "user",
                            "model": "test",
                            "content": [{"type": "input_text", "text": "main"}],
                            "input_id": main_id,
                            "input_admission_required": True,
                            "input_admission_deadline": time.time() + 30,
                        }
                        task = asyncio.create_task(
                            client.post(
                                f"/v1/sessions/{journal.child}/events?stream=true", json=body
                            )
                        )
                        try:
                            await asyncio.wait_for(started.wait(), 5)
                            sent = await client.post(
                                f"/v1/sessions/{journal.child}/events",
                                json={
                                    **body,
                                    "input_id": followup_id,
                                    "content": [{"type": "input_text", "text": "follow-up"}],
                                },
                            )
                            assert sent.status_code == 202
                            if outcome == "settlement_cancel":
                                await asyncio.wait_for(settling.wait(), 5)
                                release.set()
                            expected = {
                                "accepted": "accepted",
                                "settlement_cancel": "accepted",
                                "refused": "closed",
                            }.get(outcome, "reserved")
                            await poll_until_async(
                                lambda: (
                                    (receipt := journal.store.get_input(followup_id)) is not None
                                    and receipt.state == expected
                                    and (
                                        outcome == "refused"
                                        or not runner.state.session_message_buffers.get(
                                            journal.child
                                        )
                                    )
                                ),
                                timeout_s=5,
                            )
                            # The original forward deadline expires while the main turn runs.
                            monkeypatch.setattr(
                                "omnigent.runner.app.time.time", lambda: wall_time() + 900
                            )
                        finally:
                            release.set()
                        assert (await asyncio.wait_for(task, 8)).status_code == 200
                        if outcome == "refused":
                            await asyncio.wait_for(continued.wait(), 8)
        finally:
            release.set()
            server.should_exit = True
            await asyncio.wait_for(serving, 5)
    assert delivered == ["follow-up"]
    assert [identity for identity, _ in executed] == (
        [main_id, followup_id] if outcome == "refused" else [main_id]
    )
    receipt = journal.store.get_input(followup_id)
    assert receipt.state == (
        "accepted" if outcome in {"accepted", "refused", "settlement_cancel"} else "reserved"
    )
    if outcome == "settlement_cancel":
        assert not runner.state.session_message_buffers.get(journal.child)
        assert "Input execution admission refused" not in caplog.text
        assert not any(
            claim.input_id == followup_id and claim.boundary == "receiver" for claim in admissions
        )
    if outcome == "refused":
        assert receipt.turn_id == executed[-1][1] != executed[0][1]
        assert admissions[-1].input_id == followup_id
        assert admissions[-1].admission_deadline > wall_time() + 900


@pytest.mark.asyncio
async def test_runner_posts_same_control_receipt_before_reply_and_recovers_lost_receipt_ack():
    control_id = "c" * 32
    state = {"state": "prepared", "version": 0}
    writes, reads = [], []

    class Server(NullServerClient):
        async def get(self, url, **kwargs):
            if url.endswith(f"/input-controls/{control_id}"):
                reads.append(url)
                return httpx.Response(
                    200, json=state, request=httpx.Request("GET", "http://server" + url)
                )
            return await super().get(url, **kwargs)

        async def post(self, url, **kwargs):
            if url.endswith(f"/input-controls/{control_id}/resolve"):
                writes.append(kwargs["json"])
                state.update(state="accepted", version=1)
                raise httpx.ReadTimeout("Control receipt committed; acknowledgement lost")
            return await super().post(url, **kwargs)

    harness = _ScriptedHarnessClient(_sse_text_turn("next input"))
    manager = _FakeProcessManager(harness)
    app = create_runner_app(process_manager=manager, server_client=Server())
    async with _runner_test_client(app) as client:
        interrupted = await client.post(
            "/v1/sessions/child/events",
            json={
                "type": "interrupt",
                "input_control": {"session_id": "child", "input_id": control_id},
            },
        )
        assert interrupted.is_success, interrupted.text
        assert writes == [{"outcome": "accepted", "expected_version": 0}]
        response = await client.post(
            "/v1/sessions/child/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "content": [{"type": "input_text", "text": "human input"}],
            },
        )
        assert response.status_code == 200
    assert len(reads) == 2 and len(writes) == 1


@pytest.mark.asyncio
async def test_cancelled_admission_is_closed_before_next_human_can_start(db_uri):
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests.stores.test_subagent_retry_execution import _journal

    journal = _journal(db_uri, SqlAlchemyConversationStore(db_uri))
    journal.conversations.set_runner_id(journal.child, "receiver")
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    old_id, new_id = uuid4().hex, uuid4().hex
    deadline = time.time() + 30
    resolves = []

    class Server(NullServerClient):
        async def post(self, url, **kwargs):
            if url.endswith("/input-admission"):
                claim = InputExecutionClaim.model_validate(kwargs["json"])

                def admit():
                    if claim.input_id == old_id:
                        entered.set()
                        assert release.wait(5)
                    try:
                        return journal.store.admit_execution(
                            journal.child, claim, runner_id="receiver"
                        )
                    finally:
                        if claim.input_id == old_id:
                            done.set()

                result = await asyncio.to_thread(admit)
            elif url.endswith("/input-admission/resolve"):
                claim = InputExecutionClaim.model_validate(kwargs["json"])
                resolves.append(claim.input_id)
                result = await asyncio.to_thread(
                    journal.store.resolve_execution,
                    journal.child,
                    claim,
                    runner_id="receiver",
                    close=True,
                )
            else:
                return await super().post(url, **kwargs)
            return httpx.Response(
                200, json=result.model_dump(), request=httpx.Request("POST", "http://server" + url)
            )

    def frames(input_id, turn_id):
        output = [part.replace("resp_multiturn", turn_id) for part in _sse_text_turn("done")]
        claim = InputExecutionClaimEvent(
            claim_id=input_id,
            claim=InputExecutionClaim(
                input_id=input_id,
                turn_id=turn_id,
                admission_deadline=deadline,
            ),
        )
        output.insert(
            1, "event: input.execution.claim\ndata: " + json.dumps(claim.model_dump()) + "\n\n"
        )
        return output

    harness = _ScriptedHarnessClient(frames(old_id, "old-turn"))
    app = create_runner_app(process_manager=_FakeProcessManager(harness), server_client=Server())

    def body(input_id):
        return {
            "type": "message",
            "role": "user",
            "model": "test",
            "content": [{"type": "input_text", "text": "human"}],
            "input_id": input_id,
            "input_admission_required": True,
            "input_admission_deadline": deadline,
        }

    async with _runner_test_client(app) as client:
        task = asyncio.create_task(
            client.post(f"/v1/sessions/{journal.child}/events?stream=true", json=body(old_id))
        )
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            interrupted = await client.post(
                f"/v1/sessions/{journal.child}/events", json={"type": "interrupt"}
            )
            assert interrupted.is_success, interrupted.text
            harness._sse_frames = frames(new_id, "new-human-turn")
            accepted = await client.post(
                f"/v1/sessions/{journal.child}/events?stream=true", json=body(new_id)
            )
            assert accepted.status_code == 200
        finally:
            release.set()
        assert await asyncio.to_thread(done.wait, 3)
    control = journal.store.get_control(journal.child)
    assert resolves == [old_id]
    assert (
        control.input_id == new_id
        and control.turn_id == "new-human-turn"
        and control.generation == 1
    )
    assert journal.store.get_input(old_id).state == "closed"
