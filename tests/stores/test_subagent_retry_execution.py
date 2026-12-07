"""Execution acceptance linearizes with human controls and AP retirement."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from omnigent.entities.subagent_retry import InputExecutionClaim


@pytest.fixture
def journal(db_uri, conversation_store):
    return _journal(db_uri, conversation_store)


def _journal(db_uri, conversation_store, *, agent_id=None):
    from omnigent.stores.subagent_retry_store.sqlalchemy_store import (
        SqlAlchemySubagentRetryStore,
    )

    parent = conversation_store.create_conversation(agent_id=agent_id)
    child = conversation_store.create_conversation(
        parent_conversation_id=parent.id, agent_id=agent_id
    )
    assert conversation_store.set_runner_id(parent.id, "runner-original")
    return SimpleNamespace(
        store=SqlAlchemySubagentRetryStore(db_uri),
        uri=db_uri,
        conversations=conversation_store,
        parent=parent.id,
        child=child.id,
        runner="runner-original",
    )


def _ordinary(turn_id="actual-harness-turn"):
    return InputExecutionClaim(input_id=uuid4().hex, turn_id=turn_id)


def _admitted_root(journal, runner="child-runner"):
    """Bind the child's receiver and admit its first input (generation 1)."""
    assert journal.conversations.set_runner_id(journal.child, runner)
    root = InputExecutionClaim(input_id=uuid4().hex, turn_id="root-turn")
    assert journal.store.admit_execution(journal.child, root, runner_id=runner).accepted
    return root


@pytest.mark.parametrize("override", ["cancel", "hold", "new_input", "none"])
def test_recovery_receiver_fences_controls_and_can_retry_only_expired_attempts(journal, override):
    from omnigent.server.host_load_queue import LABEL
    from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL

    identity = uuid4().hex
    journal.conversations.set_runner_id(journal.child, journal.runner)
    journal.conversations.set_labels(journal.child, {RECOVERY_INPUT_LABEL: identity})
    stale = InputExecutionClaim(
        input_id=identity, kind="recovery", turn_id="abandoned", admission_deadline=1
    )
    assert not journal.store.resolve_execution(
        journal.child, stale, runner_id=journal.runner, close=True
    ).accepted
    # The same abandoned frame remains fenced; only a new, live attempt may consume it.
    assert (
        journal.store.admit_execution(journal.child, stale, runner_id=journal.runner).reason
        == "input_closed"
    )
    if override in {"cancel", "new_input"}:
        journal.conversations.set_labels(
            journal.child, {RECOVERY_INPUT_LABEL: f"cancelled:{identity}"}
        )
    elif override == "hold":
        journal.conversations.set_labels(journal.child, {LABEL: "queued@host"})
    fresh = stale.model_copy(
        update={"turn_id": "replacement", "admission_deadline": time.time() + 30}
    )
    result = journal.store.admit_execution(journal.child, fresh, runner_id=journal.runner)
    assert result.accepted is (override == "none")
    if result.accepted:
        duplicate = fresh.model_copy(update={"turn_id": "duplicate"})
        assert not journal.store.admit_execution(
            journal.child, duplicate, runner_id=journal.runner
        ).accepted


def test_closed_recovery_attempt_never_revives_and_successor_waits_for_deadline(
    journal, monkeypatch
):
    from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL

    journal.conversations.set_runner_id(journal.child, journal.runner)
    identity = uuid4().hex
    journal.conversations.set_labels(journal.child, {RECOVERY_INPUT_LABEL: identity})
    first = InputExecutionClaim(
        input_id=identity, turn_id="abandoned", kind="recovery", admission_deadline=200
    )
    monkeypatch.setattr(
        "omnigent.stores.subagent_retry_store.sqlalchemy_store.time.time", lambda: 100
    )
    assert not journal.store.resolve_execution(
        journal.child, first, runner_id=journal.runner, close=True
    ).accepted
    assert not journal.store.admit_execution(
        journal.child, first, runner_id=journal.runner
    ).accepted
    successor = first.model_copy(update={"turn_id": "successor", "admission_deadline": 300})
    assert not journal.store.admit_execution(
        journal.child, successor, runner_id=journal.runner
    ).accepted
    monkeypatch.setattr(
        "omnigent.stores.subagent_retry_store.sqlalchemy_store.time.time", lambda: 201
    )
    assert journal.store.admit_execution(
        journal.child, successor, runner_id=journal.runner
    ).accepted


