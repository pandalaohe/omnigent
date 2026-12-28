"""
Unit tests for :mod:`omnigent.runtime.subagent_block_notifier`.

The notifier observes elicitation publish events and wakes a blocked
sub-agent's *immediate parent* once per distinct block, then re-arms
when the block resolves. The wake delivery itself is an injected
``WakeDispatch`` callback so this module stays free of HTTP / runner
knowledge — these tests exercise every branch of the observer logic
against a real :class:`SqlAlchemyConversationStore` (no mocks for the
parent-resolve lookup) and a controllable async wake callback.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from omnigent.entities import SessionPeerMessage
from omnigent.entities.conversation import Conversation, MessageData, NewConversationItem
from omnigent.runtime import pending_elicitations, subagent_block_notifier
from omnigent.runtime.subagent_block_notifier import (
    SubagentBlockNotifier,
    _block_reason,
    _child_label,
    _format_block_notice,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions.routes_peer import format_peer_envelope
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

# Wall-clock ceiling for polling the recording dispatch. The notifier
# hops through ``run_coroutine_threadsafe`` and an escalation sleep, so
# on a loaded 8-worker xdist runner a 1s budget times out spuriously; a
# passing test returns as soon as the dispatch lands regardless.
_WAIT_TIMEOUT_S = 10.0


async def _instant_sleep(_seconds: float) -> None:
    """
    Drop-in for the notifier's ``_sleep`` retry backoff that returns at once.

    Patched in over :func:`omnigent.runtime.subagent_block_notifier._sleep`
    (the module's own helper, not the global ``asyncio.sleep``) so retry tests
    are fast and deterministic with no real wall-clock wait.

    :param _seconds: Ignored backoff duration.
    :returns: None.
    """
    return


def elicitation_armed(notifier: SubagentBlockNotifier, elicitation_id: str) -> bool:
    """
    Report whether ``elicitation_id``'s debounce arm is currently held.

    Read-only assertion accessor: tests drive state changes through the
    public ``observe`` / ``record_publish`` surface and use this only to
    *observe* the resulting arm, never to mutate it. The arm is the
    per-block dedupe slot — held after a confirmed wake, released after a
    resolve or an exhausted-failure.

    :param notifier: The notifier under test.
    :param elicitation_id: Correlation id whose arm to inspect.
    :returns: ``True`` if the id is currently armed (debounced), else
        ``False``.
    """
    with notifier._lock:
        return any(key[1] == elicitation_id for key in notifier._notified)


# Per-test @pytest.mark.asyncio rather than a module marker: the pure
# formatter-helper tests below are sync, and a blanket marker makes
# pytest-asyncio warn about non-async functions carrying it.


@dataclass
class _CapturedWake:
    """
    One captured ``wake_dispatch`` invocation from a notifier test.

    :param parent_id: Parent session id passed to the dispatch.
    :param child_id: ``child.id`` recorded at dispatch time so tests
        don't need to keep a separate handle to the conversation.
    :param notice: The pre-formatted ``[System: …]`` notice text.
    """

    parent_id: str
    child_id: str
    notice: str


class _RecordingDispatch:
    """
    ``WakeDispatch`` test double that records every call.

    Tests assert on :attr:`calls` to verify that the notifier woke the
    correct parent exactly once per block. Pure recording — no HTTP, no
    side effects, so the tests exercise the *observer* logic in
    isolation.

    The default call returns ``True`` (delivery confirmed), matching the
    production contract so the per-block debounce stays armed after a
    successful wake. Error-path behavior is configured per-instance.

    :param fail_with: Optional exception to raise on every call. ``None``
        records the call and returns ``True``. Used by error-path tests.
    """

    def __init__(self, fail_with: BaseException | None = None) -> None:
        self.calls: list[_CapturedWake] = []
        self._fail_with = fail_with

    async def __call__(self, parent_id: str, child: Conversation, notice: str, guard: Any) -> bool:
        """
        Record a wake dispatch (or raise the configured exception).

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``True`` (delivery confirmed) unless configured to raise.
        """
        self.calls.append(
            _CapturedWake(
                parent_id=parent_id,
                child_id=child.id,
                notice=notice,
            )
        )
        if self._fail_with is not None:
            raise self._fail_with
        return True


class _FailThenSucceedDispatch:
    """
    ``WakeDispatch`` stub that fails the first delivery, then succeeds.

    A real stub (not ``MagicMock``) so an unexpected extra call surfaces
    in :attr:`calls` rather than being silently absorbed. Returns ``False``
    (delivery not confirmed) on the first invocation — modelling the
    parent's runner being briefly unroutable during a reconnect — and
    ``True`` on every invocation thereafter.

    :ivar calls: Every recorded invocation, in order.
    """

    def __init__(self) -> None:
        self.calls: list[_CapturedWake] = []

    async def __call__(self, parent_id: str, child: Conversation, notice: str, guard: Any) -> bool:
        """
        Record the call; return ``False`` the first time, ``True`` after.

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``False`` on the first call, ``True`` on later calls.
        """
        self.calls.append(_CapturedWake(parent_id=parent_id, child_id=child.id, notice=notice))
        return len(self.calls) > 1


@pytest_asyncio.fixture
async def conv_store(tmp_path: Path) -> AsyncIterator[SqlAlchemyConversationStore]:
    """
    Per-test SQLite-backed conversation store.

    A real store is used (not a mock) so the notifier exercises the
    same ``get_conversation`` path the Omnigent server uses; a test-only
    in-memory shim could mask a regression in the parent-walk lookup.

    :param tmp_path: Pytest-provided unique temp directory.
    :returns: Configured store backed by a fresh SQLite file.
    """
    db_path = tmp_path / "test.db"
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    yield store


@pytest.fixture(autouse=True)
def _reset_pending_elicitations() -> None:
    """Drain the pending-elicitations index between tests."""
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


@pytest.fixture(autouse=True)
def _instant_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Skip the escalation grace by default so wake tests stay fast.

    Tests that exercise the grace itself re-patch
    ``subagent_block_notifier._escalation_sleep`` with a gate they control.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", _instant_sleep)


def _observe(notifier: SubagentBlockNotifier, session_id: str, event: dict[str, Any]) -> None:
    """Match production ordering: the index is updated before the observer fires."""
    pending_elicitations.record_publish(session_id, event)
    notifier.observe(session_id, event)


def _request_event(elicitation_id: str, message: str | None = None) -> dict[str, Any]:
    """
    Build a minimal ``response.elicitation_request`` event dict.

    :param elicitation_id: Correlation id, e.g. ``"elicit_abc"``.
    :param message: Optional human-readable prompt to embed in
        ``params.message`` so tests assert on reason propagation.
    """
    event: dict[str, Any] = {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
    }
    if message is not None:
        event["params"] = {"mode": "form", "message": message}
    return event


def _resolved_event(elicitation_id: str, action: str | None = None) -> dict[str, Any]:
    """Build a ``response.elicitation_resolved`` event dict."""
    event: dict[str, Any] = {
        "type": "response.elicitation_resolved",
        "elicitation_id": elicitation_id,
    }
    if action is not None:
        event["action"] = action
    return event


async def _wait_for_calls(
    dispatch: _RecordingDispatch, expected: int, timeout_s: float = _WAIT_TIMEOUT_S
) -> None:
    """
    Spin until ``dispatch.calls`` has at least ``expected`` entries.

    The notifier hands work to the loop via
    ``asyncio.run_coroutine_threadsafe``, so the assertion can't be
    immediate after :meth:`observe`. ``asyncio.sleep(0)`` yields control
    once per iteration so scheduled coroutines run.

    :param dispatch: Recording dispatch to poll.
    :param expected: Minimum number of calls to wait for.
    :param timeout_s: Hard ceiling so a stuck test fails loudly rather
        than hanging forever; defaults to ``_WAIT_TIMEOUT_S``.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    while len(dispatch.calls) < expected:
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"timed out waiting for {expected} wake dispatch(es); got {len(dispatch.calls)}"
            )
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_observe_wakes_immediate_parent_for_blocked_child(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A child elicitation request triggers exactly one wake on its parent.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:auth-fix", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(
        notifier,
        child.id,
        _request_event("elicit_first", message="Codex wants to run 'date'"),
    )
    await _wait_for_calls(dispatch, expected=1)

    # Exactly one dispatch — the immediate parent is the wake target,
    # and the notice carries the child's resolved label + prompt reason
    # so the parent agent can decide what to do without re-fetching.
    assert len(dispatch.calls) == 1
    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    assert call.child_id == child.id
    assert "sub-agent auth-fix is blocked awaiting human approval" in call.notice
    assert "Codex wants to run 'date'" in call.notice
    assert call.notice.startswith("[System:")


@pytest.mark.asyncio
async def test_observe_no_op_for_top_level_session(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A top-level session's elicitation does not fire a wake.
    """
    top = conv_store.create_conversation(kind="default", title="root")
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, top.id, _request_event("elicit_top"))
    # Yield so any spurious scheduled wake can fire before we assert empty.
    # Without the parent_conversation_id gate this would record 1 call.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_debounces_repeated_publishes_of_same_id(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Re-publishing the same elicitation_id wakes the parent only once.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:dup", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_dup"))
    _observe(notifier, child.id, _request_event("elicit_dup"))
    _observe(notifier, child.id, _request_event("elicit_dup"))
    await _wait_for_calls(dispatch, expected=1)
    # Yield a couple more times to give any duplicate dispatch a chance
    # to fire — if the debounce is missing, this surfaces it.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # 1, not 3: the de-dupe is what stops a fan-out's worth of repeated
    # publishes (e.g. on a reconnect that re-emits the same id) from
    # spamming the parent's chat with identical wake notices.
    assert len(dispatch.calls) == 1


@pytest.mark.asyncio
async def test_observe_re_arms_after_resolved_event(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Resolving the block lets a future block of the same id wake again.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:rearm", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_one"))
    await _wait_for_calls(dispatch, expected=1)
    _observe(notifier, child.id, _resolved_event("elicit_one"))
    # A re-block supersedes the old resolution before its notice is delivered.
    _observe(notifier, child.id, _request_event("elicit_one"))
    await _wait_for_calls(dispatch, expected=2)
    assert all("blocked awaiting human approval" in call.notice for call in dispatch.calls)

    _observe(notifier, child.id, _resolved_event("elicit_one", "decline"))
    await _wait_for_calls(dispatch, expected=3)
    assert "action: decline" in dispatch.calls[-1].notice
    assert not elicitation_armed(notifier, "elicit_one")
    notifier.close()


@pytest.mark.asyncio
async def test_resolution_requires_the_arming_conversation(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_running_loop(),
    )
    try:
        _observe(notifier, child.id, _request_event("elicit_one"))
        await _wait_for_calls(dispatch, expected=1)

        _observe(notifier, parent.id, _resolved_event("elicit_one", "accept"))
        assert elicitation_armed(notifier, "elicit_one")
        assert not notifier._resolution_signals[(child.id, "elicit_one")].is_set()

        _observe(notifier, child.id, _resolved_event("elicit_one", "decline"))
        await _wait_for_calls(dispatch, expected=2)
        assert not elicitation_armed(notifier, "elicit_one")
        assert "action: decline" in dispatch.calls[-1].notice
        assert dispatch.calls[-1].parent_id == parent.id
    finally:
        notifier.close()


@pytest.mark.asyncio
async def test_resolution_without_an_armed_request_is_ignored(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_running_loop(),
    )
    _observe(notifier, "conversation", _resolved_event("elicit_unarmed", "accept"))
    assert not elicitation_armed(notifier, "elicit_unarmed")
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_equal_elicitation_ids_keep_independent_parent_notifications(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    parents = [conv_store.create_conversation(title=title) for title in ("first", "second")]
    children = [
        conv_store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
        for parent in parents
    ]
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(conv_store, dispatch, asyncio.get_running_loop())
    try:
        for child in children:
            _observe(notifier, child.id, _request_event("shared_id"))
        await _wait_for_calls(dispatch, expected=2)
        assert {call.parent_id for call in dispatch.calls} == {parent.id for parent in parents}

        _observe(notifier, children[0].id, _resolved_event("shared_id", "decline"))
        await _wait_for_calls(dispatch, expected=3)
        assert dispatch.calls[-1].parent_id == parents[0].id
        assert "action: decline" in dispatch.calls[-1].notice
        assert elicitation_armed(notifier, "shared_id")

        _observe(notifier, children[1].id, _resolved_event("shared_id", "accept"))
        await _wait_for_calls(dispatch, expected=4)
        assert dispatch.calls[-1].parent_id == parents[1].id
        assert "action: accept" in dispatch.calls[-1].notice
        assert not elicitation_armed(notifier, "shared_id")
    finally:
        notifier.close()


class _GatedEscalation:
    """
    Escalation-sleep stand-in the test opens explicitly.

    Patched over ``subagent_block_notifier._escalation_sleep`` so the
    grace window is a deterministic gate instead of wall-clock time:
    handlers park on :meth:`__call__` until the test calls
    :meth:`release`.

    :ivar entered: Count of handlers that reached the grace, so tests
        can assert the handler is parked before acting.
    """

    def __init__(self) -> None:
        self._gate = asyncio.Event()
        self.entered = 0

    async def __call__(self, _seconds: float) -> None:
        """
        Park until the test releases the gate.

        :param _seconds: Ignored grace duration.
        :returns: None.
        """
        self.entered += 1
        await self._gate.wait()

    def release(self) -> None:
        """
        Open the gate for every parked (and future) handler.

        :returns: None.
        """
        self._gate.set()


@pytest.mark.asyncio
async def test_resolve_during_escalation_grace_suppresses_wake(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A block answered within the escalation grace never wakes the parent.

    This is the attended-web case the grace exists for: the approval card
    is mirrored into the parent chat the moment the block publishes, so a
    human answering it promptly should leave the parent conversation
    untouched — no ``[System: …]`` block notice, no resolution notice.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:quiz", parent_conversation_id=parent.id
    )
    gate = _GatedEscalation()
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", gate)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_attended"))
    # Wait until the handler is parked in the grace, then resolve.
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while gate.entered < 1:
        assert asyncio.get_event_loop().time() < deadline, "handler never reached the grace"
        await asyncio.sleep(0)
    _observe(notifier, child.id, _resolved_event("elicit_attended"))
    gate.release()
    # Drain so a wrongly-surviving wake would land before the assertion.
    for _ in range(10):
        await asyncio.sleep(0)

    # Zero dispatches: the post-grace arm re-check saw the resolve and
    # bailed. 1 here means the grace check regressed and attended users
    # get the redundant block notice again.
    assert dispatch.calls == []
    assert not elicitation_armed(notifier, "elicit_attended")


@pytest.mark.asyncio
@pytest.mark.parametrize("narrowed", [False, True])
async def test_wake_fires_only_after_escalation_grace(
    narrowed: bool,
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An unanswered block wakes the parent only once the grace elapses.

    Pins both halves of the escalation contract: no dispatch while the
    grace is pending (the mirrored card is the surface), and the wake —
    pointing at that mirrored prompt — once it expires unanswered.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:idle", parent_conversation_id=parent.id
    )
    gate = _GatedEscalation()
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", gate)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_idle", message="Run rm -rf?"))
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while gate.entered < 1:
        assert asyncio.get_event_loop().time() < deadline, "handler never reached the grace"
        await asyncio.sleep(0)
    # Parked in the grace: nothing may have been dispatched yet.
    assert dispatch.calls == []

    if narrowed:
        updated = _request_event("elicit_idle", message="private replacement")
        updated["params"]["approval_blind"] = True
        _observe(notifier, child.id, updated)
    gate.release()
    if narrowed:
        await asyncio.gather(*(asyncio.wrap_future(item) for item in list(notifier._inflight)))
        _observe(notifier, child.id, _resolved_event("elicit_idle", action="accept"))
        assert not dispatch.calls
        return
    await _wait_for_calls(dispatch, expected=1)

    assert len(dispatch.calls) == 1
    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    # The notice tells the parent the human-facing prompt already exists
    # (mirrored card) so it doesn't direct the user somewhere else.
    assert "mirrored into this conversation" in call.notice
    assert "Run rm -rf?" in call.notice


@pytest.mark.asyncio
async def test_resolution_notice_follows_delivered_wake(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Resolving a block the parent was woken for sends a resolution notice.

    This is the dangling-parent bug: the parent narrates the block notice
    (offering to relay answers), the human answers the mirrored card
    directly, and without the follow-up the parent waits forever on a
    conversation thread nobody will continue.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:geo", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_geo"))
    await _wait_for_calls(dispatch, expected=1)
    _observe(notifier, child.id, _resolved_event("elicit_geo"))
    await _wait_for_calls(dispatch, expected=2)

    # Second dispatch is the resolution notice, to the same parent. 1
    # call total means the resolve signal never reached the waiting
    # handler and the parent stays dangling on the block notice.
    assert len(dispatch.calls) == 2
    resolution = dispatch.calls[1]
    assert resolution.parent_id == parent.id
    assert "claude_code/geo" in resolution.notice
    assert "has been resolved" in resolution.notice
    assert "result will arrive in your inbox" in resolution.notice
    # Arm released: a later re-block of the same id can wake again.
    assert not elicitation_armed(notifier, "elicit_geo")


@pytest.mark.asyncio
async def test_stale_discard_after_delivered_wake_sends_no_resolution_notice(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """Self-healing removes a dead prompt without waking or messaging again."""
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:stale", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    pending_elicitations.set_elicitation_observer(notifier.observe)
    event = _request_event("elicit_stale")

    pending_elicitations.record_publish(child.id, event)
    await _wait_for_calls(dispatch, expected=1)
    _observe(
        notifier,
        "unrelated-session",
        {"type": "response.elicitation_stale", "elicitation_id": "elicit_stale"},
    )
    assert elicitation_armed(notifier, "elicit_stale")
    assert pending_elicitations.discard_stale(child.id, event) is True
    for _ in range(10):
        await asyncio.sleep(0)

    assert len(dispatch.calls) == 1
    assert not elicitation_armed(notifier, "elicit_stale")


@pytest.mark.asyncio
async def test_resolution_notice_states_decline_verdict(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A declined block's resolution notice names the decline verbatim.

    The fabricated-approval bug: the gate was DECLINED but a bare
    "resolved" notice let the parent agent narrate "Approved" into the
    durable transcript. The verdict must ride the notice itself, in
    words an agent cannot misread.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:gate", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_shell"))
    await _wait_for_calls(dispatch, expected=1)
    _observe(notifier, child.id, _resolved_event("elicit_shell", action="decline"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert "(action: decline — NOT approved)" in resolution.notice


@pytest.mark.asyncio
async def test_resolution_notice_states_accept_verdict(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    An accepted block's resolution notice records the acceptance.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:ok", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_ok"))
    await _wait_for_calls(dispatch, expected=1)
    _observe(notifier, child.id, _resolved_event("elicit_ok", action="accept"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert "(action: accept)" in resolution.notice
    assert "NOT approved" not in resolution.notice


@pytest.mark.asyncio
async def test_resolution_notice_without_verdict_says_not_approved(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A resolution with no recorded verdict cannot be read as approval.

    Timeouts, severed waits, and older runners publish resolved events
    without ``action``; the notice must state the fail-closed reading
    instead of leaving the agent to guess — silence here is exactly how
    the fabricated narration happened. A malformed action value is
    treated the same way as a missing one.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:no-verdict", parent_conversation_id=parent.id
    )
    for action in (None, "maybe"):
        dispatch = _RecordingDispatch()
        notifier = SubagentBlockNotifier(
            conversation_store=conv_store,
            wake_dispatch=dispatch,
            loop=asyncio.get_event_loop(),
        )
        elicitation_id = "elicit_no_verdict" if action is None else "elicit_bad_verdict"

        _observe(notifier, child.id, _request_event(elicitation_id))
        await _wait_for_calls(dispatch, expected=1)
        _observe(notifier, child.id, _resolved_event(elicitation_id, action=action))
        await _wait_for_calls(dispatch, expected=2)

        resolution = dispatch.calls[1]
        assert "no human verdict recorded" in resolution.notice
        assert "NOT approved" in resolution.notice


class _ResolveDuringDispatch:
    """
    Dispatch double that resolves the block while its wake is in flight.

    Models the human answering the mirrored card in the instant the block
    notice is being delivered — the tightest race against the resolution
    signal. Real stub (not MagicMock) so unexpected extra calls surface.

    :ivar calls: Every recorded invocation, in order.
    :ivar notifier: Set by the test after construction (the double needs
        the notifier to inject the resolve).
    :ivar child_session_id: Session id to publish the resolve on.
    :ivar elicitation_id: Correlation id to resolve.
    """

    def __init__(self) -> None:
        self.calls: list[_CapturedWake] = []
        self.notifier: SubagentBlockNotifier | None = None
        self.child_session_id: str | None = None
        self.elicitation_id: str | None = None

    async def __call__(self, parent_id: str, child: Conversation, notice: str, guard: Any) -> bool:
        """
        Record the call; on the first (block) delivery, inject the resolve.

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``True`` (delivery confirmed).
        """
        self.calls.append(_CapturedWake(parent_id=parent_id, child_id=child.id, notice=notice))
        if len(self.calls) == 1:
            assert self.notifier is not None
            assert self.child_session_id is not None
            assert self.elicitation_id is not None
            _observe(self.notifier, self.child_session_id, _resolved_event(self.elicitation_id))
        return True


@pytest.mark.asyncio
async def test_resolve_racing_inflight_wake_still_sends_resolution_notice(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A resolve landing while the block notice is mid-delivery is not lost.

    The handler registers its resolve signal BEFORE dispatching; if it
    registered after, a resolve arriving during the dispatch would find
    no signal and the delivered block notice would dangle forever.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:race-resolve", parent_conversation_id=parent.id
    )
    dispatch = _ResolveDuringDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    dispatch.notifier = notifier
    dispatch.child_session_id = child.id
    dispatch.elicitation_id = "elicit_midflight"

    _observe(notifier, child.id, _request_event("elicit_midflight"))
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while len(dispatch.calls) < 2:
        assert asyncio.get_event_loop().time() < deadline, (
            f"expected the resolution notice to follow the raced block wake; "
            f"got {len(dispatch.calls)} call(s)"
        )
        await asyncio.sleep(0)

    # Block notice + resolution notice, despite the resolve landing
    # inside the block dispatch itself.
    assert len(dispatch.calls) == 2
    assert "blocked awaiting human approval" in dispatch.calls[0].notice
    assert "has been resolved" in dispatch.calls[1].notice


@pytest.mark.asyncio
async def test_no_resolution_notice_after_failed_wake(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A block whose wake never delivered gets no resolution notice.

    The resolution notice exists to close the loop on a notice the parent
    actually received; sending one after an exhausted delivery failure
    would reference a block notice that never landed.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:fail", parent_conversation_id=parent.id
    )
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep)
    dispatch = _RecordingDispatch(fail_with=RuntimeError("runner unroutable"))
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_fail"))
    # 3 = 1 attempt + 2 retries, all raising; then the arm is released.
    await _wait_for_calls(dispatch, expected=3)
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while elicitation_armed(notifier, "elicit_fail"):
        assert asyncio.get_event_loop().time() < deadline, "arm never released after failure"
        await asyncio.sleep(0)

    _observe(notifier, child.id, _resolved_event("elicit_fail"))
    for _ in range(10):
        await asyncio.sleep(0)

    # Still exactly the 3 failed block attempts — no resolution notice
    # was dispatched for a wake that never reached the parent.
    assert len(dispatch.calls) == 3
    assert all("has been resolved" not in call.notice for call in dispatch.calls)


@pytest.mark.asyncio
async def test_observe_distinct_ids_each_fire_once(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Two distinct blocks on the same child each wake the parent once.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:multi", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, _request_event("elicit_a", message="approve A"))
    _observe(notifier, child.id, _request_event("elicit_b", message="approve B"))
    await _wait_for_calls(dispatch, expected=2)

    # Per-id debounce: a multi-step approval chain surfaces each step.
    # 1 instead of 2 would mean both ids shared one slot. Differing reason
    # text proves each prompt came through with its own payload.
    assert len(dispatch.calls) == 2
    notices = {call.notice for call in dispatch.calls}
    assert any("approve A" in n for n in notices)
    assert any("approve B" in n for n in notices)


@pytest.mark.asyncio
async def test_observe_ignores_non_blocking_request(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A child's non-blocking question does not wake the parent, since the child keeps working.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:async", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    question = _request_event("elicit_question", message="Codex needs input")
    question["params"]["is_blocking"] = False

    _observe(notifier, child.id, question)
    assert not elicitation_armed(notifier, "elicit_question")
    _observe(notifier, child.id, _request_event("elicit_approval", message="approve B"))
    await _wait_for_calls(dispatch, expected=1)

    assert len(dispatch.calls) == 1
    assert "approve B" in dispatch.calls[0].notice


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["offered", "passed", "unanswered"])
async def test_approval_triage_owns_delivery(conv_store: SqlAlchemyConversationStore, state: str):
    parent = conv_store.create_conversation(title="parent")
    child = conv_store.create_conversation(title="child", parent_conversation_id=parent.id)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(conv_store, dispatch, asyncio.get_running_loop())
    request = _request_event("elicit_approval", message="approve the parent's offer")
    request["params"]["triage"] = {"mode": "answer", "state": state}

    for _ in range(3):
        _observe(notifier, child.id, request)
    assert not elicitation_armed(notifier, "elicit_approval")
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_wake_targets_only_recorded_parent_not_other_trees(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Multi-user safety: a block wakes ONLY its own recorded parent.

    Sub-agents inherit their parent's owner, so resolving the wake
    target purely from ``parent_conversation_id`` keeps every wake
    inside one owner's tree. This builds two independent trees (standing
    in for two users) and proves a block in tree A dispatches solely to
    tree A's parent — never to tree B's parent or any other session. A
    regression that broadcast the prompt or mis-resolved the parent (the
    cross-user leak reviewers flagged on the stream-mirror
    approach) would surface here as an extra or wrong dispatch target.
    """
    parent_a = conv_store.create_conversation(kind="default", title="alice-root")
    child_a = conv_store.create_conversation(
        kind="sub_agent", title="codex:a", parent_conversation_id=parent_a.id
    )
    parent_b = conv_store.create_conversation(kind="default", title="bob-root")
    conv_store.create_conversation(
        kind="sub_agent", title="codex:b", parent_conversation_id=parent_b.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child_a.id, _request_event("elicit_tree_a"))
    await _wait_for_calls(dispatch, expected=1)
    # Yield so any stray second dispatch (e.g. a broadcast bug) surfaces
    # before we assert the single-target invariant.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Exactly one dispatch, to tree A's parent only. parent_b must never
    # be a target: the wake follows the recorded parent link and cannot
    # cross into another owner's tree.
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0].parent_id == parent_a.id
    assert all(call.parent_id != parent_b.id for call in dispatch.calls)