def test_every_abandoned_recovery_attempt_is_fenced(journal, monkeypatch):
    from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL

    journal.conversations.set_runner_id(journal.child, journal.runner)
    identity = uuid4().hex
    journal.conversations.set_labels(journal.child, {RECOVERY_INPUT_LABEL: identity})
    first = InputExecutionClaim(
        input_id=identity, turn_id="first", kind="recovery", admission_deadline=200
    )
    second = first.model_copy(update={"turn_id": "second", "admission_deadline": 250})
    monkeypatch.setattr(
        "omnigent.stores.subagent_retry_store.sqlalchemy_store.time.time", lambda: 100
    )
    for claim in (first, second):
        assert not journal.store.resolve_execution(
            journal.child, claim, runner_id=journal.runner, close=True
        ).accepted
    monkeypatch.setattr(
        "omnigent.stores.subagent_retry_store.sqlalchemy_store.time.time", lambda: 201
    )
    assert not journal.store.admit_execution(
        journal.child, second, runner_id=journal.runner
    ).accepted
    third = first.model_copy(update={"turn_id": "third", "admission_deadline": 300})
    monkeypatch.setattr(
        "omnigent.stores.subagent_retry_store.sqlalchemy_store.time.time", lambda: 251
    )
    assert journal.store.admit_execution(journal.child, third, runner_id=journal.runner).accepted


@pytest.mark.parametrize(
    "key", ["omnigent.interrupted_turn.recovery_id", "omnigent.startup.host_load"]
)
def test_recovery_control_labels_take_admission_conversation_lock(journal, monkeypatch, key):
    locked = []
    original = journal.conversations._lock_conversation

    def lock(db, identity):
        locked.append(identity)
        return original(db, identity)

    monkeypatch.setattr(journal.conversations, "_lock_conversation", lock)
    journal.conversations.set_labels(journal.child, {key: "cancelled"})
    assert journal.child in locked


def test_replayed_admission_returns_the_same_receipt(journal):
    _admitted_root(journal)
    claim = _ordinary()
    first = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    second = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert first.accepted and second == first
    assert first.receipt.input_generation == 2


@pytest.mark.parametrize("control", [False, True])
def test_ordinary_inputs_have_one_durable_admission_order(journal, control):
    _admitted_root(journal)
    first = _ordinary()
    second = InputExecutionClaim(input_id=uuid4().hex, turn_id=None if control else "second-turn")
    results = [
        journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
        for claim in (first, second)
    ]
    assert [result.receipt.input_generation for result in results] == [2, 3]
    current = journal.store.get_control(journal.child)
    assert current.input_id == second.input_id and current.turn_id == second.turn_id


@pytest.mark.parametrize("target", ["child", "parent"])
def test_retirement_between_transport_and_consumption_refuses_execution(journal, target):
    _admitted_root(journal)
    journal.conversations.update_conversation(
        getattr(journal, target), archived=True, close_cli_on_archive=True
    )
    receipt = journal.store.admit_execution(journal.child, _ordinary(), runner_id="child-runner")
    assert not receipt.accepted and receipt.reason == "child_retired"


def test_rebound_receiver_cannot_accept_a_previously_forwarded_input(journal):
    assert journal.conversations.set_runner_id(journal.child, "replacement-runner")
    receipt = journal.store.admit_execution(journal.child, _ordinary(), runner_id="old-runner")
    assert not receipt.accepted and receipt.reason == "stale_runner"