@pytest.mark.asyncio
async def test_observe_ignores_non_elicitation_events(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Other event types on the publish path do not wake.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:noise", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, child.id, {"type": "response.output_text.delta", "delta": "hi"})
    _observe(notifier, child.id, {"type": "session.status", "status": "running"})
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # No wake for non-elicitation events — the observer is on the hot
    # publish path and must filter cleanly. A stray wake here would
    # spam the parent on every text delta.
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_ignores_async_question_events(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    An async question card is not a block: it never wakes the parent.

    Async cards answer outside the asking turn and are scoped to their
    own session, so the parent must not be told a child is blocked and
    the debounce must not arm for them.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:asks", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    event = _request_event("elicit_async_question", "Agent has questions")
    event["params"]["async_kind"] = "question"

    _observe(notifier, child.id, event)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert dispatch.calls == []
    assert elicitation_armed(notifier, "elicit_async_question") is False


@pytest.mark.asyncio
async def test_observe_ignores_async_approval_events(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    An async approval card is not a block: it never wakes the parent.

    The card is mirrored into ancestor chats for the human and the child
    keeps working, so there is nothing to escalate and the debounce must
    not arm.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:auth-fix", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    event = _request_event("elicit_async_approval", "pnpm vitest run")
    event["params"]["async_kind"] = "approval"
    event["params"]["approval_ref"] = "a123456"

    _observe(notifier, child.id, event)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert dispatch.calls == []
    assert elicitation_armed(notifier, "elicit_async_approval") is False


@pytest.mark.asyncio
async def test_observe_retries_then_releases_arm_when_dispatch_raises(
    conv_store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A dispatch that always raises is retried, logged, and releases the arm.

    The publish path must not crash (the exception is caught inside the
    handler, not propagated back into ``observe``). A raising dispatch is a
    failed delivery: it is retried up to the bounded ceiling, each failure is
    logged with its traceback, and after exhaustion the per-block arm is
    released so the block is not silenced forever.
    """
    # No-op the retry backoff so the test is fast and deterministic (rule 14:
    # patch the module's own _sleep helper, never the global asyncio.sleep).
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep, raising=True)
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:fail", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch(fail_with=RuntimeError("transport down"))
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    expected_attempts = 1 + subagent_block_notifier._WAKE_RETRIES
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.subagent_block_notifier"):
        _observe(notifier, child.id, _request_event("elicit_fail"))
        await _wait_for_calls(dispatch, expected=expected_attempts)
        # Yield so the handler unwinds (final release + summary log) after the
        # last failing attempt completes.
        for _ in range(5):
            await asyncio.sleep(0)

    # Every attempt ran (1 initial + the retries): the exception was caught and
    # retried, never propagated back through observe() — if it had, it would
    # break every other consumer on the record_publish publish path.
    assert len(dispatch.calls) == expected_attempts
    # Each raising attempt was logged with its traceback — a non-transport
    # failure (a bug, a store error) must be debuggable, not silently dropped.
    raise_logs = [r for r in caplog.records if "wake dispatch raised" in r.getMessage()]
    assert len(raise_logs) == expected_attempts
    assert all(r.exc_info is not None for r in raise_logs)
    assert isinstance(raise_logs[0].exc_info[1], RuntimeError)
    # Arm released after exhaustion: an always-failing delivery must NOT leave
    # the block permanently debounced — a non-empty set here means a later
    # re-publish would be silently dropped (the exact regression this guards against).
    assert elicitation_armed(notifier, "elicit_fail") is False


@pytest.mark.asyncio
async def test_failed_dispatch_releases_arm_so_republish_re_fires(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failed wake releases the arm; the next publish of that id re-dispatches.

    This is the regression guard. The parent's runner is briefly
    unroutable exactly when a child blocks (reconnect/relaunch), so the first
    wake dispatch returns ``False`` (not delivered). The notifier must then
    *release* the per-block debounce arm so that when the same elicitation is
    published again (the SSE chokepoint re-emits it, or the next poll re-fires
    it) the wake is re-attempted — and this time the runner is back, so the
    dispatch succeeds and the parent is finally told.

    Drives everything through the production publish vehicle
    (``record_publish`` → registered observer → notifier) and asserts only on
    observable state: the dispatch call log and the arm. With the fix reverted
    (arm armed before scheduling, never released on failure), the first failed
    dispatch leaves the arm stuck, the second ``record_publish`` is debounced
    away, ``dispatch.calls`` stays at length 1, and this test goes red.
    """
    # _WAKE_RETRIES = 0 isolates the *re-publish re-fire* path from the
    # in-handler retry (separately covered above): each publish makes exactly
    # one dispatch attempt, so call #1 is the failed block and call #2 is the
    # re-publish. _sleep is also stubbed defensively in case the ceiling moves.
    monkeypatch.setattr(subagent_block_notifier, "_WAKE_RETRIES", 0, raising=True)
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep, raising=True)

    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:retry", parent_conversation_id=parent.id
    )
    dispatch = _FailThenSucceedDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    pending_elicitations.set_elicitation_observer(notifier.observe)

    event = _request_event("elicit_retry", message="Codex wants to run 'git fetch'")

    # First publish: runner unroutable → dispatch returns False.
    pending_elicitations.record_publish(child.id, event)
    await _wait_for_calls(dispatch, expected=1)
    # Yield so handle_request unwinds and releases the arm after the failure.
    for _ in range(5):
        await asyncio.sleep(0)

    # The failed delivery was attempted exactly once so far, against the parent.
    # A different count would mean the single-attempt assumption (_WAKE_RETRIES=0)
    # broke and the rest of the test no longer isolates the re-publish path.
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0].parent_id == parent.id
    # THE FIX: the arm was released after the failed dispatch. If it were still
    # held (the bug), the re-publish below would be debounced and never re-fire.
    assert elicitation_armed(notifier, "elicit_retry") is False

    # Re-publish the SAME elicitation id (runner has since rebound). Because the
    # arm was released, this is NOT debounced — it schedules a fresh wake.
    pending_elicitations.record_publish(child.id, event)
    await _wait_for_calls(dispatch, expected=2)
    for _ in range(5):
        await asyncio.sleep(0)

    # Re-dispatched: 2, not 1. A stuck arm (reverted fix) would debounce the
    # re-publish and leave this at 1 — the parent never learns of the block.
    assert len(dispatch.calls) == 2
    assert dispatch.calls[1].parent_id == parent.id
    # The redelivered notice still names the child + carries the approval
    # reason — proving the re-fire carried the real payload, not an empty wake.
    assert "sub-agent retry is blocked awaiting human approval" in dispatch.calls[1].notice
    assert "git fetch" in dispatch.calls[1].notice
    # Arm now HELD: the second dispatch confirmed delivery (returned True), so
    # the success debounce is intact — a third publish of this id would be
    # suppressed. This proves the release is failure-specific, not unconditional.
    assert elicitation_armed(notifier, "elicit_retry") is True


@pytest.mark.asyncio
async def test_handle_request_skips_stale_wake_when_block_resolved(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    The handler re-checks the debounce slot and skips a now-stale wake.

    Models the race where a block resolves while the (off-loop) parent
    lookup is in flight: ``observe`` arms the slot on the request and clears
    it on the resolve — both synchronously on the publish path — and only
    then does the scheduled handler run. ``handle_request`` is awaited
    directly here (it is the notifier's public entry point for one request)
    so the assertion does not depend on loop-scheduling timing: with the
    slot already cleared, the handler must not wake the parent for a block
    that no longer exists.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:race", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    event = _request_event("elicit_race")

    # Arm the slot as a real request would, then clear it as its resolve
    # would — both synchronous, with no await between, so the resolve
    # deterministically lands before the handler proceeds.
    _observe(notifier, child.id, event)
    _observe(notifier, child.id, _resolved_event("elicit_race"))

    # Drive the handler to completion directly — deterministic, no reliance
    # on how many loop turns the auto-scheduled handler's lookup takes.
    await notifier.handle_request(child.id, event)
    # Drain the handler observe() auto-scheduled; it sees the same cleared
    # slot and likewise skips (so it never adds a call either).
    for _ in range(5):
        await asyncio.sleep(0)

    # Zero wakes: the handler's re-check saw the cleared slot and skipped.
    # Without that re-check the stale wake would fire — 1, not 0. (Re-arm
    # after resolve is covered by test_observe_re_arms_after_resolved_event.)
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_no_op_when_child_conversation_missing(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A request for an unknown conversation id is silently ignored.
    """
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    _observe(notifier, "1d0b12236c77f69f5073a53583de1a3f", _request_event("elicit_ghost"))
    # Yield a few times to surface any dispatch that might fire from a
    # mis-handled missing-conv case.
    for _ in range(4):
        await asyncio.sleep(0)

    # Cleanly absorbed: no wake, no exception. A KeyError or AttributeError
    # here would be a regression in the get_conversation None-guard.
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_ignores_invalid_elicitation_id(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A malformed elicitation_id is dropped without a wake.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:badid", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    # Empty id and non-string id are both invalid.
    _observe(notifier, child.id, {"type": "response.elicitation_request", "elicitation_id": ""})
    _observe(notifier, child.id, {"type": "response.elicitation_request", "elicitation_id": None})
    for _ in range(4):
        await asyncio.sleep(0)

    # Without a usable id, the debounce can never be cleared by a
    # later resolved event — so the safe path is not to wake at all.
    assert dispatch.calls == []


def test_block_reason_truncates_long_messages() -> None:
    """
    The reason echoed into the notice is bounded so a verbose prompt
    cannot bloat the parent's wake message.
    """
    long_msg = "x" * 500
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_long",
        "params": {"message": long_msg},
    }
    reason = _block_reason(event)
    assert reason is not None
    # 200-char ceiling per ``_REASON_MAX_CHARS``; ellipsis sentinel
    # signals that the reason was truncated rather than complete.
    assert len(reason) <= 200
    assert reason.endswith("…")


def test_block_reason_returns_none_for_missing_message() -> None:
    """
    An event with no ``params.message`` projects to ``None`` so the
    notice falls back to its message-less form.
    """
    assert _block_reason({"type": "response.elicitation_request"}) is None
    assert _block_reason({"params": {}}) is None
    assert _block_reason({"params": {"message": "   "}}) is None


def _make_conv(*, id: str, title: str | None) -> Conversation:
    """
    Build a minimal :class:`Conversation` for the label projector tests.

    The ``Conversation`` dataclass requires ``created_at`` /
    ``updated_at`` / ``root_conversation_id`` so this helper supplies
    plausible values for the ones the projector doesn't read.

    :param id: Conversation id, e.g. ``"8af356d908005a65f872c246158c6293"``.
    :param title: Title to project, e.g. ``"codex:auth-refactor"`` or
        ``None``.
    :returns: A :class:`Conversation`.
    """
    return Conversation(
        id=id,
        created_at=0,
        updated_at=0,
        root_conversation_id=id,
        title=title,
        kind="sub_agent",
        agent_id="d7a89f58205a70539a16fa4b7bd06270",
        labels={},
    )


def test_child_label_handles_named_subagent_title() -> None:
    """
    A standard ``"<agent>:<title>"`` titles project to ``"<agent>/<title>"``.
    """
    conv = _make_conv(id="8af356d908005a65f872c246158c6293", title="codex:auth-refactor")
    assert _child_label(conv) == "codex/auth-refactor"


def test_child_label_falls_back_to_id_for_titleless_session() -> None:
    """
    A conversation with no title labels by id so the notice always
    names something the parent agent can act on.
    """
    conv = _make_conv(id="fd996830e1375c7af31f7164fdab4de0", title="")
    assert _child_label(conv) == "fd996830e1375c7af31f7164fdab4de0"


def test_format_block_notice_lists_all_questions_and_options() -> None:
    """
    A question-card block notice carries every question and its options.

    The parent must see the real choices the human is deciding between;
    the full list rides the notice, with no 200-char cut.
    """
    conv = _make_conv(id="8af356d908005a65f872c246158c6293", title="codex:quiz")
    long_question = (
        "Which database should the worker target for the nightly backfill job in production?"
    )
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_quiz",
        "params": {
            "mode": "form",
            "message": "Claude wants to call **AskUserQuestion**",
            "tool_name": "AskUserQuestion",
            "ask_user_question": {
                "questions": [
                    {
                        "question": long_question,
                        "header": "Database",
                        "options": [{"label": "postgres"}, {"label": "sqlite"}],
                        "multiSelect": False,
                    },
                    {
                        "question": "Which region?",
                        "header": "",
                        "options": [{"label": "us-east"}, {"label": "eu-west"}],
                        "multiSelect": True,
                    },
                ]
            },
        },
    }

    notice = _format_block_notice(conv, event)

    assert f"{long_question} (postgres / sqlite)" in notice
    assert "Which region? (us-east / eu-west)" in notice
    assert "…" not in notice


def test_block_reason_prefers_a_bounded_command_over_the_preview() -> None:
    long_command = "pnpm exec vitest run " + "x" * 1500
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_cmd",
        "params": {
            "message": "Claude wants to call **Bash**",
            "tool_name": "Bash",
            "content_preview": f'Bash({{"command":"{long_command[:100]}…"}})',
            "command": long_command,
        },
    }

    assert _block_reason(event) == long_command[:199] + "…"


@pytest.mark.parametrize(
    "params",
    [
        {"tool_name": "Tool" * 100},
        {"tool_name": "Tool", "content_preview": "x" * 1000},
        {"content_preview": "x" * 1000},
        {"ask_user_question": {"questions": [{"question": "x" * 1000}]}},
    ],
)
def test_block_reason_caps_every_action_branch(params: dict[str, Any]) -> None:
    reason = _block_reason({"params": params})
    assert reason is not None
    assert len(reason) <= 200
    assert reason.endswith("…")


def test_block_reason_summarizes_mcp_metadata_before_raw_command() -> None:
    params = {
        "server_name": "image-provider",
        "command": '{"ref_image":"' + "A" * 10000 + '"}',
        "content_preview": "raw request",
        "_meta": {
            "codex_approval_kind": "mcp_tool_call",
            "tool_name": "img2img",
            "tool_params": {"ref_image": "iVBOR" + "A" * 10000, "prompt": "Green tie"},
        },
    }
    assert _block_reason({"params": params}) == (
        'image-provider.img2img(ref_image=<omitted>, prompt="Green tie")'
    )


def test_format_block_notice_annotates_source_with_agent_host_and_cwd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The notice names the child's resolved agent, host and cwd.

    The notifier is armed with the child's original (unstamped) event, so
    it resolves the source itself; the resolver's agent and host join the
    child label, and the action's cwd is appended.
    """
    monkeypatch.setattr(
        session_helpers,
        "_elicitation_source_resolver",
        lambda conv: {"agent": "Claude Code", "host": "laptop"},
    )
    conv = _make_conv(id="8af356d908005a65f872c246158c6293", title="codex:auth-fix")
    event = _request_event("elicit_source", "Run the tests")
    event["params"]["cwd"] = "/repo/worktree"

    notice = _format_block_notice(conv, event)

    assert (
        "sub-agent auth-fix (Claude Code @ laptop, /repo/worktree) is blocked "
        "awaiting human approval: Run the tests." in notice
    )


@pytest.mark.asyncio
async def test_foreign_turn_sender_recipient_gets_sender_wording(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """A verified foreign sender is woken instead of the parent, with sender wording."""
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:peerwork", parent_conversation_id=parent.id
    )
    sender = conv_store.create_conversation(kind="default", title="sender")
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
        foreign_turn_sender=lambda _child: sender.id,
    )

    _observe(notifier, child.id, _request_event("elicit_peer", message="Run rm -rf?"))
    await _wait_for_calls(dispatch, expected=1)

    block = dispatch.calls[0]
    assert block.parent_id == sender.id
    assert block.notice == "[System: The session handling your peer message is blocked.]"
    # The sender's chat never mirrors the child's approval card.
    assert "mirrored into this conversation" not in block.notice

    _observe(notifier, child.id, _resolved_event("elicit_peer", action="accept"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert resolution.parent_id == sender.id
    assert (
        resolution.notice
        == "[System: The session handling your peer message is no longer blocked.]"
    )


@pytest.mark.asyncio
async def test_foreign_turn_sender_none_uses_parent(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """No verified foreign sender means today's parent target and wording."""
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:own", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
        foreign_turn_sender=lambda _child: None,
    )

    _observe(notifier, child.id, _request_event("elicit_own", message="Run rm -rf?"))
    await _wait_for_calls(dispatch, expected=1)

    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    assert "mirrored into this conversation" in call.notice


@pytest.mark.asyncio
async def test_foreign_turn_sender_raises_uses_parent(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """A raising resolver falls back to the parent, never crashing the wake."""
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:boom", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()

    def _boom(_child: Conversation) -> str | None:
        raise RuntimeError("store down")

    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
        foreign_turn_sender=_boom,
    )

    _observe(notifier, child.id, _request_event("elicit_boom", message="Run rm -rf?"))
    await _wait_for_calls(dispatch, expected=1)

    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    assert "mirrored into this conversation" in call.notice


@pytest_asyncio.fixture
async def peer_store(tmp_path: Path) -> AsyncIterator[SqlAlchemyPeerMessageStore]:
    """Per-test SQLite-backed peer record store."""
    yield SqlAlchemyPeerMessageStore(f"sqlite:///{tmp_path / 'peers.db'}")


def _seed_foreign_envelope(
    conv_store: SqlAlchemyConversationStore,
    peer_store: SqlAlchemyPeerMessageStore,
    child_id: str,
) -> str:
    """Append a verified foreign envelope as the child's newest input."""
    sender = conv_store.create_conversation(kind="default", title="sender")
    record = peer_store.create(
        SessionPeerMessage(
            id=uuid4().hex,
            sender_session_id=sender.id,
            receiver_session_id=child_id,
            ref="ref-1",
            text="do the thing",
            state="delivered",
            created_at=1,
            expires_at=2,
        )
    )
    envelope = format_peer_envelope(
        sender_session_id=sender.id,
        sender_title="Sender",
        sender_agent_name="claude",
        sender_project_id=None,
        ref="ref-1",
        peer_id=record.id,
        text="do the thing",
    )
    conv_store.append(
        child_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-1",
                data=MessageData(role="user", content=[{"type": "input_text", "text": envelope}]),
            )
        ],
    )
    return sender.id


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_on", [True, False], ids=["peer-on", "peer-off"])
async def test_configured_notifier_routes_notices_by_turn_origin(
    conv_store: SqlAlchemyConversationStore,
    peer_store: SqlAlchemyPeerMessageStore,
    monkeypatch: pytest.MonkeyPatch,
    peer_on: bool,
) -> None:
    """The wired resolver sends a foreign turn's notices to its sender.

    Flag on with a child whose newest input is a verified foreign envelope:
    the block notice and its resolution go to the sender. Flag off: to the
    parent. No injected lambda — the server wiring builds the resolver from
    the real conversation and peer stores.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:peerwork", parent_conversation_id=parent.id
    )
    sender_id = _seed_foreign_envelope(conv_store, peer_store, child.id)

    recipients: list[str] = []
    fired = asyncio.Event()
    sentinel_client = object()

    async def _fake_get_runner_client(session_id: str, runner_router: Any) -> object:
        return sentinel_client

    async def _record_dispatch(
        session_id: str,
        conv: Conversation,
        body: SessionEventInput,
        conversation_store: SqlAlchemyConversationStore,
        runner_client: object,
        *,
        agent_name: str | None = None,
        file_store: Any | None = None,
        artifact_store: Any | None = None,
        has_mcp_servers: bool = False,
        runner_router: Any | None = None,
        before_forward: Any = None,
        agent_revision: str | None = None,
    ) -> Any:
        assert before_forward is not None
        await before_forward()
        recipients.append(session_id)
        fired.set()
        return sessions_module._SessionEventDispatchResult(item_id="item_wake", pending_id=None)

    monkeypatch.setattr(sessions_module, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(sessions_module, "_dispatch_session_event_to_runner", _record_dispatch)

    flags = FeatureFlags(frozenset({Feature.SESSION_PEER_MESSAGING}) if peer_on else frozenset())
    uninstall = sessions_module.configure_subagent_block_notifier(
        conv_store, None, peer_message_store=peer_store, feature_flags=flags
    )
    try:
        pending_elicitations.record_publish(
            child.id, _request_event("elicit_peer", message="Codex wants to run 'git fetch'")
        )
        await asyncio.wait_for(fired.wait(), timeout=2.0)
        fired.clear()
        pending_elicitations.record_publish(
            child.id, _resolved_event("elicit_peer", action="accept")
        )
        await asyncio.wait_for(fired.wait(), timeout=2.0)
    finally:
        uninstall()

    expected = sender_id if peer_on else parent.id
    assert recipients == [expected, expected]