@pytest.mark.parametrize("split", [False, True])
def test_ap_retirement_cannot_overtake_final_admission(
    journal, split_db_conversation_store, split, monkeypatch
):
    if split:
        conversations = split_db_conversation_store
        journal = _journal(conversations.storage_location, conversations)
        journal.store = type(journal.store)(
            conversations.storage_location, conversations.conversation_storage_location
        )
    claim = _ordinary()
    assert journal.conversations.set_runner_id(journal.child, "child-runner")
    locked, release, archiving = threading.Event(), threading.Event(), threading.Event()
    bindings = journal.store._bindings

    def pause(db, ids):
        locked.set()
        assert release.wait(5)
        return bindings(db, ids)

    monkeypatch.setattr(journal.store, "_bindings", pause)

    def archive():
        archiving.set()
        return journal.conversations.update_conversation(
            journal.parent, archived=True, close_cli_on_archive=True
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = pool.submit(
            journal.store.admit_execution, journal.child, claim, runner_id="child-runner"
        )
        assert locked.wait(5)
        retired = pool.submit(archive)
        assert archiving.wait(5)
        try:
            assert not retired.done()
        finally:
            release.set()
        assert accepted.result(timeout=5).accepted
        assert retired.result(timeout=5).archived
    after = journal.store.admit_execution(
        journal.child,
        InputExecutionClaim(input_id=uuid4().hex, turn_id="later-input"),
        runner_id="child-runner",
    )
    assert not after.accepted and after.reason == "child_retired"


def test_closed_label_fences_before_execution(journal):
    _admitted_root(journal)
    journal.conversations.set_labels(journal.parent, {"omnigent.closed": "true"})
    result = journal.store.admit_execution(journal.child, _ordinary(), runner_id="child-runner")
    assert not result.accepted and result.reason == "child_retired"


@pytest.mark.parametrize("accepted_first", [False, True])
def test_resolve_closes_unseen_input_and_acceptance_wins_when_already_committed(
    journal, accepted_first
):
    _admitted_root(journal)
    claim = _ordinary()
    if accepted_first:
        assert journal.store.admit_execution(
            journal.child, claim, runner_id="child-runner"
        ).accepted
    closed = journal.store.resolve_execution(
        journal.child, claim, runner_id="child-runner", close=True
    )
    assert closed.accepted is accepted_first
    result = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert result.accepted is accepted_first


def test_native_binding_joins_receiver_admission_and_never_overwrites_newer_human(journal):
    _admitted_root(journal)
    claim = _ordinary()
    assert journal.store.admit_execution(journal.child, claim, runner_id="child-runner").accepted
    human = InputExecutionClaim(input_id=uuid4().hex, turn_id="native-human", native_generation=4)
    assert journal.store.admit_execution(journal.child, human, runner_id="child-runner").accepted
    native = journal.store.bind_native_turn(
        journal.child,
        input_id=claim.input_id,
        turn_id="real-native-turn",
        runner_id="child-runner",
        native_generation=3,
    )
    assert native.accepted and native.receipt.turn_id == "real-native-turn"
    assert journal.store.get_control(journal.child).turn_id == "native-human"
    stale = journal.store.admit_execution(
        journal.child,
        InputExecutionClaim(input_id=uuid4().hex, turn_id="delayed-native", native_generation=2),
        runner_id="child-runner",
    )
    assert not stale.accepted and stale.reason == "superseded"


def test_native_hook_without_receiver_admission_is_not_execution(journal):
    _admitted_root(journal)
    hook = journal.store.bind_native_turn(
        journal.child,
        input_id=uuid4().hex,
        turn_id="native-hook-only",
        runner_id="child-runner",
        native_generation=1,
    )
    assert not hook.accepted and hook.reason == "execution_not_admitted"


def _http_client(journal):
    from omnigent.server.subagent_retry_admission import SubagentRetryAdmission
    from tests.server.routes.test_session_event_batches import _make_client

    client = _make_client(journal.conversations)
    client.app.state.subagent_retry_admission = SubagentRetryAdmission(
        journal.store, journal.conversations, host_store=None, host_registry=None
    )
    return client


def test_http_execution_requires_exact_bound_receiver(journal):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    parent_token, child_token = "parent-admission-token", "child-admission-token"
    journal.conversations.clear_runner_id(journal.parent)
    journal.conversations.set_runner_id(journal.parent, token_bound_runner_id(parent_token))
    claim = _ordinary()
    journal.conversations.set_runner_id(journal.child, token_bound_runner_id(child_token))
    client = _http_client(journal)
    url = f"/sessions/{journal.child}/input-admission"
    payload = claim.model_dump(mode="json")
    for token in (None, parent_token, "stale-receiver"):
        headers = {RUNNER_TUNNEL_TOKEN_HEADER: token} if token else {}
        assert client.post(url, json=payload, headers=headers).status_code == 403
        assert client.post(url + "/resolve", json=payload, headers=headers).status_code == 403
    accepted = client.post(url, json=payload, headers={RUNNER_TUNNEL_TOKEN_HEADER: child_token})
    assert accepted.status_code == 200 and accepted.json()["accepted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_actual_scaffold_parks_at_receipt_before_calling_the_executor(accepted):
    from omnigent.runtime.harnesses._scaffold import HarnessApp, TurnContext
    from omnigent.server.schemas import CreateResponseRequest, InputExecutionClaimEvent

    ran = []

    class Harness(HarnessApp):
        async def run_turn(self, request, ctx):
            ran.append(ctx.response_id)

    ctx = TurnContext("real-scaffold-turn", asyncio.Queue(), asyncio.Event(), "child")
    harness = Harness()
    task = asyncio.create_task(
        harness._guarded_run_turn(
            CreateResponseRequest(
                model="test",
                input=[],
                input_id="input",
                input_stable_id="sender-input",
                input_admission_required=True,
            ),
            ctx,
        )
    )
    event = await asyncio.wait_for(ctx._event_queue.get(), timeout=1)
    assert isinstance(event, InputExecutionClaimEvent)
    assert event.claim.turn_id == "real-scaffold-turn" and ran == []
    from omnigent.entities.subagent_retry import InputExecutionReceipt

    assert ctx._complete_input_claim(
        event.claim_id,
        InputExecutionReceipt(state="accepted" if accepted else "refused", reason="test"),
    )
    if accepted:
        await task
        assert ran == ["real-scaffold-turn"]
    else:
        with pytest.raises(RuntimeError, match="admission refused"):
            await task
        assert ran == []


@pytest.mark.parametrize("cancel_accepted", [False, True])
def test_control_reservation_blocks_execution_until_actual_delivery_settles(
    journal, cancel_accepted
):
    _admitted_root(journal)
    claim = _ordinary()
    control_id = uuid4().hex
    assert journal.store.begin_control(journal.child, control_id, runner_id="child-runner")
    pending = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert pending.state == "pending" and pending.reason == "control_pending"
    assert journal.store.get_control(journal.child).generation == 1
    assert (
        journal.store.finish_control(journal.child, control_id, accepted=cancel_accepted)
        is cancel_accepted
    )
    settled = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert settled.accepted


@pytest.mark.asyncio
async def test_cancelled_waiter_preserves_pending_admission_until_same_id_closure(
    journal, monkeypatch
):
    from omnigent.server.subagent_retry_admission import SubagentRetryAdmission

    _admitted_root(journal)
    claim = _ordinary()
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = journal.store.admit_execution

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        try:
            return original(*args, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(journal.store, "admit_execution", delayed)
    service = SubagentRetryAdmission(
        journal.store, journal.conversations, host_store=None, host_registry=None
    )
    waiter = asyncio.create_task(
        service.admit_execution(journal.child, claim, runner_id="child-runner")
    )
    assert await asyncio.to_thread(entered.wait, 2)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    closed = journal.store.resolve_execution(
        journal.child, claim, runner_id="child-runner", close=True
    )
    assert closed.state == "refused" and closed.receipt.state == "closed"
    release.set()
    assert await asyncio.to_thread(done.wait, 2)
    assert journal.store.get_input(claim.input_id).state == "closed"


def test_resolving_unseen_ordinary_input_tombstones_a_late_worker_without_generation(journal):
    _admitted_root(journal)
    claim = InputExecutionClaim(input_id=uuid4().hex, turn_id="ordinary-turn")
    closed = journal.store.resolve_execution(
        journal.child, claim, runner_id="child-runner", close=True
    )
    assert not closed.accepted
    late = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert not late.accepted and journal.store.get_control(journal.child).generation == 1


@pytest.mark.parametrize("delivery_accepted", [False, True])
def test_real_control_route_holds_the_admission_fence_across_the_runner_effect(
    journal, monkeypatch, delivery_accepted
):
    from omnigent.errors import ErrorCode
    from omnigent.server.routes.sessions import routes_events
    from omnigent.server.subagent_retry_admission import ControlDeliveryRefused

    _admitted_root(journal)
    claim = _ordinary()
    client = _http_client(journal)
    entered, release = threading.Event(), threading.Event()

    async def deliver(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        if not delivery_accepted:
            raise ControlDeliveryRefused("Control refused", code=ErrorCode.RUNNER_UNAVAILABLE)

    monkeypatch.setattr(routes_events, "_deliver_interrupt_once", deliver)
    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(
            client.post,
            f"/sessions/{journal.child}/events",
            json={"type": "interrupt", "data": {}},
        )
        try:
            assert entered.wait(3)
            pending = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
            assert pending.state == "pending" and pending.reason == "control_pending"
        finally:
            release.set()
        result = response.result(timeout=5)
    assert (result.status_code < 300) is delivery_accepted
    after = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert after.accepted


def test_control_with_lost_runner_response_keeps_the_reservation(journal, monkeypatch):
    import httpx

    from omnigent.server.routes.sessions import routes_events

    _admitted_root(journal)
    claim = _ordinary()
    client = _http_client(journal)
    effects = []

    async def deliver(*args, **kwargs):
        effects.append("interrupt applied")
        raise httpx.ReadTimeout("acknowledgement lost")

    monkeypatch.setattr(routes_events, "_deliver_interrupt_once", deliver)
    result = client.post(
        f"/sessions/{journal.child}/events", json={"type": "interrupt", "data": {}}
    )
    assert result.status_code >= 400 and effects == ["interrupt applied"]
    pending = journal.store.admit_execution(journal.child, claim, runner_id="child-runner")
    assert pending.state == "pending" and pending.reason == "control_pending"


def test_control_known_not_sent_releases_the_reservation(journal, monkeypatch):
    from unittest.mock import AsyncMock

    from omnigent.server.routes._sessions import helpers

    _admitted_root(journal)
    claim = _ordinary()
    client = _http_client(journal)
    monkeypatch.setattr(helpers, "_get_runner_client", AsyncMock(return_value=None))
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    result = client.post(
        f"/sessions/{journal.child}/events", json={"type": "interrupt", "data": {}}
    )
    assert result.status_code >= 400
    assert journal.store.list_controls(journal.child) == []
    assert journal.store.admit_execution(journal.child, claim, runner_id="child-runner").accepted


def test_receiver_receipt_resolves_control_before_its_transport_ack_is_lost(journal, monkeypatch):
    import httpx

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.routes.sessions import routes_events
    from omnigent.server.subagent_retry_admission import control_transport_event

    token = "control-receiver"
    _admitted_root(journal, runner=token_bound_runner_id(token))
    client = _http_client(journal)
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: token}
    applied = []

    async def deliver(*args, **kwargs):
        reference = control_transport_event({"type": "interrupt"})["input_control"]
        applied.append(reference["input_id"])
        url = f"/sessions/{journal.child}/input-controls/{reference['input_id']}"
        pending = client.get(url, headers=headers)
        assert pending.status_code == 200 and pending.json()["state"] == "prepared"
        settled = client.post(
            url + "/resolve",
            headers=headers,
            json={
                "outcome": "accepted",
                "expected_version": pending.json()["version"],
            },
        )
        assert settled.status_code == 200 and settled.json()["state"] == "accepted"
        raise httpx.ReadTimeout("Original HTTP control acknowledgement lost")

    monkeypatch.setattr(routes_events, "_deliver_interrupt_once", deliver)
    result = client.post(
        f"/sessions/{journal.child}/events", json={"type": "interrupt", "data": {}}
    )
    assert result.status_code >= 400 and len(applied) == 1
    assert journal.store.list_controls(journal.child) == []
    assert journal.store.get_control(journal.child).generation == 2
    next_input = journal.store.admit_execution(
        journal.child,
        InputExecutionClaim(input_id=uuid4().hex, turn_id="next-human"),
        runner_id=token_bound_runner_id(token),
    )
    assert next_input.accepted and next_input.receipt.input_generation == 3


def test_unknown_control_is_retired_by_its_receiver(journal):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    token = "control-recovery-receiver"
    runner_id = token_bound_runner_id(token)
    _admitted_root(journal, runner=runner_id)
    control_id = uuid4().hex
    assert journal.store.begin_control(journal.child, control_id, runner_id=runner_id)
    client = _http_client(journal)
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: token}
    url = f"/sessions/{journal.child}/input-controls/{control_id}/resolve"
    payload = {"outcome": "retired", "expected_version": 0}
    assert client.post(url, json=payload).status_code == 403
    closed = client.post(url, json=payload, headers=headers)
    assert closed.status_code == 200 and closed.json()["state"] == "closed"
    assert closed.json()["reason"]["code"] == "control_outcome_unknown"
    assert journal.store.get_control(journal.child).generation == 2
    fresh = journal.store.admit_execution(
        journal.child,
        InputExecutionClaim(input_id=uuid4().hex, turn_id="fresh"),
        runner_id=runner_id,
    )
    assert fresh.accepted and fresh.receipt.input_generation == 3


def test_replayed_admission_cannot_advance_or_rewind_generation(journal):
    root = _admitted_root(journal)
    original = journal.store.get_control(journal.child)
    control = InputExecutionClaim(input_id=uuid4().hex, turn_id=None)
    assert journal.store.admit_execution(journal.child, control, runner_id="child-runner").accepted
    updated = journal.store.get_control(journal.child)
    assert updated.generation == 2 and updated.turn_id is None
    replayed = journal.store.admit_execution(journal.child, root, runner_id="child-runner")
    assert replayed.accepted and replayed.receipt.input_generation == original.generation
    assert journal.store.get_control(journal.child) == updated
    changed = root.model_copy(update={"turn_id": "another-turn"})
    conflict = journal.store.admit_execution(journal.child, changed, runner_id="child-runner")
    assert not conflict.accepted and conflict.reason == "input_identity_conflict"
    assert journal.store.get_control(journal.child) == updated
