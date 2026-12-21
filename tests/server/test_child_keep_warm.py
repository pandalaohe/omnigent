"""Unit tests for :class:`~omnigent.server.child_keep_warm.ChildKeepWarmSweeper`.

Fakes for the control forward, host gate, liveness lookup, notifications,
clock and preferences store; a real SQLAlchemy conversation store (per-test
sqlite, from the ``db_uri`` fixture) so labels round-trip and the candidate
query runs for real. Every test drives ``_tick`` directly; label timestamps
are seeded relative to a base wall-clock now and the clock advances only by
minutes.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.runtime import pending_elicitations
from omnigent.runtime import session_stream as runtime_session_stream
from omnigent.server import child_keep_warm, session_live_state
from omnigent.server import session_collab as collab
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.child_keep_warm import (
    ARCHIVE_EXEMPT_SINCE_LABEL,
    ARCHIVE_REASON_LABEL,
    ARCHIVED_BY_LABEL,
    KEEP_WARM_LABEL,
    KEEP_WARM_STATS_LABEL,
    LAST_CACHE_LABEL,
    ChildKeepWarmSweeper,
    cold_after_for_agent,
    keep_warm_status_from_labels,
    warm_state_for_labels,
    warm_state_from_label,
)
from omnigent.server.routes._sessions import helpers as helpers_module
from omnigent.server.routes._sessions.helpers import SessionLiveness
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.server.session_overrides import AGENT_TEMPLATE_ID_LABEL
from omnigent.server.user_preferences_store import (
    AgentKeepWarm,
    KeepWarmSettings,
    read_keep_warm_settings,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import Host
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.test_quota_stop_lines import stop_env as stop_env

pytestmark = pytest.mark.asyncio

_CLAUDE_INTERVAL_S = 3300
_CODEX_INTERVAL_S = 1500
_MAX_S = 14400
_SLACK_S = 300
_WRAPPER_LABEL_KEY = "omnigent.wrapper"
_MIRRORED_CLAUDE_WRAPPER = "claude-code-native-ui-subagent"
_MIRRORED_CODEX_WRAPPER = "codex-native-ui-subagent"
_HOST_ID = "0123456789abcdef0123456789abcdef"
_CLAUDE_AGENT = "c0ffee" * 5 + "c0"
_CODEX_AGENT = "badcad" * 5 + "ba"
_CLAUDE_SDK_AGENT = "decafe" * 5 + "de"


# ── Fakes ────────────────────────────────────────────────


class _Clock:
    """Injectable epoch-seconds clock."""

    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Forward:
    """Records forwarded controls; scriptable acceptance or exception."""

    def __init__(self) -> None:
        self.accepted: bool = True
        self.raises: BaseException | None = None
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, session_id: str, body: dict[str, Any]) -> bool:
        self.calls.append({"session_id": session_id, "body": body})
        if self.raises is not None:
            raise self.raises
        return self.accepted

    def pings(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["body"]["type"] == "keep_warm_ping"]

    def touches(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["body"]["type"] == "keep_warm_touch"]


class _Liveness:
    """Every looked-up session reports the scripted runner reachability."""

    def __init__(self, runner_online: bool = True) -> None:
        self.runner_online = runner_online
        self.host_online: bool | None = None
        self.calls: list[list[str]] = []

    def __call__(self, session_ids: list[str]) -> dict[str, SessionLiveness]:
        self.calls.append(list(session_ids))
        return {
            session_id: SessionLiveness(
                runner_online=self.runner_online,
                host_online=self.host_online,
            )
            for session_id in session_ids
        }


class _HostOk:
    """Scripted host-liveness-plus-capability gate."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def __call__(self, _conv: Conversation) -> bool:
        return self.ok


class _Notices:
    """Records ``notify_line`` calls."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    async def __call__(self, parent_id: str, line: str) -> None:
        self.lines.append((parent_id, line))


class _Prefs:
    """Preferences store whose single owner envelope is scripted.

    ``gate`` blocks ``get`` (called in a worker thread) until a test releases
    it, so two coroutines can be raced through the sweeper's session lock;
    ``entered`` signals the first blocked read.
    """

    def __init__(self, keep_warm: dict[str, Any] | None = None) -> None:
        self.keep_warm = keep_warm
        self.collab: dict[str, Any] | None = None
        self.archive: dict[str, Any] | None = None
        self.patches: list[tuple[str, str, dict[str, Any]]] = []
        self.gate: threading.Event | None = None
        self.entered: threading.Event | None = None

    def get(self, _owner: str) -> dict[str, Any] | None:
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:
            self.gate.wait(30)
        settings: dict[str, Any] = {}
        if self.keep_warm is not None:
            settings["keep_warm"] = self.keep_warm
        if self.collab is not None:
            settings["session_collab"] = self.collab
        if self.archive is not None:
            settings["worktree_archive"] = self.archive
        return {"settings": settings} if settings else None

    def patch_namespace(self, owner: str, namespace: str, value: dict[str, Any]) -> None:
        self.patches.append((owner, namespace, value))
        if namespace == "keep_warm" and isinstance(value, dict):
            self.keep_warm = value


class _AgentListStore:
    """Agent store whose paged listing fails a scripted number of times."""

    def __init__(self, agents: list[Any], failures: int = 0) -> None:
        self.agents = list(agents)
        self.failures = failures
        self.calls = 0

    def list(self, *, limit: int, after: str | None = None) -> Any:
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("agent store unavailable")
        return SimpleNamespace(data=list(self.agents), has_more=False, last_id=None)


class _FakeAgentCache:
    """Agent cache whose loads all resolve to one scripted harness."""

    def __init__(self, harness: str = "claude-native") -> None:
        self.harness = harness

    def load(self, agent_id: str, bundle_location: str, *, expand_env: bool) -> Any:
        executor = SimpleNamespace(config={"harness": self.harness}, type="native")
        return SimpleNamespace(spec=SimpleNamespace(executor=executor))


class _HarnessByAgentCache:
    """Agent cache resolving each agent id to its own scripted harness."""

    def __init__(self, harness_by_agent: dict[str, str]) -> None:
        self._harness_by_agent = harness_by_agent

    def load(self, agent_id: str, bundle_location: str, *, expand_env: bool) -> Any:
        del bundle_location, expand_env
        harness = self._harness_by_agent.get(agent_id, "claude-native")
        executor = SimpleNamespace(config={"harness": harness}, type="native")
        return SimpleNamespace(spec=SimpleNamespace(executor=executor))


@dataclass
class _Harness:
    store: SqlAlchemyConversationStore
    now: int
    clock: _Clock
    forward: _Forward
    host_ok: _HostOk
    notices: _Notices
    published: list[tuple[str, str | None]]
    prefs: _Prefs
    liveness: _Liveness
    sweeper: ChildKeepWarmSweeper


@pytest.fixture(autouse=True)
def published(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Capture warm-state publishes instead of scheduling store reads."""
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        child_keep_warm,
        "_publish_child_status_to_parent",
        lambda session_id, status: calls.append((session_id, status)),
    )
    return calls


@pytest.fixture(autouse=True)
def _clean_pending_elicitations() -> Any:
    """Isolate the in-memory pending-elicitation index between tests."""
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


@pytest.fixture(autouse=True)
def _clean_session_live_state() -> Any:
    """Clear global stores leaked by app fixtures between sweeper tests."""
    from omnigent.runtime import _globals as runtime_globals

    session_live_state.configure(None)
    runtime_globals._agent_store = None
    try:
        yield
    finally:
        session_live_state.configure(None)
        runtime_globals._agent_store = None


@pytest.fixture
def harness(db_uri: str, published: list[tuple[str, str | None]]) -> _Harness:
    """A sweeper wired to fakes and a real per-test sqlite store."""
    store = SqlAlchemyConversationStore(db_uri)
    now = int(time.time())
    clock = _Clock(now)
    forward = _Forward()
    host_ok = _HostOk()
    notices = _Notices()
    prefs = _Prefs(
        {
            "agents": {
                _CLAUDE_AGENT: {"main": True, "child": True},
                _CODEX_AGENT: {"main": True, "child": True},
            },
            "hostOfflineArchiveSeconds": 14400,
        }
    )
    liveness = _Liveness()
    sweeper = ChildKeepWarmSweeper(
        conversation_store=store,
        permission_store=None,
        liveness_lookup=liveness,
        forward_control=forward,
        host_ok=host_ok,
        notify_line=notices,
        clock=clock,
    )
    sweeper._app = SimpleNamespace(state=SimpleNamespace(user_preferences_store=prefs))
    return _Harness(
        store=store,
        now=now,
        clock=clock,
        forward=forward,
        host_ok=host_ok,
        notices=notices,
        published=published,
        prefs=prefs,
        liveness=liveness,
        sweeper=sweeper,
    )


# ── Helpers ──────────────────────────────────────────────


def _label(**fields: Any) -> str:
    """Serialize a warm-state label from keyword fields."""
    return child_keep_warm._WarmState(**fields).to_label()


def _warm_label(
    *,
    t: int,
    u: int | None = None,
    c: int | None = None,
    w: int | None = None,
    p: int | None = None,
    a: str | None = None,
    f: int = 0,
    m: int = 0,
    b: int | list[int] | None = None,
    v: int | None = None,
    o: list[int] | None = None,
    r: bool = False,
    k: str | None = None,
    interval: int = _CLAUDE_INTERVAL_S,
) -> str:
    """A state = warm label with sensible defaults."""
    touch = t if u is None else u
    return _label(
        s="w",
        t=t,
        c=t if c is None else c,
        u=touch,
        p=p,
        a=a,
        f=f,
        m=m,
        b=b,
        v=v,
        o=o,
        r=r,
        k=k,
        w=touch + interval + _SLACK_S if w is None else w,
    )


def _read_label(harness: _Harness, session_id: str) -> child_keep_warm._WarmState | None:
    conv = harness.store.get_conversation(session_id)
    assert conv is not None
    return child_keep_warm._WarmState.parse(conv.labels.get(KEEP_WARM_LABEL))


def _read_stats(harness: _Harness, session_id: str) -> child_keep_warm._WarmStats:
    conv = harness.store.get_conversation(session_id)
    assert conv is not None
    return child_keep_warm._WarmStats.parse(conv.labels.get(KEEP_WARM_STATS_LABEL))


def _parent(
    harness: _Harness,
    *,
    host_id: str | None = None,
    workspace: str | None = None,
    live_status: str | None = "running",
) -> Conversation:
    conv = harness.store.create_conversation(title="parent", host_id=host_id, workspace=workspace)
    if live_status is not None:
        harness.store.set_session_live_status(conv.id, live_status)
    loaded = harness.store.get_conversation(conv.id)
    assert loaded is not None
    return loaded


def _child(
    harness: _Harness,
    parent_id: str,
    *,
    harness_override: str = "claude-native",
    agent_id: str = _CLAUDE_AGENT,
    labels: dict[str, str] | None = None,
    live_status: str | None = "idle",
    title: str = "researcher:task",
    sub_agent_name: str | None = None,
    running_since: int | None = None,
) -> Conversation:
    conv = harness.store.create_conversation(
        kind="sub_agent",
        title=title,
        parent_conversation_id=parent_id,
        agent_id=agent_id,
        harness_override=harness_override,
        sub_agent_name=sub_agent_name,
    )
    if live_status is not None:
        harness.store.set_session_live_status(conv.id, live_status)
    if running_since is not None:
        harness.store.set_labels(conv.id, {RUNNING_SINCE_LABEL_KEY: str(running_since)})
    if labels:
        harness.store.set_labels(conv.id, labels)
    loaded = harness.store.get_conversation(conv.id)
    assert loaded is not None
    return loaded


def _main(
    harness: _Harness,
    *,
    harness_override: str = "claude-native",
    agent_id: str | None = _CLAUDE_AGENT,
    labels: dict[str, str] | None = None,
    live_status: str | None = "idle",
    title: str = "main session",
    running_since: int | None = None,
) -> Conversation:
    conv = harness.store.create_conversation(
        title=title,
        agent_id=agent_id,
        harness_override=harness_override,
    )
    if live_status is not None:
        harness.store.set_session_live_status(conv.id, live_status)
    if running_since is not None:
        harness.store.set_labels(conv.id, {RUNNING_SINCE_LABEL_KEY: str(running_since)})
    if labels:
        harness.store.set_labels(conv.id, labels)
    loaded = harness.store.get_conversation(conv.id)
    assert loaded is not None
    return loaded


def _set_running_since(harness: _Harness, session_id: str, running_since: int) -> None:
    harness.store.set_labels(session_id, {RUNNING_SINCE_LABEL_KEY: str(running_since)})


def _set_last_cache(
    harness: _Harness, session_id: str, *, read: int, creation: int, observed_at: int
) -> None:
    harness.store.set_labels(session_id, {LAST_CACHE_LABEL: f"{read},{creation},{observed_at}"})


async def _tick(harness: _Harness) -> None:
    """Run one tick and let every spawned ping forward finish."""
    await harness.sweeper._tick()
    if harness.sweeper._ping_tasks:
        await asyncio.gather(*list(harness.sweeper._ping_tasks))


async def _settle(harness: _Harness, session_id: str, **fields: Any) -> str:
    """Settle the session's pending attempt with the given receipt fields."""
    state = _read_label(harness, session_id)
    assert state is not None and state.a is not None
    data: dict[str, Any] = {"attempt_id": state.a, "outcome": "ok"}
    data.update(fields)
    assert await harness.sweeper.settle_receipt(session_id, data) is True
    return state.a


# ── Ping channel and eligibility ─────────────────────────


async def test_due_main_session_is_pinged_and_the_label_carries_the_attempt(
    harness: _Harness,
) -> None:
    """Scenario 1: an idle main Claude session past 55 min gets one control ping."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["session_id"] == main.id
    body = pings[0]["body"]
    assert body["type"] == "keep_warm_ping"
    assert body["family"] == "claude"
    assert body["harness"] == "claude-native"
    state = _read_label(harness, main.id)
    assert state is not None
    assert state.s == "w" and state.p == harness.now
    assert state.a is not None and body["attempt_id"] == state.a
    # The ping never travels as a conversation message.
    items = harness.store.list_latest_message_items_for_conversations([main.id], 10)
    assert not any(items.values())


async def test_claude_sdk_main_session_is_pinged(harness: _Harness) -> None:
    """A top-level claude-sdk session gets a claude-family ping on the SDK harness."""
    u = harness.now - 55 * 60
    main = _main(
        harness,
        harness_override="claude-sdk",
        labels={KEEP_WARM_LABEL: _warm_label(t=u)},
        running_since=u,
    )

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["session_id"] == main.id
    body = pings[0]["body"]
    assert body["type"] == "keep_warm_ping"
    assert body["harness"] == "claude-sdk"
    assert body["family"] == "claude"


async def test_child_is_pinged_without_the_mother_present(harness: _Harness) -> None:
    """Scenario 2: no parent-presence gate — a long-idle mother changes nothing."""
    parent = _parent(harness, live_status="idle")
    harness.clock.now = harness.now + 3 * 3600
    now = harness.clock.now
    u = now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    harness.sweeper._tracked[child.id] = u + _CLAUDE_INTERVAL_S + _SLACK_S

    await _tick(harness)

    assert len(harness.forward.pings()) == 1
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "w" and state.a is not None


async def test_sync_prompt_pending_blocks_the_ping(harness: _Harness) -> None:
    """Scenario 3: an own pending elicitation without ``async_kind`` → no ping."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    pending_elicitations.record_publish(
        main.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_sync",
            "params": {"message": "Allow running 'make build'?"},
        },
    )

    await _tick(harness)

    assert harness.forward.pings() == []
    state = _read_label(harness, main.id)
    assert state is not None and state.a is None


async def test_async_card_and_mirrored_item_do_not_block_the_ping(harness: _Harness) -> None:
    """Scenario 4: an async card is not a synchronous prompt; mirrored items ignored."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    pending_elicitations.record_publish(
        main.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_async",
            "params": {"message": "Question", "async_kind": "question"},
        },
    )
    pending_elicitations.record_publish(
        main.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_mirrored",
            "params": {"message": "Mirrored", "target_session_id": "conv_other"},
        },
    )

    await _tick(harness)

    assert len(harness.forward.pings()) == 1
    # The cards stay pending — the ping does not touch them.
    assert pending_elicitations.count_for(main.id) == 2


async def test_host_without_the_capability_is_not_pinged(harness: _Harness) -> None:
    """Scenario 21: a host not advertising ``keep_warm_v1`` is ineligible."""
    harness.host_ok.ok = False
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, main.id)
    assert state is not None and state.a is None


async def test_peer_messaging_off_still_pings(harness: _Harness) -> None:
    """Scenario 19: no peer sweeper (``notify_line=None``) — pings still flow."""
    sweeper = ChildKeepWarmSweeper(
        conversation_store=harness.store,
        permission_store=None,
        liveness_lookup=harness.liveness,
        forward_control=harness.forward,
        host_ok=harness.host_ok,
        notify_line=None,
        clock=harness.clock,
    )
    sweeper._app = harness.sweeper._app
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await sweeper._tick()
    if sweeper._ping_tasks:
        await asyncio.gather(*list(sweeper._ping_tasks))

    assert len(harness.forward.pings()) == 1
    state = _read_label(harness, main.id)
    assert state is not None and state.a is not None


async def test_child_not_yet_due_is_not_pinged(harness: _Harness) -> None:
    """30 minutes into the Claude window nothing happens."""
    parent = _parent(harness)
    u = harness.now - 30 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, child.id)
    assert state is not None and state.p is None and state.a is None


async def test_codex_session_uses_the_shorter_interval(harness: _Harness) -> None:
    """A Codex session is due at 25 minutes, not 55."""
    u = harness.now - 25 * 60
    _main(
        harness,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, interval=_CODEX_INTERVAL_S)},
        running_since=u,
    )

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["body"]["family"] == "codex"
    assert pings[0]["body"]["harness"] == "codex-native"


async def test_keep_warm_uses_external_stop_exemption(harness: _Harness, stop_env) -> None:
    harness.sweeper._app = stop_env.app
    stop_env.prefs.patch_namespace(
        RESERVED_USER_LOCAL, "keep_warm", {"agents": {_CODEX_AGENT: {"child": True}}}
    )
    parent = _parent(harness, host_id=_HOST_ID, workspace="/opt/work/omnigent/fork/sample")
    due = harness.now - _CODEX_INTERVAL_S
    child = _child(
        harness,
        parent.id,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={KEEP_WARM_LABEL: _warm_label(t=due, interval=_CODEX_INTERVAL_S)},
        running_since=due,
    )

    await _tick(harness)
    assert harness.forward.calls == []

    stop_env.value["externalAdmission"] = [
        {"host": _HOST_ID, "agent": _CODEX_AGENT, "admittedByRouter": True}
    ]
    stop_env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        stop_env.value,
        stop_env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    await _tick(harness)
    (ping,) = harness.forward.pings()
    assert ping["session_id"] == child.id
    assert ping["body"]["harness"] == "codex-native"


async def test_codex_sdk_session_is_pinged_with_its_own_harness(harness: _Harness) -> None:
    """The SDK Codex harness shares the family and interval, on its own harness id."""
    u = harness.now - 25 * 60
    session = _main(
        harness,
        harness_override="codex",
        agent_id=_CODEX_AGENT,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, interval=_CODEX_INTERVAL_S)},
        running_since=u,
    )

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["session_id"] == session.id
    assert pings[0]["body"]["family"] == "codex"
    assert pings[0]["body"]["harness"] == "codex"


async def test_main_switch_off_keeps_the_main_session_cold(harness: _Harness) -> None:
    """The session's class picks the row's ``main`` / ``child`` switch."""
    harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"main": False, "child": True}}}
    u = harness.now - 55 * 60
    _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    parent = _parent(harness)
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    assert [call["session_id"] for call in harness.forward.pings()] == [child.id]


async def test_agent_absent_from_the_settings_is_off(harness: _Harness) -> None:
    """Absent agent = off: no row for the bound agent, no ping."""
    harness.prefs.keep_warm = {"agents": {_CODEX_AGENT: {"main": True, "child": True}}}
    u = harness.now - 55 * 60
    _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    assert harness.forward.calls == []


# ── Attempt lifecycle ────────────────────────────────────


async def test_pending_attempt_is_not_forwarded_twice(harness: _Harness) -> None:
    """A next tick before the receipt arrives forwards nothing new."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    first = _read_label(harness, main.id)
    assert first is not None and first.a is not None and first.p is not None

    harness.clock.now = first.p + 60
    await _tick(harness)

    assert len(harness.forward.pings()) == 1
    state = _read_label(harness, main.id)
    assert state is not None and state.a == first.a and state.p == first.p


async def test_attempt_timeout_counts_a_failure_and_retries_next_tick(
    harness: _Harness,
) -> None:
    """A pending attempt older than 180 s fails; a later tick pings again."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    first = _read_label(harness, main.id)
    assert first is not None and first.p is not None

    harness.clock.now = first.p + 181
    await _tick(harness)

    assert len(harness.forward.pings()) == 1, "the failure must not re-forward in the same tick"
    failed = _read_label(harness, main.id)
    assert failed is not None and failed.f == 1 and failed.a is None

    await _tick(harness)

    assert len(harness.forward.pings()) == 2
    retried = _read_label(harness, main.id)
    assert retried is not None and retried.a is not None and retried.p == harness.clock.now
    assert retried.a != first.a


async def test_forward_failure_counts_a_failure_and_retries_next_tick(
    harness: _Harness,
) -> None:
    """A forward the runner did not accept counts one failure, attempt cleared."""
    harness.forward.accepted = False
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)

    harness.clock.now += 60
    await _tick(harness)

    assert len(harness.forward.pings()) == 1
    failed = _read_label(harness, main.id)
    assert failed is not None and failed.f == 1 and failed.a is None

    harness.clock.now += 60
    await _tick(harness)
    assert len(harness.forward.pings()) == 2


async def test_forward_exception_counts_as_a_failure(harness: _Harness) -> None:
    """A raising forward is one failure, applied on the next tick."""
    harness.forward.raises = RuntimeError("runner gone")
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)

    harness.clock.now += 60
    await _tick(harness)

    failed = _read_label(harness, main.id)
    assert failed is not None and failed.f == 1 and failed.a is None


async def test_three_forward_failures_pause_warming(harness: _Harness) -> None:
    """f ≥ 3 → pause ``fail`` with one notice to the mother."""
    harness.forward.accepted = False
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    for _ in range(3):
        await _tick(harness)
        harness.clock.now += 60
        await _tick(harness)

    assert len(harness.forward.pings()) == 3
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "p" and state.why == "fail"
    assert len(harness.notices.lines) == 1
    assert "3 keep-warm pings failed" in harness.notices.lines[0][1]
    assert (child.id, None) in harness.published


# ── Session lock (tick vs receipt serialization) ─────────


async def test_concurrent_ticks_serialize_on_the_session_lock(harness: _Harness) -> None:
    """A second pass waits for the first, then reads the label it wrote."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(
        harness,
        parent.id,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=u, c=harness.now - _MAX_S - 1, w=harness.now + 3600)
        },
        running_since=u,
    )
    entered = threading.Event()
    release = threading.Event()
    harness.prefs.entered = entered
    harness.prefs.gate = release
    harness.sweeper._migrated_owners.add(RESERVED_USER_LOCAL)

    first = asyncio.create_task(harness.sweeper._process_session(child.id, harness.now, {}, {}))
    assert await asyncio.to_thread(entered.wait, 5)
    second = asyncio.create_task(harness.sweeper._process_session(child.id, harness.now, {}, {}))
    await asyncio.sleep(0.1)
    assert not second.done(), "the second pass must wait on the session lock"
    release.set()
    await asyncio.gather(first, second)

    # The cap settled exactly once: the second pass read the cold label and
    # neither re-noticed nor pinged.
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "cap"
    assert len(harness.notices.lines) == 1
    assert harness.forward.pings() == []


async def test_duplicate_concurrent_receipts_settle_exactly_once(harness: _Harness) -> None:
    """The lock makes two racing receipts for one attempt settle one time."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.a is not None
    entered = threading.Event()
    release = threading.Event()
    harness.prefs.entered = entered
    harness.prefs.gate = release
    harness.sweeper._migrated_owners.add(RESERVED_USER_LOCAL)

    receipt = {"attempt_id": state.a, "outcome": "ok", "cost_usd": 0.01}
    first = asyncio.create_task(harness.sweeper.settle_receipt(main.id, dict(receipt)))
    assert await asyncio.to_thread(entered.wait, 5)
    second = asyncio.create_task(harness.sweeper.settle_receipt(main.id, dict(receipt)))
    await asyncio.sleep(0.1)
    assert not second.done(), "the second receipt must wait on the session lock"
    release.set()
    results = await asyncio.gather(first, second)

    assert results.count(True) == 1
    settled = _read_label(harness, main.id)
    assert settled is not None and settled.a is None and settled.u == harness.now
    assert _read_stats(harness, main.id).tot_p == 1


async def test_receipt_paused_mid_settle_cannot_undo_a_cap(harness: _Harness) -> None:
    """A receipt paused mid-settle blocks the tick; the cap still lands after.

    The receipt holds the session lock across its whole read→validate→write,
    so the tick cannot slip a ``cap`` write between the receipt's read and
    write — which the receipt's stale ``s = "w"`` copy would otherwise undo.
    """
    u = harness.now - 55 * 60
    main = _main(
        harness,
        labels={
            KEEP_WARM_LABEL: _warm_label(
                t=u, c=harness.now - _MAX_S - 1, w=harness.now + 3600, a="deadbeef"
            )
        },
        running_since=u,
    )
    entered = threading.Event()
    release = threading.Event()
    harness.prefs.entered = entered
    harness.prefs.gate = release
    harness.sweeper._migrated_owners.add(RESERVED_USER_LOCAL)

    receipt = asyncio.create_task(
        harness.sweeper.settle_receipt(main.id, {"attempt_id": "deadbeef", "outcome": "ok"})
    )
    assert await asyncio.to_thread(entered.wait, 5)
    tick = asyncio.create_task(_tick(harness))
    await asyncio.sleep(0.1)
    assert not tick.done(), "the tick must wait on the session lock"
    release.set()
    await asyncio.gather(receipt, tick)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "c" and state.why == "cap"


# ── Receipt settle ───────────────────────────────────────


async def test_ok_receipt_advances_the_touch_and_counts_stats(harness: _Harness) -> None:
    """An ok receipt sets u/window, clears failures, and counts ping + cost."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)

    await _settle(harness, child.id, cost_usd=0.03, estimated=True)

    state = _read_label(harness, child.id)
    assert state is not None
    assert state.u == harness.now
    assert state.f == 0 and state.a is None
    assert state.w == harness.now + _CLAUDE_INTERVAL_S + _SLACK_S
    stats = _read_stats(harness, child.id)
    assert stats.ep_p == 1 and stats.tot_p == 1
    assert stats.ep_c == 30000 and stats.tot_c == 30000
    assert stats.ep_e is True and stats.tot_e is True
    assert stats.ep_s == state.c


async def test_duplicate_or_unknown_receipt_is_ignored(harness: _Harness) -> None:
    """Scenario 18: a second receipt with the same attempt id settles nothing."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    attempt_id = await _settle(harness, main.id, cost_usd=0.01)
    settled = _read_label(harness, main.id)
    assert settled is not None

    assert (
        await harness.sweeper.settle_receipt(
            main.id, {"attempt_id": attempt_id, "outcome": "ok", "cost_usd": 0.01}
        )
        is False
    )
    assert (
        await harness.sweeper.settle_receipt(
            main.id, {"attempt_id": "deadbeef", "outcome": "ok", "cost_usd": 0.01}
        )
        is False
    )

    state = _read_label(harness, main.id)
    assert state is not None and state.u == settled.u
    stats = _read_stats(harness, main.id)
    assert stats.tot_p == 1


async def test_receipt_for_a_session_without_pending_attempt_is_ignored(
    harness: _Harness,
) -> None:
    """No pending attempt (or no label at all) → the receipt matches nothing."""
    main = _main(harness)
    assert (
        await harness.sweeper.settle_receipt(main.id, {"attempt_id": "abc123", "outcome": "ok"})
        is False
    )


async def test_skipped_receipt_clears_the_attempt_only(harness: _Harness) -> None:
    """``skipped`` clears the attempt and records its reason; the rest stays."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.a is not None

    assert (
        await harness.sweeper.settle_receipt(
            main.id, {"attempt_id": state.a, "outcome": "skipped", "reason": "card"}
        )
        is True
    )

    settled = _read_label(harness, main.id)
    assert settled is not None
    assert settled.a is None and settled.u == u and settled.f == 0
    assert settled.k == "skip:card"
    assert _read_stats(harness, main.id) == child_keep_warm._WarmStats()


async def test_failed_receipts_pause_at_three(harness: _Harness) -> None:
    """Three ``failed`` receipts pause warming with one notice."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    for _ in range(3):
        await _tick(harness)
        state = _read_label(harness, child.id)
        assert state is not None and state.a is not None
        assert (
            await harness.sweeper.settle_receipt(
                child.id,
                {"attempt_id": state.a, "outcome": "failed", "reason": "tool_attempt"},
            )
            is True
        )
        harness.clock.now += 60

    paused = _read_label(harness, child.id)
    assert paused is not None and paused.s == "p" and paused.why == "fail"
    assert len(harness.notices.lines) == 1


@pytest.mark.parametrize("first_outcome", ["skipped", "failed"])
async def test_repeated_skips_notify_parent_once_per_episode(
    harness: _Harness, first_outcome: str
) -> None:
    parent = _parent(harness)
    u = harness.now - _CLAUDE_INTERVAL_S
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    for index in range(4):
        await _tick(harness)
        state = _read_label(harness, child.id)
        assert state is not None
        assert await harness.sweeper.settle_receipt(
            child.id,
            {
                "attempt_id": state.a,
                "outcome": first_outcome if index == 0 else "skipped",
                "reason": "native_status",
            },
        )
        assert len(harness.notices.lines) == (1 if index >= 2 else 0)
        harness.clock.now += 60
    parent_id, text = harness.notices.lines[0]
    assert parent_id == parent.id and child.title in text and "native_status" in text
    await _tick(harness)
    state = _read_label(harness, child.id)
    assert state is not None
    await harness.sweeper.settle_receipt(
        child.id, {"attempt_id": state.a, "outcome": "failed", "reason": "dismiss_failed"}
    )
    assert len(harness.notices.lines) == 1
    _set_running_since(harness, child.id, harness.clock.now)
    await _tick(harness)
    harness.clock.now += _CLAUDE_INTERVAL_S
    for _ in range(3):
        await _tick(harness)
        state = _read_label(harness, child.id)
        assert state is not None
        await harness.sweeper.settle_receipt(
            child.id,
            {"attempt_id": state.a, "outcome": "skipped", "reason": "composer_unreadable"},
        )
        harness.clock.now += 60
    assert len(harness.notices.lines) == 2
    assert "composer_unreadable" in harness.notices.lines[1][1]


async def test_main_skipped_pings_stay_visible_without_a_parent_notice(harness: _Harness) -> None:
    u = harness.now - _CLAUDE_INTERVAL_S
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    for _ in range(3):
        await _tick(harness)
        state = _read_label(harness, main.id)
        assert state is not None
        await harness.sweeper.settle_receipt(
            main.id, {"attempt_id": state.a, "outcome": "skipped", "reason": "native_status"}
        )
        harness.clock.now += 60
    conv = harness.store.get_conversation(main.id)
    status = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert status is not None
    assert (status["state"], status["stop_reason"], status["last_reason"]) == (
        "paused",
        "skipped",
        "native_status",
    )
    assert harness.notices.lines == []


async def test_unverified_overlay_close_pauses_after_one_receipt(harness: _Harness) -> None:
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    pending = _read_label(harness, child.id)
    assert pending is not None and pending.a is not None

    assert await harness.sweeper.settle_receipt(
        child.id,
        {"attempt_id": pending.a, "outcome": "failed", "reason": "dismiss_failed"},
    )
    paused = _read_label(harness, child.id)
    assert paused is not None and paused.s == "p" and paused.why == "fail"
    assert paused.k == "dismiss_failed" and paused.a is None
    assert len(harness.notices.lines) == 1

    for _ in range(2):
        harness.clock.now += _CLAUDE_INTERVAL_S
        await _tick(harness)
        assert len(harness.forward.pings()) == 1
        assert len(harness.notices.lines) == 1

    _set_running_since(harness, child.id, harness.clock.now)
    await _tick(harness)
    rearmed = _read_label(harness, child.id)
    assert rearmed is not None and rearmed.s == "w" and rearmed.f == 0
    harness.clock.now += _CLAUDE_INTERVAL_S
    await _tick(harness)
    assert len(harness.forward.pings()) == 2


async def test_claude_two_measured_misses_pause_warming(harness: _Harness) -> None:
    """Scenario 15: two receipts with ``cache_write > cache_read`` → sticky pause."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)
    await _settle(harness, child.id, cache_read=10, cache_write=90, input_total=100)
    after_first = _read_label(harness, child.id)
    assert after_first is not None
    assert after_first.s == "w" and after_first.m == 1 and after_first.f == 0
    assert after_first.u == harness.now
    assert harness.notices.lines == []

    harness.clock.now = after_first.u + _CLAUDE_INTERVAL_S
    await _tick(harness)
    await _settle(harness, child.id, cache_read=10, cache_write=95, input_total=105)

    paused = _read_label(harness, child.id)
    assert paused is not None
    assert paused.s == "p" and paused.why == "miss" and paused.m == 2
    assert paused.v == child.archive_revision
    assert len(harness.notices.lines) == 1
    assert "read 10, written 95 tokens" in harness.notices.lines[0][1]
    assert (child.id, None) in harness.published
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    assert (
        warm_state_from_label(
            conv.labels.get(KEEP_WARM_LABEL),
            archived=False,
            harness="claude-native",
            busy=False,
            now=harness.clock.now,
        )
        == "cold"
    )


async def test_codex_two_measured_misses_pause_and_record_the_observation(
    harness: _Harness,
) -> None:
    """Scenario 24: ``cache_read / input_total < 0.5`` twice → pause, o recorded."""
    u = harness.now - 25 * 60
    main = _main(
        harness,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, interval=_CODEX_INTERVAL_S)},
        running_since=u,
    )

    await _tick(harness)
    await _settle(harness, main.id, input_total=1000, cache_read=100)
    after_first = _read_label(harness, main.id)
    assert after_first is not None
    assert after_first.s == "w" and after_first.m == 1
    assert after_first.o == [harness.now, 0]

    harness.clock.now = after_first.u + _CODEX_INTERVAL_S
    await _tick(harness)
    await _settle(harness, main.id, input_total=1000, cache_read=400)

    paused = _read_label(harness, main.id)
    assert paused is not None
    assert paused.s == "p" and paused.why == "miss" and paused.m == 2
    assert paused.o == [harness.clock.now, 0]


async def test_claude_two_measured_cost_misses_pause_warming(harness: _Harness) -> None:
    """A measured ``cache_result`` wins over the token fields: two misses → sticky pause."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)
    await _settle(harness, child.id, cache_result="miss", cost_usd=0.08)
    after_first = _read_label(harness, child.id)
    assert after_first is not None
    assert after_first.s == "w" and after_first.m == 1 and after_first.f == 0
    assert after_first.u == harness.now
    assert harness.notices.lines == []

    first_u = after_first.u
    assert first_u is not None
    harness.clock.now = first_u + _CLAUDE_INTERVAL_S
    await _tick(harness)
    await _settle(harness, child.id, cache_result="miss", cost_usd=0.09)

    paused = _read_label(harness, child.id)
    assert paused is not None
    assert paused.s == "p" and paused.why == "miss" and paused.m == 2
    assert paused.v == child.archive_revision
    assert len(harness.notices.lines) == 1
    assert (child.id, None) in harness.published


async def test_measured_hit_resets_the_miss_count(harness: _Harness) -> None:
    """A hit between two misses keeps warming (consecutive, not cumulative)."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)
    await _settle(harness, child.id, cache_read=10, cache_write=90, input_total=100)
    first = _read_label(harness, child.id)
    assert first is not None and first.m == 1

    harness.clock.now = first.u + _CLAUDE_INTERVAL_S
    await _tick(harness)
    await _settle(harness, child.id, cache_read=900, cache_write=10, input_total=910)
    hit = _read_label(harness, child.id)
    assert hit is not None and hit.s == "w" and hit.m == 0


async def test_receipt_without_usage_fields_leaves_misses_unchanged(harness: _Harness) -> None:
    """A None field is unknown — never a miss — but the touch still advances."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)
    await _settle(harness, child.id)

    state = _read_label(harness, child.id)
    assert state is not None
    assert state.m == 0 and state.u == harness.now
    assert _read_stats(harness, child.id).tot_p == 1


# ── Stop reason visibility ───────────────────────────────


async def test_stop_reason_tracks_the_first_failing_gate(harness: _Harness) -> None:
    """k records switch → runner → host → card and clears once nothing blocks."""
    harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"main": False, "child": False}}}
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.k == "switch"
    assert harness.forward.pings() == []

    harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"main": True, "child": True}}}
    harness.liveness.runner_online = False
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.k == "runner"

    harness.liveness.runner_online = True
    harness.host_ok.ok = False
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.k == "host"

    harness.host_ok.ok = True
    pending_elicitations.record_publish(
        main.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_sync",
            "params": {"message": "Allow running 'make build'?"},
        },
    )
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.k == "card"

    # Every gate passes: the due ping goes out and the reason clears.
    pending_elicitations.reset_for_tests()
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.k is None and state.a is not None
    assert len(harness.forward.pings()) == 1


async def test_unmapped_receipt_reason_stores_other(harness: _Harness) -> None:
    """A reason outside the fixed code set stores ``other``; the label stays bounded.

    A 24-char non-ASCII reason JSON-escapes past the 256-char label bound, so
    only allowlisted codes are stored verbatim.
    """
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.a is not None

    assert (
        await harness.sweeper.settle_receipt(
            main.id, {"attempt_id": state.a, "outcome": "skipped", "reason": "暖" * 24}
        )
        is True
    )

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.k == "skip:other"


async def test_ok_receipt_clears_a_recorded_stop_reason(harness: _Harness) -> None:
    """An ok receipt drops whatever k a tick or an earlier receipt recorded."""
    u = harness.now - 55 * 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, p=harness.now - 10, a="deadbeef", k="card")},
        running_since=u,
    )

    assert (
        await harness.sweeper.settle_receipt(main.id, {"attempt_id": "deadbeef", "outcome": "ok"})
        is True
    )

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.a is None and settled.k is None


# ── Episode start, cap, cold settles ─────────────────────


async def test_first_settled_real_turn_creates_the_episode_and_touches_once(
    harness: _Harness,
) -> None:
    """Rule 3: a new real turn settled → warm episode + one keep_warm_touch."""
    main = _main(harness, running_since=harness.now - 120)

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None
    assert state.s == "w" and state.t == harness.now - 120
    assert state.c == main.updated_at and state.u == main.updated_at
    assert state.w == main.updated_at + _CLAUDE_INTERVAL_S + _SLACK_S
    assert main.id in harness.sweeper._tracked
    assert [call["body"] for call in harness.forward.touches()] == [{"type": "keep_warm_touch"}]
    stats = _read_stats(harness, main.id)
    assert stats.ep_s == main.updated_at

    await _tick(harness)

    # No new episode, no second touch, and the session is not due yet.
    assert len(harness.forward.touches()) == 1
    assert harness.forward.pings() == []


async def test_touch_is_not_forwarded_when_the_switch_is_off(harness: _Harness) -> None:
    """The reaper-yield touch protects episodes that will be pinged — not others."""
    harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"main": False, "child": False}}}
    main = _main(harness, running_since=harness.now - 120)

    await _tick(harness)

    # The episode is still tracked (the pill reads warm); no control flies.
    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w"
    assert harness.forward.calls == []


async def test_new_real_turn_after_cap_starts_a_new_episode_and_touches(
    harness: _Harness,
) -> None:
    """A changed ``running_since`` re-arms a cold session."""
    parent = _parent(harness)
    old_r = harness.now - 3 * 3600
    child = _child(
        harness,
        parent.id,
        labels={
            KEEP_WARM_LABEL: _label(s="c", why="cap", t=old_r, c=old_r, u=old_r, w=old_r + 3600)
        },
    )
    _set_running_since(harness, child.id, old_r + 500)

    await _tick(harness)

    state = _read_label(harness, child.id)
    assert state is not None
    assert state.s == "w" and state.t == old_r + 500 and state.f == 0 and state.m == 0
    assert child.id in harness.sweeper._tracked
    assert len(harness.forward.touches()) == 1


async def test_episode_counters_reset_on_the_next_real_turn(harness: _Harness) -> None:
    """Episode counters reset at rule 3; the lifetime totals keep running."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    await _settle(harness, child.id, cost_usd=0.03)
    stats = _read_stats(harness, child.id)
    assert stats.ep_p == 1 and stats.ep_c == 30000

    _set_running_since(harness, child.id, u + 500)
    await _tick(harness)

    stats = _read_stats(harness, child.id)
    assert stats.ep_p == 0 and stats.ep_c == 0
    assert stats.tot_p == 1 and stats.tot_c == 30000


async def test_cap_goes_cold_with_one_notice_naming_agent_host_cwd(harness: _Harness) -> None:
    """Scenario 5: 4 h 1 min after the episode start → cold + one named notice."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/opt/work/omnigent/fork/wt")
    u = harness.now - 55 * 60
    child = _child(
        harness,
        parent.id,
        sub_agent_name="researcher",
        labels={
            KEEP_WARM_LABEL: _warm_label(t=u, c=harness.now - _MAX_S - 1, w=harness.now + 3600)
        },
        running_since=u,
    )

    await _tick(harness)

    assert harness.forward.pings() == []
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "cap"
    assert len(harness.notices.lines) == 1
    line = harness.notices.lines[0][1]
    assert f"researcher · {_HOST_ID} · /opt/work/omnigent/fork/wt" in line
    assert "reached the 4 h limit" in line


async def test_pings_do_not_reset_the_cap(harness: _Harness) -> None:
    """Scenario 6: pings at 55/110/165/220 min; the 241-min tick sends nothing."""
    parent = _parent(harness)
    t0 = harness.now
    child = _child(
        harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=t0)}, running_since=t0
    )

    for minutes in (55, 110, 165, 220):
        harness.clock.now = t0 + minutes * 60
        await _tick(harness)
        await _settle(harness, child.id)

    harness.clock.now = t0 + 241 * 60
    await _tick(harness)

    assert len(harness.forward.pings()) == 4
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "cap"


async def test_ok_pings_with_unchanged_running_since_hold_the_episode_start(
    harness: _Harness,
) -> None:
    """
    An idle claude-native child whose ok ping receipts settle while
    ``running_since`` never changes keeps its episode start (``c``); at
    ``c + max_s`` the label is cold/``cap`` and nothing more is due. A
    ping that reads as a new real turn would restart the 4 h cap on
    every ping.
    """
    parent = _parent(harness)
    child = _child(harness, parent.id, running_since=harness.now - 120)

    await _tick(harness)  # the real turn settles: the episode opens
    opened = _read_label(harness, child.id)
    assert opened is not None and opened.s == "w"
    c0 = opened.c
    assert c0 is not None

    last_u = opened.u
    assert last_u is not None
    for _ in range(4):
        harness.clock.now = last_u + _CLAUDE_INTERVAL_S
        await _tick(harness)
        await _settle(harness, child.id, cost_usd=0.01)
        state = _read_label(harness, child.id)
        # running_since never moved: no new episode, the cap clock stands.
        assert state is not None and state.c == c0 and state.t == opened.t
        last_u = state.u
        assert last_u is not None

    harness.clock.now = c0 + _MAX_S
    await _tick(harness)

    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "cap"
    assert len(harness.forward.pings()) == 4

    harness.clock.now = c0 + _MAX_S + _CLAUDE_INTERVAL_S
    await _tick(harness)

    # Cold stays cold: no new real turn, so no further ping is due.
    assert len(harness.forward.pings()) == 4
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "cap"


async def test_window_passed_while_runner_offline_goes_cold_silently(
    harness: _Harness,
) -> None:
    """Tracked warm child, runner offline, window passed → cold, no notice."""
    harness.liveness.runner_online = False
    parent = _parent(harness)
    u = harness.now - 2 * 3600
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, w=harness.now - 60)},
        running_since=u,
    )
    harness.sweeper._tracked[child.id] = harness.now - 60

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "exp"
    assert harness.notices.lines == []
    assert (child.id, None) in harness.published


async def test_stopped_runner_on_live_host_is_never_pinged(harness: _Harness) -> None:
    """A host restart stops a warm child's runner; its due pings wait for its next message."""
    harness.liveness.runner_online = False
    harness.liveness.host_online = True
    u = harness.now - _CLAUDE_INTERVAL_S
    child = _child(
        harness, _parent(harness).id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u
    )
    harness.sweeper._tracked[child.id] = harness.now + _SLACK_S

    for _ in range(4):
        await _tick(harness)
        harness.clock.now += 60

    assert harness.forward.pings() == []
    state = _read_label(harness, child.id)
    assert state is not None and state.f == 0 and state.q == 0
    assert harness.notices.lines == []
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert result is not None and result["blocked_by"] == "runner_offline"


async def test_archived_mother_child_goes_cold_silently(harness: _Harness) -> None:
    """A cascaded child is archived and never receives a keep-warm ping or notice."""
    parent = _parent(harness)
    u = harness.now - 2 * 3600
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, w=harness.now - 60)},
        running_since=u,
    )
    harness.store.update_conversation(parent.id, archived=True)

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, child.id)
    assert harness.store.get_conversation(child.id).archived
    assert state is not None and state.s == "w"
    assert harness.notices.lines == []


async def test_archived_session_is_dropped_from_tracking(harness: _Harness) -> None:
    """An archived session is never pinged and stops being tracked."""
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    harness.store.update_conversation(main.id, archived=True)
    harness.sweeper._tracked[main.id] = harness.now + 100

    await _tick(harness)

    assert harness.forward.calls == []
    assert main.id not in harness.sweeper._tracked
    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.a is None


async def test_closed_session_is_not_pinged(harness: _Harness) -> None:
    """A closed session is ineligible for a ping."""
    u = harness.now - 55 * 60
    main = _main(
        harness,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=u),
            CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE,
        },
        running_since=u,
    )

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, main.id)
    assert state is not None and state.a is None


async def test_switch_off_goes_cold_at_the_window_without_notice(harness: _Harness) -> None:
    """Agent switch off → the tracked warm label expires cold, silently."""
    harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"main": True, "child": False}}}
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, w=harness.now - 60)},
        running_since=u,
    )

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "exp"
    assert harness.notices.lines == []
    assert harness.published  # the pill still flips warm → cold


async def test_owner_with_no_stored_settings_is_off_with_no_ping_or_label_churn(
    harness: _Harness,
) -> None:
    """Default-off: an owner with no stored row pings nothing.

    The only moves the switch-off rules allow are the window passing over a
    tracked warm label — cold ``exp``, no notice — and the one-time stop
    reason on a due label; after that a label must not be rewritten at all.
    """
    harness.prefs.keep_warm = None
    parent = _parent(harness)
    due = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=harness.now - 55 * 60)},
        running_since=harness.now - 55 * 60,
        title="researcher:due",
    )
    expired = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=harness.now - 2 * 3600, w=harness.now - 60)},
        running_since=harness.now - 2 * 3600,
        title="researcher:expired",
    )

    await _tick(harness)

    assert harness.forward.calls == []
    assert harness.notices.lines == []
    state = _read_label(harness, due.id)
    assert state is not None and state.p is None and state.a is None
    assert state.k == "switch"
    stored = harness.store.get_conversation(due.id)
    assert stored is not None
    settled_label = stored.labels[KEEP_WARM_LABEL]
    expired_state = _read_label(harness, expired.id)
    assert expired_state is not None and expired_state.s == "c" and expired_state.why == "exp"
    assert harness.published == [(expired.id, None)]

    await _tick(harness)

    stored = harness.store.get_conversation(due.id)
    assert stored is not None and stored.labels[KEEP_WARM_LABEL] == settled_label


async def test_unsupported_mirrored_and_never_ran_sessions_never_get_a_label(
    harness: _Harness,
) -> None:
    """Unsupported harnesses, mirrored wrappers, and never-ran rows stay label-free."""
    parent = _parent(harness)
    due = harness.now - 55 * 60
    opencode = _child(
        harness,
        parent.id,
        harness_override="opencode-native",
        title="researcher:opencode",
        running_since=due,
    )
    mirrored_claude = _child(
        harness,
        parent.id,
        labels={_WRAPPER_LABEL_KEY: _MIRRORED_CLAUDE_WRAPPER},
        running_since=due,
        title="researcher:mirrored-claude",
    )
    mirrored_codex = _child(
        harness,
        parent.id,
        harness_override="codex-native",
        labels={_WRAPPER_LABEL_KEY: _MIRRORED_CODEX_WRAPPER},
        running_since=due,
        title="researcher:mirrored-codex",
    )
    opencode_main = _main(
        harness,
        harness_override="opencode-native",
        title="opencode main",
        running_since=due,
    )
    never_ran = _child(harness, parent.id, title="researcher:never-ran")

    await _tick(harness)

    assert harness.forward.calls == []
    for conv in (opencode, mirrored_claude, mirrored_codex, opencode_main, never_ran):
        stored = harness.store.get_conversation(conv.id)
        assert stored is not None and KEEP_WARM_LABEL not in stored.labels


# ── Miss pause stickiness ────────────────────────────────


async def test_sticky_miss_pause_lifts_on_revision_and_rearms_on_real_turn(
    harness: _Harness,
) -> None:
    """Revision bump lifts the pause; only a later turn re-arms.

    The lift moves the watermark to the session's current ``running_since``,
    so the turn that was already there when the pause lifted is not read as
    new work: re-arming would ping the cold cache the pause was about.
    """
    parent = _parent(harness)
    r = harness.now - 3 * 3600
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _label(s="p", why="miss", t=r, c=r, u=r, w=r + 3600, v=0, m=2)},
    )
    _set_running_since(harness, child.id, r + 1000)
    harness.store.update_conversation(child.id, archived=True)
    harness.store.update_conversation(child.id, archived=False)

    await _tick(harness)

    lifted = _read_label(harness, child.id)
    assert lifted is not None and lifted.s == "c" and lifted.why == "rev"
    assert lifted.t == r + 1000 and lifted.m == 0
    assert harness.forward.calls == []

    # The watermark turn is not new work: the label stays cold.
    await _tick(harness)
    still = _read_label(harness, child.id)
    assert still is not None and still.s == "c" and still.why == "rev"
    assert harness.forward.calls == []

    _set_running_since(harness, child.id, r + 2000)
    await _tick(harness)

    warm = _read_label(harness, child.id)
    assert warm is not None and warm.s == "w" and warm.t == r + 2000


async def test_sticky_miss_pause_advances_the_touch_on_a_new_real_turn(
    harness: _Harness,
) -> None:
    """A new turn under the sticky pause moves ``u`` without lifting the pause.

    The pinned deadline reads the last touch: leaving it at the pause's old
    clock makes the label read cold right after the turn cached its prefix.
    """
    parent = _parent(harness)
    r = harness.now - 3 * 3600
    pause_label = _label(s="p", why="miss", t=r, c=r, u=r, w=r + 3600, v=0, m=2)
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: pause_label})
    turn = harness.now - 60
    _set_running_since(harness, child.id, turn)
    before = harness.store.get_conversation(child.id)
    assert before is not None
    settle = before.updated_at if before.updated_at >= turn else harness.clock.now
    assert (
        warm_state_from_label(
            pause_label,
            archived=False,
            harness="claude-native",
            busy=False,
            now=harness.now,
            cold_after_s=600,
        )
        == "cold"
    )

    await _tick(harness)

    state = _read_label(harness, child.id)
    assert state is not None
    assert state.s == "p" and state.why == "miss"
    assert state.v == child.archive_revision
    assert harness.forward.calls == []
    assert state.t == turn
    assert state.u == settle
    stored = harness.store.get_conversation(child.id)
    assert stored is not None
    raw_after = stored.labels.get(KEEP_WARM_LABEL)
    assert raw_after is not None
    assert (
        warm_state_from_label(
            raw_after,
            archived=False,
            harness="claude-native",
            busy=False,
            now=harness.now,
            cold_after_s=600,
        )
        == "warm"
    )


async def test_unarchive_does_not_rearm_a_stale_cache_clock(harness: _Harness) -> None:
    """Unarchive keeps ``u``; the passed window stays cold."""
    parent = _parent(harness)
    r = harness.now - 2 * 3600
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=r, u=r, w=r + _CLAUDE_INTERVAL_S + _SLACK_S)},
    )
    _set_running_since(harness, child.id, r)
    harness.store.update_conversation(child.id, archived=True)
    harness.store.update_conversation(child.id, archived=False)

    await _tick(harness)

    assert harness.forward.calls == []
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "exp"


# ── Real-turn cache classification (D15) ─────────────────


async def test_first_real_turn_after_an_absence_records_the_return(
    harness: _Harness,
) -> None:
    """A return past the family TTL is classified from ``omnigent.last_cache``.

    The measured miss is recorded as the return but NOT counted toward the
    miss pause: the turn began after the previous episode's window with no
    ok ping behind it, so keep-warm was not holding the cache for it.
    """
    t0 = harness.now - 2 * 3600
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0, w=t0 + 3600)},
        running_since=r,
    )
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)

    await _tick(harness)

    stats = _read_stats(harness, main.id)
    assert stats.lr_at == main.updated_at and stats.lr_r == "miss"
    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.m == 0
    # The consumed reading is the new baseline: a second tick reclassifies nothing.
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.m == 0


async def test_turn_with_no_reading_retries_the_classification_late(
    harness: _Harness,
) -> None:
    """An unmeasurable opening reading flags r; a later tick settles it.

    This turn began after the previous episode's window with no ok ping
    behind it, so the episode opened ineligible (``e`` stays unset): the
    late miss settles the return record but is not counted toward the pause.
    """
    t0 = harness.now - 2 * 3600
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0, w=t0 + 3600)},
        running_since=r,
    )

    # No ``omnigent.last_cache`` yet: the return records ``unknown`` and the
    # episode stays open for a late reading.
    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.r is True and state.e is False
    stats = _read_stats(harness, main.id)
    assert stats.lr_at == main.updated_at and stats.lr_r == "unknown"

    # The harness's usage write lands late; the next tick classifies the turn
    # against the stored baseline and settles the return record.
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)
    harness.clock.now += 60
    await _tick(harness)

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.s == "w" and settled.r is False
    assert settled.e is False and settled.m == 0
    stats = _read_stats(harness, main.id)
    assert stats.lr_at == main.updated_at and stats.lr_r == "miss"


async def test_late_reading_retry_gives_up_after_the_grace(harness: _Harness) -> None:
    """A reading that never lands stops retrying 300 s after the episode opened."""
    t0 = harness.now - 2 * 3600
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0, w=t0 + 3600)},
        running_since=r,
    )
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.r is True

    harness.clock.now += 301
    await _tick(harness)

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.s == "w" and settled.r is False
    assert settled.m == 0
    stats = _read_stats(harness, main.id)
    assert stats.lr_r == "unknown"
    assert harness.forward.pings() == []


async def test_real_turn_inside_the_ttl_records_no_return(harness: _Harness) -> None:
    """A turn inside the family TTL is no return; the hit still counts."""
    t0 = harness.now - 30 * 60
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0)},
        running_since=r,
    )
    _set_last_cache(harness, main.id, read=900, creation=10, observed_at=r + 30)

    await _tick(harness)

    stats = _read_stats(harness, main.id)
    assert stats.lr_at is None and stats.lr_r is None
    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.m == 0


async def test_codex_episode_records_observation_and_return(harness: _Harness) -> None:
    """Codex real turn: the usage delta is the observation and the return."""
    t0 = harness.now - 2 * 3600
    r = harness.now - 60
    main = _main(
        harness,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0, interval=_CODEX_INTERVAL_S, w=t0 + 1800)},
        running_since=r,
    )
    harness.store.set_session_usage(main.id, {"input_tokens": 100, "cache_read_input_tokens": 900})

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w"
    assert state.o == [main.updated_at, 1]
    stats = _read_stats(harness, main.id)
    assert stats.lr_at == main.updated_at and stats.lr_r == "hit"
    conv = harness.store.get_conversation(main.id)
    assert conv is not None
    assert (
        warm_state_from_label(
            conv.labels.get(KEEP_WARM_LABEL),
            archived=False,
            harness="codex-native",
            busy=False,
            now=harness.clock.now,
        )
        == "warm"
    )


async def test_codex_real_turn_miss_counts_toward_the_pause(harness: _Harness) -> None:
    """A real-turn miss inside a ping-kept warm window counts; two pause."""
    parent = _parent(harness)
    t0 = harness.now - 1200
    r = harness.now - 120
    child = _child(
        harness,
        parent.id,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={
            # Warm, the window still open at the turn, one ok ping behind it.
            KEEP_WARM_LABEL: _warm_label(t=t0, interval=_CODEX_INTERVAL_S),
            KEEP_WARM_STATS_LABEL: child_keep_warm._WarmStats(ep_p=1).to_label(),
        },
        running_since=r,
    )
    harness.store.set_session_usage(
        child.id, {"input_tokens": 900, "cache_read_input_tokens": 100}
    )
    await _tick(harness)
    first = _read_label(harness, child.id)
    assert first is not None and first.s == "w" and first.m == 1
    assert first.o == [child.updated_at, 0]

    # The episode reset the episode counters; the next turn's miss counts
    # only with an ok ping behind this episode too (set directly here).
    harness.store.set_labels(
        child.id, {KEEP_WARM_STATS_LABEL: child_keep_warm._WarmStats(ep_p=1).to_label()}
    )
    r2 = r + 500
    _set_running_since(harness, child.id, r2)
    harness.store.set_session_usage(
        child.id, {"input_tokens": 1800, "cache_read_input_tokens": 200}
    )
    harness.clock.now += 60
    await _tick(harness)

    paused = _read_label(harness, child.id)
    assert paused is not None and paused.s == "p" and paused.why == "miss" and paused.m == 2
    assert len(harness.notices.lines) == 1


async def test_fresh_sessions_first_real_turn_miss_does_not_count(
    harness: _Harness,
) -> None:
    """A fresh session's first real turn measures a miss that is not keep-warm's."""
    main = _main(harness, running_since=harness.now - 60)
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=harness.now - 30)

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.m == 0
    assert harness.notices.lines == []


async def test_real_turn_miss_after_the_window_does_not_count(harness: _Harness) -> None:
    """Warm prior episode with pings, but the turn began after ``w`` — no blame."""
    t0 = harness.now - 2 * 3600
    r = harness.now - 60
    main = _main(
        harness,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=t0, w=t0 + 3600),  # the window closed before r
            KEEP_WARM_STATS_LABEL: child_keep_warm._WarmStats(ep_p=1).to_label(),
        },
        running_since=r,
    )
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.m == 0


async def test_real_turn_miss_without_a_prior_ok_ping_does_not_count(
    harness: _Harness,
) -> None:
    """Inside the window but keep-warm never pinged — the opening miss is not counted."""
    t0 = harness.now - 1200
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0)},  # the window covers r; ep_p == 0
        running_since=r,
    )
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.m == 0


async def test_late_reading_miss_counts_when_the_episode_was_eligible(
    harness: _Harness,
) -> None:
    """A late-landing miss counts when the episode opened inside a ping-kept window."""
    t0 = harness.now - 1200
    r = harness.now - 60
    main = _main(
        harness,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=t0),
            KEEP_WARM_STATS_LABEL: child_keep_warm._WarmStats(ep_p=1).to_label(),
        },
        running_since=r,
    )

    # No ``omnigent.last_cache`` yet: the episode opens unmeasurable but eligible.
    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.r is True and state.e is True

    # The turn's reading lands late; because the episode was eligible, the
    # miss counts toward the pause.
    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)
    harness.clock.now += 60
    await _tick(harness)

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.s == "w" and settled.r is False
    assert settled.e is False and settled.m == 1


async def test_late_reading_miss_does_not_count_when_the_episode_was_ineligible(
    harness: _Harness,
) -> None:
    """A late-landing miss never counts when the episode opened with no ok ping."""
    t0 = harness.now - 1200
    r = harness.now - 60
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=t0)},  # inside the window, no pings yet
        running_since=r,
    )

    await _tick(harness)

    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.r is True and state.e is False

    _set_last_cache(harness, main.id, read=10, creation=90, observed_at=r + 30)
    harness.clock.now += 60
    await _tick(harness)

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.s == "w" and settled.r is False
    assert settled.e is False and settled.m == 0


async def test_late_codex_reading_advances_the_usage_baseline(harness: _Harness) -> None:
    """A late-consumed reading becomes the baseline the next episode measures.

    Without the advance, the next turn's cumulative usage compares against
    the pre-reading baseline and its own warm delta reads as a second miss.
    """
    t0 = harness.now - 1200
    r = harness.now - 60
    main = _main(
        harness,
        harness_override="codex-native",
        agent_id=_CODEX_AGENT,
        labels={
            # Warm, the window still open at the turn, one ok ping behind it.
            KEEP_WARM_LABEL: _warm_label(t=t0, interval=_CODEX_INTERVAL_S),
            KEEP_WARM_STATS_LABEL: child_keep_warm._WarmStats(ep_p=1).to_label(),
        },
        running_since=r,
    )

    # No usage yet: the episode opens with the classification pending.
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.r is True and state.e is True

    # The turn's usage lands late: a [900, 100] delta reads as a miss.
    harness.store.set_session_usage(main.id, {"input_tokens": 900, "cache_read_input_tokens": 100})
    harness.clock.now += 60
    await _tick(harness)

    settled = _read_label(harness, main.id)
    assert settled is not None and settled.r is False and settled.e is False and settled.m == 1
    assert settled.b == [900, 100]

    # The next turn adds [10, 90]: against the advanced baseline, a hit.
    _set_running_since(harness, main.id, r + 500)
    harness.store.set_session_usage(main.id, {"input_tokens": 910, "cache_read_input_tokens": 190})
    harness.clock.now += 60
    await _tick(harness)

    nxt = _read_label(harness, main.id)
    assert nxt is not None and nxt.s == "w" and nxt.m == 0
    assert nxt.o is not None and nxt.o[1] == 1


# ── Legacy migration ─────────────────────────────────────


async def test_migration_defers_when_agent_enumeration_fails(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An enumeration error skips the migration; the next tick retries it.

    Migrating against a failed (empty) enumeration would write an empty
    ``keep_warm`` namespace and switch legacy warming off for good, so the
    owner must stay un-migrated until a listing succeeds.
    """
    monkeypatch.setattr("omnigent.runtime.get_agent_cache", lambda: _FakeAgentCache())
    agent = SimpleNamespace(
        id=_CLAUDE_AGENT,
        bundle_location="/fake/claude.zip",
        session_id=None,
        operator_authored=True,
    )
    agent_store = _AgentListStore([agent], failures=1)
    harness.sweeper._app.state.agent_store = agent_store
    harness.prefs.keep_warm = None
    harness.prefs.collab = {"enabled": True, "childKeepWarmEnabled": True}
    _main(harness, running_since=harness.now - 120)

    await _tick(harness)

    assert harness.prefs.patches == []
    assert RESERVED_USER_LOCAL not in harness.sweeper._migrated_owners

    await _tick(harness)

    assert RESERVED_USER_LOCAL in harness.sweeper._migrated_owners
    assert len(harness.prefs.patches) == 1
    owner, namespace, value = harness.prefs.patches[0]
    assert owner == RESERVED_USER_LOCAL and namespace == "keep_warm"
    row = value["agents"].get(_CLAUDE_AGENT)
    assert row is not None and row["child"] is True and row["main"] is False


async def test_migration_ignores_sdk_agents(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy migration covers the native agents only, never the SDK agents."""
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: _HarnessByAgentCache(
            {
                _CLAUDE_AGENT: "claude-native",
                _CODEX_AGENT: "codex",
                _CLAUDE_SDK_AGENT: "claude-sdk",
            }
        ),
    )
    native = SimpleNamespace(
        id=_CLAUDE_AGENT,
        bundle_location="/fake/claude.zip",
        session_id=None,
        operator_authored=True,
    )
    sdk_codex = SimpleNamespace(
        id=_CODEX_AGENT,
        bundle_location="/fake/codex.zip",
        session_id=None,
        operator_authored=True,
    )
    sdk_claude = SimpleNamespace(
        id=_CLAUDE_SDK_AGENT,
        bundle_location="/fake/claude-sdk.zip",
        session_id=None,
        operator_authored=True,
    )
    harness.sweeper._app.state.agent_store = _AgentListStore([native, sdk_codex, sdk_claude])
    harness.prefs.keep_warm = None
    harness.prefs.collab = {"enabled": True, "childKeepWarmEnabled": True}
    _main(harness, running_since=harness.now - 120)

    await _tick(harness)

    assert len(harness.prefs.patches) == 1
    _owner, namespace, value = harness.prefs.patches[0]
    assert namespace == "keep_warm"
    assert _CLAUDE_AGENT in value["agents"]
    assert _CODEX_AGENT not in value["agents"]
    assert _CLAUDE_SDK_AGENT not in value["agents"]


# ── warm_state rule ──────────────────────────────────────


async def test_warm_state_from_label_derives_the_pill() -> None:
    """Claude clock rule; busy override; archived / unsupported / none."""
    now = 1_000_000
    warm = _label(s="w", t=1, u=now - 100, w=now + 100)
    stale_touch = _label(s="w", t=1, u=now - 3601, w=now + 100)
    assert (
        warm_state_from_label(warm, archived=False, harness="claude-native", busy=False, now=now)
        == "warm"
    )
    assert (
        warm_state_from_label(
            stale_touch, archived=False, harness="claude-native", busy=False, now=now
        )
        == "cold"
    )
    assert (
        warm_state_from_label(warm, archived=False, harness="claude-native", busy=True, now=now)
        == "warm"
    )
    paused = _label(s="p", why="fail", t=1, u=now - 100)
    assert (
        warm_state_from_label(paused, archived=False, harness="claude-native", busy=False, now=now)
        == "cold"
    )
    # A busy session is warm whatever the label says or when there is none.
    assert (
        warm_state_from_label(None, archived=False, harness="claude-native", busy=True, now=now)
        == "warm"
    )
    assert (
        warm_state_from_label(paused, archived=False, harness="claude-native", busy=True, now=now)
        == "warm"
    )
    assert (
        warm_state_from_label(None, archived=False, harness="claude-native", busy=False, now=now)
        is None
    )
    assert (
        warm_state_from_label(warm, archived=True, harness="claude-native", busy=False, now=now)
        is None
    )
    assert (
        warm_state_from_label(warm, archived=False, harness="opencode-native", busy=False, now=now)
        is None
    )
    assert (
        warm_state_from_label(warm, archived=True, harness="claude-native", busy=True, now=now)
        is None
    )
    assert (
        warm_state_from_label(warm, archived=False, harness="opencode-native", busy=True, now=now)
        is None
    )


async def test_codex_warm_state_follows_the_latest_observation() -> None:
    """Scenario 24: hit 20 min ago → warm; a miss or a stale hit → cold."""
    now = 1_000_000
    hit = _label(s="w", t=1, u=now - 1200, w=now, o=[now - 1200, 1])
    miss = _label(s="w", t=1, u=now - 1200, w=now, o=[now - 1200, 0])
    stale = _label(s="w", t=1, u=now - 2400, w=now, o=[now - 2400, 1])
    none_seen = _label(s="w", t=1, u=now - 100, w=now + 100)
    assert (
        warm_state_from_label(hit, archived=False, harness="codex-native", busy=False, now=now)
        == "warm"
    )
    assert (
        warm_state_from_label(miss, archived=False, harness="codex-native", busy=False, now=now)
        == "cold"
    )
    assert (
        warm_state_from_label(stale, archived=False, harness="codex-native", busy=False, now=now)
        == "cold"
    )
    assert (
        warm_state_from_label(
            none_seen, archived=False, harness="codex-native", busy=False, now=now
        )
        == "cold"
    )
    # The staleness bound is the agent's interval + 300 s when configured.
    assert (
        warm_state_from_label(
            stale,
            archived=False,
            harness="codex-native",
            busy=False,
            now=now,
            codex_staleness_s=3600,
        )
        == "warm"
    )
    assert (
        warm_state_from_label(hit, archived=False, harness="codex-native", busy=True, now=now)
        == "warm"
    )


async def test_codex_warm_state_reads_a_fresh_settle_without_an_observation() -> None:
    """An observation-less codex episode reads warm while its real turn's
    settle is inside the staleness bound; a recorded o still outranks it."""
    now = 1_000_000
    fresh_settle = _label(s="w", t=1, c=now - 60, u=now - 60)
    stale_settle = _label(s="w", t=1, c=now - 1801, u=now - 1801)
    miss_with_fresh_settle = _label(s="w", t=1, c=now - 60, u=now - 60, o=[now - 120, 0])
    hit_with_fresh_settle = _label(s="w", t=1, c=now - 60, u=now - 60, o=[now - 120, 1])

    def state(label: str, **kwargs: int) -> str | None:
        return warm_state_from_label(
            label,
            archived=False,
            harness="codex-native",
            busy=False,
            now=now,
            **kwargs,
        )

    assert state(fresh_settle) == "warm"
    assert state(stale_settle) == "cold"
    assert state(miss_with_fresh_settle) == "cold"
    assert state(hit_with_fresh_settle) == "warm"
    # The staleness bound is the agent's interval + 300 s when configured.
    assert state(stale_settle, codex_staleness_s=3600) == "warm"


async def test_warm_state_label_round_trips_the_family() -> None:
    """The family stamp survives a serialize / parse cycle; bad values drop."""
    state = child_keep_warm._WarmState(s="w", y="claude", t=1)
    serialized = state.to_label()
    parsed = child_keep_warm._WarmState.parse(serialized)
    assert parsed is not None
    assert parsed.y == "claude"
    assert '"y":"claude"' in serialized
    # A label without the stamp, or with an unknown family, reads no family.
    assert child_keep_warm._WarmState.parse(_label(s="w", t=1)).y is None
    assert child_keep_warm._WarmState.parse(_label(s="w", y="other", t=1)).y is None


async def test_warm_state_for_labels_uses_the_family_stamp() -> None:
    """No harness lookup: the label's ``y`` picks the per-family rule."""
    now = 1_000_000
    claude_warm = _label(s="w", y="claude", t=1, u=now - 100, w=now + 100)
    claude_stale = _label(s="w", y="claude", t=1, u=now - 3601, w=now + 100)
    codex_hit = _label(s="w", y="codex", t=1, u=now - 1200, w=now, o=[now - 1200, 1])
    codex_stale = _label(s="w", y="codex", t=1, u=now - 2400, w=now, o=[now - 2400, 1])
    codex_miss = _label(s="w", y="codex", t=1, u=now - 1200, w=now, o=[now - 1200, 0])

    def _state(labels: dict[str, str], *, archived: bool = False, busy: bool = False) -> Any:
        return warm_state_for_labels(labels, archived=archived, busy=busy, now=now)

    assert _state({KEEP_WARM_LABEL: claude_warm}) == "warm"
    assert _state({KEEP_WARM_LABEL: claude_stale}) == "cold"
    assert _state({KEEP_WARM_LABEL: codex_hit}) == "warm"
    assert _state({KEEP_WARM_LABEL: codex_stale}) == "cold"
    assert _state({KEEP_WARM_LABEL: codex_miss}) == "cold"
    # Busy wins over the clock / observation: the next turn touches the cache.
    assert _state({KEEP_WARM_LABEL: claude_stale}, busy=True) == "warm"
    assert _state({}, busy=True) is None
    # Archived, no labels, and a label predating the family stamp read None.
    assert _state({KEEP_WARM_LABEL: claude_warm}, archived=True) is None
    assert _state({}) is None
    assert _state({KEEP_WARM_LABEL: _label(s="w", t=1, u=now - 100)}) is None
    assert _state({"omnigent.keep_warm_stats": "{}"}) is None


async def test_warm_state_for_labels_falls_back_to_the_harness_family() -> None:
    """No label or a pre-stamp label reads per the resolved harness family."""
    now = 1_000_000
    # No label: cold when idle, warm while busy, None without a family.
    assert (
        warm_state_for_labels({}, archived=False, busy=False, now=now, family="claude") == "cold"
    )
    assert warm_state_for_labels({}, archived=False, busy=True, now=now, family="claude") == "warm"
    assert warm_state_for_labels({}, archived=False, busy=False, now=now) is None
    # A label predating the family stamp uses the resolved family's rule.
    stale_codex = _label(s="w", t=1, u=now - 1200, o=[now - 2400, 1])
    hit_codex = _label(s="w", t=1, u=now - 1200, o=[now - 1200, 1])
    assert (
        warm_state_for_labels(
            {KEEP_WARM_LABEL: stale_codex}, archived=False, busy=False, now=now, family="codex"
        )
        == "cold"
    )
    assert (
        warm_state_for_labels(
            {KEEP_WARM_LABEL: hit_codex}, archived=False, busy=False, now=now, family="codex"
        )
        == "warm"
    )
    # Archived and mirrored rows read None whatever the family says.
    assert warm_state_for_labels({}, archived=True, busy=False, now=now, family="claude") is None
    assert (
        warm_state_for_labels(
            {_WRAPPER_LABEL_KEY: _MIRRORED_CLAUDE_WRAPPER},
            archived=False,
            busy=False,
            now=now,
            family="claude",
        )
        is None
    )


@pytest.mark.parametrize(
    ("family", "fresh_age", "stale_age"),
    [("claude", 3599, 3600), ("codex", 1799, 1800)],
)
async def test_unlabelled_idle_warm_state_uses_last_real_turn(
    family: str, fresh_age: int, stale_age: int
) -> None:
    now = 1_000_000

    def state(age: int, *, cold_after_s: int | None = None) -> str | None:
        return warm_state_for_labels(
            {RUNNING_SINCE_LABEL_KEY: str(now - age)},
            archived=False,
            busy=False,
            now=now,
            family=family,
            cold_after_s=cold_after_s,
        )

    assert state(fresh_age) == "warm"
    assert state(stale_age) == "cold"
    assert (
        warm_state_for_labels(
            {
                RUNNING_SINCE_LABEL_KEY: str(now - 7200),
                "omnigent.last_real_turn_settled": str(now - fresh_age),
            },
            archived=False,
            busy=False,
            now=now,
            family=family,
        )
        == "warm"
    )
    assert state(stale_age, cold_after_s=0) == "warm"
    assert state(599, cold_after_s=600) == "cold"
    assert state(600, cold_after_s=600) == "cold"
    assert (
        warm_state_for_labels(
            {RUNNING_SINCE_LABEL_KEY: str(now - 1)},
            archived=False,
            busy=False,
            now=now,
        )
        is None
    )
    # A turn-start stamp alone does not supersede a keep-warm observation.
    assert (
        warm_state_for_labels(
            {
                RUNNING_SINCE_LABEL_KEY: str(now - 1),
                KEEP_WARM_LABEL: _label(s="c", y=family, why="cap", t=now - 7200),
            },
            archived=False,
            busy=False,
            now=now,
        )
        == "cold"
    )
    if family == "codex":
        assert (
            warm_state_for_labels(
                {
                    "omnigent.last_real_turn_settled": str(now - 1),
                    KEEP_WARM_LABEL: _label(s="w", y="codex", t=now - 100, o=[now - 100, 0]),
                },
                archived=False,
                busy=False,
                now=now,
            )
            == "warm"
        )
    assert (
        warm_state_for_labels(
            {"omnigent.last_real_turn_settled": str(now - 1)},
            archived=True,
            busy=False,
            now=now,
            family=family,
        )
        is None
    )


@pytest.mark.parametrize("family", ["claude", "codex"])
@pytest.mark.parametrize(
    "age,cold_after,expected",
    [
        (33, None, "warm"),
        (33, 60, "warm"),
        (60, 60, "cold"),
        (-1, None, "cold"),
        (3600, None, "cold"),
    ],
)
async def test_new_settled_turn_overrides_expired_keep_warm_label(
    family: str, age: int, cold_after: int | None, expected: str
) -> None:
    now = 1792671498
    labels = {
        KEEP_WARM_LABEL: _label(
            s="c", why="exp", y=family, c=1792666657, u=1792666657, w=1792670257
        ),
        "omnigent.last_real_turn_settled": str(now - age),
    }
    assert (
        warm_state_for_labels(
            labels, archived=False, busy=False, now=now, family=family, cold_after_s=cold_after
        )
        == expected
    )


@pytest.mark.parametrize("reason", ["native_status", "card", "unknown"])
async def test_skipped_receipt_stays_visible_until_recovery_or_expiry(
    harness: _Harness, reason: str
) -> None:
    u = harness.now - _CLAUDE_INTERVAL_S
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None
    assert await harness.sweeper.settle_receipt(
        main.id, {"attempt_id": state.a, "outcome": "skipped", "reason": reason}
    )
    for _ in range(2):
        conv = harness.store.get_conversation(main.id)
        status = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
        assert status is not None
        assert (status["state"], status["stop_reason"], status["last_reason"]) == (
            "paused",
            "skipped",
            reason,
        )
        assert status["total"]["pings"] == 0
        await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None and state.f == 0 and state.u == u
    assert await harness.sweeper.settle_receipt(main.id, {"attempt_id": state.a, "outcome": "ok"})
    conv = harness.store.get_conversation(main.id)
    status = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert status is not None and status["state"] == "on" and status["last_reason"] is None
    harness.clock.now += _CLAUDE_INTERVAL_S
    await _tick(harness)
    state = _read_label(harness, main.id)
    assert state is not None
    await harness.sweeper.settle_receipt(
        main.id, {"attempt_id": state.a, "outcome": "skipped", "reason": reason}
    )
    harness.clock.now += _SLACK_S + 1
    await _tick(harness)
    conv = harness.store.get_conversation(main.id)
    status = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert status is not None
    assert (status["stop_reason"], status["last_reason"]) == ("expired", reason)
    assert harness.notices.lines == []


async def test_warm_state_from_label_cold_after_zero_never_reads_cold() -> None:
    """cold_after_s == 0: warm for an unlabelled or cold label on both families."""
    now = 1_000_000
    cold_cap = _label(s="c", why="cap", y="claude", t=1, u=now - 7200)
    for harness_id in ("claude-native", "codex-native"):
        assert (
            warm_state_from_label(
                None, archived=False, harness=harness_id, busy=False, now=now, cold_after_s=0
            )
            == "warm"
        )
        assert (
            warm_state_from_label(
                cold_cap,
                archived=False,
                harness=harness_id,
                busy=False,
                now=now,
                cold_after_s=0,
            )
            == "warm"
        )
    # The archived and unresolved-family refusals outrank the never-cold value.
    assert (
        warm_state_from_label(
            None, archived=True, harness="claude-native", busy=False, now=now, cold_after_s=0
        )
        is None
    )
    assert (
        warm_state_from_label(
            None, archived=False, harness="opencode-native", busy=False, now=now, cold_after_s=0
        )
        is None
    )


async def test_warm_state_for_labels_cold_after_zero_never_reads_cold() -> None:
    """A known family with cold_after_s == 0 reads warm even with no label."""
    now = 1_000_000
    assert (
        warm_state_for_labels(
            {}, archived=False, busy=False, now=now, family="claude", cold_after_s=0
        )
        == "warm"
    )
    assert (
        warm_state_for_labels(
            {KEEP_WARM_LABEL: _label(s="c", why="cap", y="codex", u=now - 7200)},
            archived=False,
            busy=False,
            now=now,
            cold_after_s=0,
        )
        == "warm"
    )
    # Archived and mirrored rows read None whatever the family says.
    assert (
        warm_state_for_labels(
            {}, archived=True, busy=False, now=now, family="claude", cold_after_s=0
        )
        is None
    )
    assert (
        warm_state_for_labels(
            {_WRAPPER_LABEL_KEY: _MIRRORED_CLAUDE_WRAPPER},
            archived=False,
            busy=False,
            now=now,
            family="claude",
            cold_after_s=0,
        )
        is None
    )


async def test_warm_state_cold_after_positive_uses_the_last_touch_clock() -> None:
    """N > 0: warm iff the label's ``u`` is inside N; codex ``o`` is ignored."""
    now = 1_000_000
    fresh = _label(s="c", why="cap", y="claude", t=1, u=now - 599)
    stale = _label(s="w", y="claude", t=1, u=now - 601, w=now + 3600)
    codex_fresh_miss = _label(s="w", y="codex", t=1, u=now - 599, o=[now - 599, 0])

    def state(
        label: str | None, *, busy: bool = False, cold_after_s: int | None = 600
    ) -> str | None:
        return warm_state_from_label(
            label,
            archived=False,
            harness="claude-native",
            busy=busy,
            now=now,
            cold_after_s=cold_after_s,
        )

    assert state(fresh) == "warm"
    assert state(stale) == "cold"
    assert state(codex_fresh_miss) == "warm"
    # Under N a missing or unparsable label is cold, not a pill-less None.
    assert state(None) == "cold"
    assert state("{not a label") == "cold"
    # Without N the per-family rule keeps reading None for no usable label.
    assert state(None, cold_after_s=None) is None
    assert state(None, busy=True) == "warm"
    # A known family and no label reads cold under N unless busy.
    assert (
        warm_state_for_labels(
            {}, archived=False, busy=False, now=now, family="codex", cold_after_s=600
        )
        == "cold"
    )
    assert (
        warm_state_for_labels(
            {}, archived=False, busy=True, now=now, family="codex", cold_after_s=600
        )
        == "warm"
    )
    assert (
        warm_state_for_labels(
            {KEEP_WARM_LABEL: fresh}, archived=False, busy=False, now=now, cold_after_s=600
        )
        == "warm"
    )


async def test_cold_after_for_reads_the_agent_row(harness: _Harness) -> None:
    """The agent row's coldAfterSeconds: 0 for the set agent, None otherwise."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": False, "child": False, "coldAfterSeconds": 0}}
    }
    main = _main(harness)
    assert harness.sweeper.cold_after_for(main, harness.prefs) == 0
    assert harness.sweeper.cold_after_for(main, None) is None

    settings = read_keep_warm_settings(harness.prefs, RESERVED_USER_LOCAL)
    assert cold_after_for_agent(settings, _CLAUDE_AGENT) == 0
    assert cold_after_for_agent(settings, _CODEX_AGENT) is None
    assert cold_after_for_agent(settings, None) is None

    other = _main(harness, agent_id=_CODEX_AGENT)
    assert harness.sweeper.cold_after_for(other, harness.prefs) is None

    class _RaisingPrefs:
        def get(self, _owner: str) -> None:
            raise RuntimeError("preferences unavailable")

    assert harness.sweeper.cold_after_for(main, _RaisingPrefs()) is None


async def test_cells_drive_ping_receipt_bulk_cold_after_and_scan_window(harness: _Harness) -> None:
    touched = harness.now - 3301
    main = _main(harness, running_since=touched, labels={KEEP_WARM_LABEL: _warm_label(t=touched)})
    harness.store.set_host_id(main.id, _HOST_ID, workspace="/opt/work/project")
    other = _main(harness)
    harness.prefs.keep_warm = {
        "default": {"main": True, "coldAfterSeconds": 0},
        "agents": {_CLAUDE_AGENT: {"coldAfterSeconds": 0}},
        "cells": {
            _HOST_ID: {
                "harness:claude-native": {
                    "main": True,
                    "coldAfterSeconds": 172800,
                    "maxSeconds": 172800,
                },
            },
        },
    }
    main = harness.store.get_conversation(main.id)
    assert main is not None
    assert harness.sweeper.cold_after_for_many([main, other], harness.prefs) == {
        main.id: 172800,
        other.id: None,
    }
    await _tick(harness)
    assert [ping["session_id"] for ping in harness.forward.pings()] == [main.id]
    assert harness.sweeper._scan_window_s == 173100
    await _settle(harness, main.id)
    settled = _read_label(harness, main.id)
    assert settled is not None and settled.s == "w" and settled.why is None
    assert settled.w == harness.now + 3600


async def test_cells_pi_gate_uses_host_template_and_no_server_ping(harness: _Harness) -> None:
    main = _main(harness, harness_override="pi", running_since=harness.now - 100)
    main = replace(main, host_id=_HOST_ID)
    harness.prefs.keep_warm = {
        "default": {"main": True},
        "cells": {_HOST_ID: {"harness:pi": {"main": True}, "ca_off": {}}},
    }
    settings = read_keep_warm_settings(harness.prefs, RESERVED_USER_LOCAL)
    assert child_keep_warm.pi_cache_warming_allowed(main, settings, harness.now)
    assert not child_keep_warm.pi_cache_warming_allowed(
        replace(main, host_id="other"), settings, harness.now
    )
    assert not child_keep_warm.pi_cache_warming_allowed(
        replace(main, labels={**main.labels, AGENT_TEMPLATE_ID_LABEL: "ca_off"}),
        settings,
        harness.now,
    )
    await _tick(harness)
    assert harness.forward.pings() == []


async def test_cold_after_batch_applies_default_and_exception_identity(harness: _Harness) -> None:
    harness.prefs.keep_warm = {
        "default": {"coldAfterSeconds": 0},
        "agents": {
            "harness:claude-native": {"coldAfterSeconds": 600},
            _CLAUDE_AGENT: {"coldAfterSeconds": 120},
            "ca_42": {"coldAfterSeconds": 180},
        },
    }
    default = _main(harness, agent_id=None, harness_override="codex-native")
    by_harness = _main(harness, agent_id=_CODEX_AGENT)
    direct = _main(harness)
    template = _main(harness, labels={AGENT_TEMPLATE_ID_LABEL: "ca_42"})
    cold_after = harness.sweeper.cold_after_for_many(
        [default, by_harness, direct, template], harness.prefs
    )
    assert cold_after == {
        default.id: 0,
        by_harness.id: 600,
        direct.id: 120,
        template.id: 180,
    }
    assert (
        warm_state_for_labels(
            {},
            archived=False,
            busy=False,
            now=harness.now,
            family="codex",
            cold_after_s=cold_after[default.id],
        )
        == "warm"
    )


async def test_cold_after_batch_keeps_direct_rows_when_harness_read_fails(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from botocore.exceptions import ClientError

    import omnigent.runtime as runtime

    harness.prefs.keep_warm = {
        "default": {"coldAfterSeconds": 0},
        "agents": {
            "harness:claude-native": {"coldAfterSeconds": 600},
            _CLAUDE_AGENT: {"coldAfterSeconds": 120},
            "ca_42": {"coldAfterSeconds": 180},
        },
    }
    template = _main(harness, labels={AGENT_TEMPLATE_ID_LABEL: "ca_42"})
    direct = _main(harness)
    fallback = _main(harness, agent_id=_CODEX_AGENT, harness_override="")
    reads: list[str] = []
    monkeypatch.setattr(
        "omnigent.runtime._globals._agent_store",
        SimpleNamespace(
            get=lambda agent_id: (
                reads.append(agent_id)
                or SimpleNamespace(id=agent_id, bundle_location="bundle", operator_authored=False)
            )
        ),
    )

    def failing_load(*_args: Any, **_kwargs: Any) -> None:
        raise ClientError({"Error": {"Code": "500", "Message": "unavailable"}}, "GetObject")

    monkeypatch.setattr(runtime, "get_agent_cache", lambda: SimpleNamespace(load=failing_load))
    assert harness.sweeper.cold_after_for_many([template, direct, fallback], harness.prefs) == {
        template.id: 180,
        direct.id: 120,
        fallback.id: 0,
    }
    assert reads == [_CODEX_AGENT]


async def test_cold_after_batch_shares_bundle_with_distinct_session_harnesses(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.runtime as runtime
    from omnigent.runtime import workflow

    harness.prefs.keep_warm = {
        "default": {"coldAfterSeconds": 0},
        "agents": {
            "harness:claude-native": {"coldAfterSeconds": 600},
            "harness:codex-native": {"coldAfterSeconds": 900},
        },
    }
    parent = _parent(harness)
    base = _child(
        harness, parent.id, agent_id=_CLAUDE_AGENT, harness_override="", title="researcher:base"
    )
    sub = _child(
        harness,
        parent.id,
        agent_id=_CLAUDE_AGENT,
        harness_override="",
        sub_agent_name="codex-head",
        title="researcher:sub",
    )
    override = _child(
        harness,
        parent.id,
        agent_id=_CLAUDE_AGENT,
        harness_override="codex-native",
        title="researcher:override",
    )
    reads: list[str] = []
    loads: list[str] = []
    agent = SimpleNamespace(id=_CLAUDE_AGENT, bundle_location="bundle", operator_authored=False)
    monkeypatch.setattr(
        "omnigent.runtime._globals._agent_store",
        SimpleNamespace(get=lambda agent_id: reads.append(agent_id) or agent),
    )
    root_executor = SimpleNamespace(config={"harness": "claude-native"}, type="native")
    sub_executor = SimpleNamespace(config={"harness": "codex-native"}, type="native")
    loaded = SimpleNamespace(spec=SimpleNamespace(executor=root_executor))
    monkeypatch.setattr(
        runtime,
        "get_agent_cache",
        lambda: SimpleNamespace(
            load=lambda agent_id, *_args, **_kwargs: loads.append(agent_id) or loaded
        ),
    )
    monkeypatch.setattr(
        workflow,
        "_find_spec_by_name",
        lambda _spec, name: (
            SimpleNamespace(executor=sub_executor) if name == "codex-head" else None
        ),
    )

    assert harness.sweeper.cold_after_for_many([base, sub, override], harness.prefs) == {
        base.id: 600,
        sub.id: 900,
        override.id: 900,
    }
    assert reads == [_CLAUDE_AGENT]
    assert loads == [_CLAUDE_AGENT]


class _CountingPrefs(_Prefs):
    """A ``_Prefs`` that counts its reads."""

    def __init__(self, keep_warm: dict[str, Any] | None = None) -> None:
        super().__init__(keep_warm)
        self.reads = 0

    def get(self, owner: str) -> dict[str, Any] | None:
        self.reads += 1
        return super().get(owner)


async def test_cold_after_for_many_reads_settings_once_per_owner(harness: _Harness) -> None:
    """One preferences read serves every row; each row still gets its own agent."""
    prefs = _CountingPrefs(
        {
            "agents": {
                _CLAUDE_AGENT: {"coldAfterSeconds": 0},
                _CODEX_AGENT: {"coldAfterSeconds": 900},
            }
        }
    )
    parent = _parent(harness)
    claude_child = _child(harness, parent.id, agent_id=_CLAUDE_AGENT, title="researcher:claude")
    codex_child = _child(
        harness,
        parent.id,
        agent_id=_CODEX_AGENT,
        harness_override="codex-native",
        title="researcher:codex",
    )

    result = harness.sweeper.cold_after_for_many([claude_child, codex_child], prefs)

    assert prefs.reads == 1
    assert result == {claude_child.id: 0, codex_child.id: 900}

    unset = _child(harness, parent.id, agent_id=_CLAUDE_SDK_AGENT, title="researcher:unset")
    assert harness.sweeper.cold_after_for_many([unset], prefs) == {unset.id: None}
    assert prefs.reads == 2

    class _RaisingPrefs:
        def get(self, _owner: str) -> None:
            raise RuntimeError("preferences unavailable")

    assert harness.sweeper.cold_after_for_many([claude_child], _RaisingPrefs()) == {
        claude_child.id: None
    }


@pytest.mark.parametrize("preloaded", [False, True])
async def test_cold_after_for_many_deduplicates_ancestors_and_owner_grants(
    harness: _Harness, db_uri: str, monkeypatch: pytest.MonkeyPatch, preloaded: bool
) -> None:
    roots = [_parent(harness), _parent(harness)]
    middle = _child(harness, roots[0].id)
    children = [_child(harness, middle.id, title=f"researcher:child-{i}") for i in range(12)]
    other = _child(harness, roots[1].id)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for owner, root in zip(["alice", "bob"], roots, strict=True):
        permissions.ensure_user(owner)
        permissions.grant(owner, root.id, LEVEL_OWNER)
    permissions.grant("bob", roots[0].id, LEVEL_OWNER)
    harness.sweeper._permission_store = permissions
    single_reads: list[str] = []
    batch_reads: list[set[str]] = []
    grant_reads: list[str] = []
    grant_batches: list[set[str]] = []
    settings_reads: list[str] = []
    get_one = harness.store.get_conversation
    get_many = harness.store.get_conversations
    get_grants = permissions.list_for_session
    get_grant_batch = permissions.list_for_sessions

    def single(session_id: str) -> Conversation | None:
        single_reads.append(session_id)
        return get_one(session_id)

    def batch(session_ids: list[str]) -> dict[str, Conversation]:
        batch_reads.append(set(session_ids))
        return get_many(session_ids)

    def grants(session_id: str, **kwargs: Any) -> Any:
        grant_reads.append(session_id)
        return get_grants(session_id, **kwargs)

    def batch_grants(session_ids: list[str]) -> Any:
        grant_batches.append(set(session_ids))
        return {
            sid: list(reversed(grants)) for sid, grants in get_grant_batch(session_ids).items()
        }

    class OwnerPrefs:
        def get(self, owner: str) -> dict[str, Any]:
            settings_reads.append(owner)
            return {
                "settings": {
                    "keep_warm": {
                        "agents": {
                            _CLAUDE_AGENT: {"coldAfterSeconds": 0 if owner == "alice" else 900},
                        }
                    }
                }
            }

    monkeypatch.setattr(harness.store, "get_conversation", single)
    monkeypatch.setattr(harness.store, "get_conversations", batch)
    monkeypatch.setattr(permissions, "list_for_session", grants)
    monkeypatch.setattr(permissions, "list_for_sessions", batch_grants)
    inputs = [*children, other]
    expected: dict[str, int | None] = {**{child.id: 0 for child in children}, other.id: 900}
    if preloaded:
        inputs += [middle, *roots]
        expected.update({middle.id: 0, roots[0].id: None, roots[1].id: None})
    assert harness.sweeper.cold_after_for_many(inputs, OwnerPrefs()) == expected
    assert single_reads == []
    assert batch_reads == ([] if preloaded else [{middle.id, roots[1].id}, {roots[0].id}])
    assert grant_reads == []
    assert grant_batches == [{root.id for root in roots}]
    assert sorted(settings_reads) == ["alice", "bob"]

    # The next read batch must see a changed root grant, even with the same rows.
    permissions.revoke("alice", roots[0].id)
    permissions.grant("bob", roots[0].id, LEVEL_OWNER)
    assert harness.sweeper.cold_after_for_many([*children, other], OwnerPrefs()) == {
        child.id: 900 for child in [*children, other]
    }
    assert settings_reads[-1] == "bob" and len(settings_reads) == 3
    assert grant_reads == []
    assert grant_batches == [{root.id for root in roots}] * 2


@pytest.mark.parametrize(
    "failure", ["batch", "ancestor", "grant_batch", "grant", "settings", "missing"]
)
async def test_cold_after_batch_preserves_fallbacks_and_isolates_failures(
    harness: _Harness,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    roots = [_parent(harness), _parent(harness)]
    children = [_child(harness, root.id) for root in roots]
    permissions = SqlAlchemyPermissionStore(db_uri)
    for owner, root in zip(["alice", "bob"], roots, strict=True):
        permissions.ensure_user(owner)
        permissions.grant(owner, root.id, LEVEL_OWNER)
    harness.sweeper._permission_store = permissions
    get_one = harness.store.get_conversation
    get_many = harness.store.get_conversations
    get_grants = permissions.list_for_session
    get_grant_batch = permissions.list_for_sessions

    def single(sid: str) -> Conversation | None:
        if failure == "ancestor" and sid == roots[0].id:
            raise RuntimeError("ancestor unavailable")
        return get_one(sid)

    def batch(sids: list[str]) -> dict[str, Conversation]:
        if failure in {"batch", "ancestor"}:
            raise RuntimeError("batch unavailable")
        rows = get_many(sids)
        if failure == "missing":
            rows.pop(roots[0].id, None)
        return rows

    def grants(sid: str, **kwargs: Any) -> Any:
        if failure == "grant" and sid == roots[0].id:
            raise RuntimeError("grants unavailable")
        return get_grants(sid, **kwargs)

    def batch_grants(sids: list[str]) -> Any:
        if failure in {"grant_batch", "grant"}:
            raise RuntimeError("grant batch unavailable")
        return get_grant_batch(sids)

    class OwnerPrefs:
        def get(self, owner: str) -> dict[str, Any]:
            if failure == "settings" and owner == "alice":
                raise RuntimeError("preferences unavailable")
            seconds = {"alice": 0, "bob": 900, RESERVED_USER_LOCAL: 600}[owner]
            return {
                "settings": {
                    "keep_warm": {
                        "agents": {
                            _CLAUDE_AGENT: {"coldAfterSeconds": seconds},
                        }
                    }
                }
            }

    monkeypatch.setattr(harness.store, "get_conversation", single)
    monkeypatch.setattr(harness.store, "get_conversations", batch)
    monkeypatch.setattr(permissions, "list_for_session", grants)
    monkeypatch.setattr(permissions, "list_for_sessions", batch_grants)
    expected = 0 if failure in {"batch", "grant_batch"} else 600 if failure == "missing" else None
    assert harness.sweeper.cold_after_for_many(children, OwnerPrefs()) == {
        children[0].id: expected,
        children[1].id: 900,
    }
    if failure in {"batch", "ancestor"}:
        assert "Collaboration ancestor batch read failed" in caplog.text
    if failure in {"grant_batch", "grant"}:
        assert "Collaboration owner batch read failed" in caplog.text


@pytest.mark.parametrize("error_type", [RuntimeError, ImportError])
async def test_cold_after_batch_unexpected_owner_failure_defaults_every_session(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
) -> None:
    parent = _parent(harness)
    children = [_child(harness, parent.id, title=f"researcher:child-{i}") for i in range(2)]
    prefs = _CountingPrefs({"agents": {_CLAUDE_AGENT: {"coldAfterSeconds": 0}}})

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise error_type("owner resolution unavailable")

    monkeypatch.setattr(child_keep_warm, "collab_owners_for", unavailable)
    assert harness.sweeper.cold_after_for_many(children, prefs) == {
        child.id: None for child in children
    }
    assert prefs.reads == 0
    assert "Keep-warm cold-after owner batch failed" in caplog.text


async def test_cold_after_batch_without_auth_does_not_read_ancestors(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = _parent(harness)
    child = _child(harness, parent.id)
    prefs = _CountingPrefs({"agents": {_CLAUDE_AGENT: {"coldAfterSeconds": 0}}})

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("auth-off owner resolution read an ancestor")

    monkeypatch.setattr(harness.store, "get_conversation", unexpected)
    monkeypatch.setattr(harness.store, "get_conversations", unexpected)
    assert harness.sweeper.cold_after_for_many([child, child], prefs) == {child.id: 0}
    assert prefs.reads == 1


@pytest.mark.parametrize("shape", ["deep", "cycle", "mixed"])
async def test_collab_owner_batch_matches_bounded_single_walk(
    harness: _Harness, db_uri: str, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    count = 35 if shape == "deep" else 3
    rows = {
        str(i): Conversation(
            id=str(i),
            root_conversation_id=str(count - 1),
            created_at=1,
            updated_at=1,
            parent_conversation_id=(
                str(i + 1) if i + 1 < count else "0" if shape == "cycle" else None
            ),
        )
        for i in range(count)
    }
    if shape == "mixed":
        # Two root branches at different depths; the first loses its parent
        # above an existing middle row, while the other still reaches root 6.
        parents = {"0": "2", "2": "4", "1": "3", "3": "5", "5": "6", "6": None}
        rows = {
            sid: Conversation(
                id=sid,
                root_conversation_id="6",
                created_at=1,
                updated_at=1,
                parent_conversation_id=parent_id,
            )
            for sid, parent_id in parents.items()
        }
    permissions = SqlAlchemyPermissionStore(db_uri)
    monkeypatch.setattr(harness.store, "get_conversation", rows.get)
    monkeypatch.setattr(
        harness.store,
        "get_conversations",
        lambda ids: {sid: rows[sid] for sid in ids if sid in rows},
    )
    monkeypatch.setattr(
        permissions,
        "list_for_session",
        lambda sid, **kwargs: (
            [SimpleNamespace(user_id=f"owner-{sid}", level=LEVEL_OWNER)],
            None,
        ),
    )
    monkeypatch.setattr(
        permissions,
        "list_for_sessions",
        lambda ids: {
            sid: [SimpleNamespace(user_id=f"owner-{sid}", level=LEVEL_OWNER)] for sid in ids
        },
    )
    inputs = [rows["0"], rows["1"]]
    expected = (
        {"0": "owner-32", "1": "owner-33"}
        if shape == "deep"
        else {
            "0": "owner-2",
            "1": "owner-0",
        }
    )
    if shape == "mixed":
        expected = {"0": "owner-2", "1": "owner-6"}
    assert {
        row.id: collab.collab_owner_for(row, harness.store, permissions) for row in inputs
    } == expected
    assert collab.collab_owners_for(inputs, harness.store, permissions) == expected


async def test_cold_after_edge_publishes_once_without_a_label_write(harness: _Harness) -> None:
    """The N edge passes under an unchanged label: exactly one publish, no write."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 600}}
    }
    parent = _parent(harness)
    u = harness.now - 100
    # Pre-stamp the family so the tick's own stamp is not a label write.
    label = _label(
        s="w",
        y="claude",
        t=u,
        c=u,
        u=u,
        w=u + _CLAUDE_INTERVAL_S + _SLACK_S,
    )
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: label},
        running_since=u,
    )
    stored_before = harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL]

    harness.clock.now = u + 100  # inside N=600
    await _tick(harness)
    assert harness.published == []
    assert harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL] == stored_before

    harness.clock.now = u + 620  # the edge lands inside this tick's interval
    await _tick(harness)
    assert harness.published == [(child.id, None)]
    assert harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL] == stored_before

    harness.clock.now = u + 620 + int(harness.sweeper._interval)
    await _tick(harness)
    assert harness.published == [(child.id, None)]


async def test_cold_after_edge_between_irregular_ticks_publishes_once(harness: _Harness) -> None:
    """An edge in the gap past a 60 s interval still flips the pill exactly once."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 600}}
    }
    parent = _parent(harness)
    u = 1000
    # Pre-stamp the family so the tick's own stamp is not a label write.
    label = _label(s="w", y="claude", t=u, c=u, u=u, w=u + _CLAUDE_INTERVAL_S + _SLACK_S)
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: label}, running_since=u)
    stored_before = harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL]

    harness.clock.now = 1599  # inside N=600: the quiet pre-edge tick
    await _tick(harness)
    assert harness.published == []

    # Spacing 62 s > the 60 s interval; the edge at 1600 fell in the gap.
    harness.clock.now = 1661
    await _tick(harness)
    assert harness.published == [(child.id, None)]
    assert harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL] == stored_before

    harness.clock.now = 1722
    await _tick(harness)
    assert harness.published == [(child.id, None)]


async def test_cold_after_edge_with_a_stop_reason_write_publishes_once(harness: _Harness) -> None:
    """A tick that also writes the stop reason still publishes the pill edge once."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 600}}
    }
    parent = _parent(harness)
    u = 1000
    label = _label(s="w", y="claude", t=u, c=u, u=u, w=u + _CLAUDE_INTERVAL_S + _SLACK_S)
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: label}, running_since=u)

    harness.clock.now = 1599
    await _tick(harness)
    assert harness.published == []

    harness.liveness.runner_online = False  # this tick's only label change is k
    harness.clock.now = 1661
    await _tick(harness)
    assert harness.published == [(child.id, None)]
    state = _read_label(harness, child.id)
    assert state is not None and state.s == "w" and state.k == "runner"

    harness.clock.now = 1722
    await _tick(harness)
    assert harness.published == [(child.id, None)]


@pytest.mark.parametrize(
    ("source", "cold_after", "expected"),
    [
        ("agent", 0, "warm"),
        ("default", 0, "warm"),
        ("harness", 0, "warm"),
        ("template", 0, "warm"),
        ("agent", None, "cold"),
    ],
)
async def test_expired_warm_label_publishes_the_cold_after_pill(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    cold_after: int | None,
    expected: str,
) -> None:
    """The exp publish resolves the pill through the started sweeper.

    A ``coldAfterSeconds: 0`` agent's expired label still publishes warm;
    with no setting the same publish reads cold.
    """
    agent_row: dict[str, Any] = {"main": True, "child": True}
    if cold_after is not None:
        agent_row["coldAfterSeconds"] = cold_after
    if source == "default":
        harness.prefs.keep_warm = {"default": agent_row, "agents": {}}
    else:
        key = {
            "agent": _CLAUDE_AGENT,
            "harness": "harness:claude-native",
            "template": "ca_42",
        }[source]
        harness.prefs.keep_warm = {"agents": {key: agent_row}}
    parent = _parent(harness)
    u = harness.now - 20 * 60
    child = _child(
        harness,
        parent.id,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=u, w=harness.now - 60),
            **({AGENT_TEMPLATE_ID_LABEL: "ca_42"} if source == "template" else {}),
        },
        running_since=u,
    )
    published_events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(session_live_state, "_store", harness.store)
    monkeypatch.setattr(
        session_live_state,
        "submit",
        lambda _description, fn, *args, **_kwargs: fn(*args),
    )
    monkeypatch.setattr(
        runtime_session_stream,
        "publish",
        lambda session_id, payload: published_events.append((session_id, payload)),
    )
    monkeypatch.setattr(
        child_keep_warm,
        "_publish_child_status_to_parent",
        helpers_module._publish_child_status_to_parent,
    )

    async def _idle_run() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(harness.sweeper, "_run", _idle_run)
    await harness.sweeper.start(harness.sweeper._app)
    try:
        await _tick(harness)
    finally:
        await harness.sweeper.shutdown()

    state = _read_label(harness, child.id)
    assert state is not None and state.s == "c" and state.why == "exp"
    events = [payload for session_id, payload in published_events if session_id == parent.id]
    assert len(events) == 1
    assert events[0]["child"]["warm_state"] == expected


async def test_cold_after_for_session_only_reads_a_started_sweeper(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No started sweeper reads None; ``start`` registers and ``shutdown`` clears."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 0}}
    }
    parent = _parent(harness)
    child = _child(harness, parent.id)
    monkeypatch.setattr(child_keep_warm, "_sweeper", None)
    assert child_keep_warm.cold_after_for_session(child) is None

    async def _idle_run() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(harness.sweeper, "_run", _idle_run)
    await harness.sweeper.start(harness.sweeper._app)
    try:
        assert child_keep_warm.cold_after_for_session(child) == 0
    finally:
        await harness.sweeper.shutdown()
    assert child_keep_warm.cold_after_for_session(child) is None


async def test_scan_window_covers_the_cold_after_bound(harness: _Harness) -> None:
    """Reading settings grows the candidate window past a long cold-after N."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 172800}}
    }

    await harness.sweeper._settings_for(RESERVED_USER_LOCAL, harness.now, {})

    assert harness.sweeper._scan_window_s >= 172800 + _SLACK_S


async def test_zero_cold_after_agent_still_pings(harness: _Harness) -> None:
    """A 0 cold-after row never reads cold; pings still fire on schedule."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True, "coldAfterSeconds": 0}}
    }
    u = harness.now - 55 * 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["session_id"] == main.id
    state = _read_label(harness, main.id)
    assert state is not None and state.s == "w" and state.a is not None


async def test_keep_warm_family_helpers_read_harness_and_label() -> None:
    """The family helpers map supported harnesses and the label's ``y`` stamp."""
    from omnigent.harness_plugins import capabilities_by_harness

    registry = capabilities_by_harness()
    for harness_id, family in (
        ("claude-native", "claude"),
        ("claude-sdk", "claude"),
        ("codex-native", "codex"),
        ("codex", "codex"),
    ):
        assert registry[harness_id]["keep_warm_family"] == family
    assert registry["pi"]["keep_warm_family"] == "pi"
    assert registry["pi-native"]["keep_warm_family"] == "pi"
    assert child_keep_warm.keep_warm_family_for_harness("claude-native") == "claude"
    assert child_keep_warm.keep_warm_family_for_harness("claude-sdk") == "claude"
    assert child_keep_warm.keep_warm_family_for_harness("codex-native") == "codex"
    assert child_keep_warm.keep_warm_family_for_harness("codex") == "codex"
    assert child_keep_warm.keep_warm_family_for_harness("pi") == "pi"
    assert child_keep_warm.keep_warm_family_for_harness("pi-native") == "pi"
    assert child_keep_warm.keep_warm_family_for_harness("opencode-native") is None
    assert child_keep_warm.keep_warm_family_for_harness(None) is None
    assert (
        child_keep_warm.keep_warm_family_from_labels({KEEP_WARM_LABEL: _label(s="w", y="codex")})
        == "codex"
    )
    assert child_keep_warm.keep_warm_family_from_labels({KEEP_WARM_LABEL: _label(s="w")}) is None
    assert child_keep_warm.keep_warm_family_from_labels({}) is None


async def test_pi_warm_state_requires_cache_capability_and_measured_tokens() -> None:
    """An unsupported model or a zero-cache call cannot masquerade as warm."""
    now = 1_800_000_000

    def state(labels: dict[str, str], *, archived: bool = False) -> str | None:
        return warm_state_for_labels(
            labels, archived=archived, busy=True, now=now, family="pi", cold_after_s=0
        )

    assert state({}) is None
    assert (
        warm_state_from_label(
            _label(s="w", w=now + 60),
            archived=False,
            harness="pi",
            busy=False,
            now=now,
        )
        is None
    )
    invalid_ttl = '{"ttl":0,"at":1800000000,"read":1,"write":0}'
    assert state({child_keep_warm.PI_CACHE_LABEL: invalid_ttl}) is None
    no_cache = child_keep_warm.pi_cache_label(300, now - 1, 0, 0)
    assert state({child_keep_warm.PI_CACHE_LABEL: no_cache}) == "cold"
    cached = child_keep_warm.pi_cache_label(300, now - 299, 12, 0)
    assert state({child_keep_warm.PI_CACHE_LABEL: cached}) == "warm"
    expired = child_keep_warm.pi_cache_label(300, now - 300, 0, 12)
    assert state({child_keep_warm.PI_CACHE_LABEL: expired}) == "cold"
    future = child_keep_warm.pi_cache_label(300, now + 1, 12, 0)
    assert state({child_keep_warm.PI_CACHE_LABEL: future}) == "cold"
    assert state({child_keep_warm.PI_CACHE_LABEL: cached}, archived=True) is None
    assert (
        warm_state_for_labels(
            {child_keep_warm.PI_CACHE_LABEL: cached},
            archived=False,
            busy=False,
            now=now,
            family="claude",
        )
        == "cold"
    )


async def test_pi_idle_warming_obeys_owner_switch_and_30_minute_cap(harness: _Harness) -> None:
    now = harness.now
    main = _main(harness, harness_override="pi", running_since=now - 1799)
    child = _child(harness, main.id, harness_override="pi-native", running_since=now - 100)

    def settings(*, main_on: bool, child_on: bool) -> KeepWarmSettings:
        return KeepWarmSettings(
            agents={
                _CLAUDE_AGENT: AgentKeepWarm(
                    main=main_on, child=child_on, interval_s=None, max_s=7200
                )
            },
            host_offline_archive_s=14400,
            migrated_from_legacy_at=None,
            present=True,
        )

    assert child_keep_warm.pi_cache_warming_allowed(
        main, settings(main_on=True, child_on=False), now
    )
    assert not child_keep_warm.pi_cache_warming_allowed(
        main, settings(main_on=False, child_on=True), now
    )
    assert child_keep_warm.pi_cache_warming_allowed(
        child, settings(main_on=False, child_on=True), now
    )
    assert not child_keep_warm.pi_cache_warming_allowed(
        child, settings(main_on=True, child_on=False), now
    )
    assert not child_keep_warm.pi_cache_warming_allowed(
        main, KeepWarmSettings({}, 14400, None, True), now
    )
    enabled = AgentKeepWarm(True, True, None, 7200)
    disabled = AgentKeepWarm(False, False, None, 7200)
    for rows, default, expected in [
        ({}, enabled, True),
        ({"harness:pi": enabled}, disabled, True),
        ({"harness:pi": enabled, _CLAUDE_AGENT: disabled}, enabled, False),
        ({_CLAUDE_AGENT: enabled, "ca_42": disabled}, enabled, False),
    ]:
        selected = replace(main, labels={**main.labels, AGENT_TEMPLATE_ID_LABEL: "ca_42"})
        assert (
            child_keep_warm.pi_cache_warming_allowed(
                selected, KeepWarmSettings(rows, 14400, None, True, default), now
            )
            is expected
        )
    _set_running_since(harness, main.id, now - 1800)
    capped = harness.store.get_conversation(main.id)
    assert capped is not None
    assert not child_keep_warm.pi_cache_warming_allowed(
        capped, settings(main_on=True, child_on=True), now
    )
    _set_running_since(harness, main.id, now + 1)
    future = harness.store.get_conversation(main.id)
    assert future is not None
    assert not child_keep_warm.pi_cache_warming_allowed(
        future, settings(main_on=True, child_on=True), now
    )
    harness.store.set_labels(child.id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    closed = harness.store.get_conversation(child.id)
    assert closed is not None
    assert not child_keep_warm.pi_cache_warming_allowed(
        closed, settings(main_on=True, child_on=True), now
    )
    assert not child_keep_warm.pi_cache_warming_allowed(
        replace(main, archived=True), settings(main_on=True, child_on=True), now
    )


@pytest.mark.parametrize(
    ("harness_id", "family", "interval"),
    [("claude-native", "claude", 3300), ("codex-native", "codex", 1500)],
)
async def test_default_only_row_pings_at_family_interval(
    harness: _Harness, harness_id: str, family: str, interval: int
) -> None:
    harness.prefs.keep_warm = {"default": {"main": True, "child": True}, "agents": {}}
    touched = harness.now - interval - 1
    main = _main(
        harness,
        agent_id=None,
        harness_override=harness_id,
        labels={KEEP_WARM_LABEL: _warm_label(t=touched, interval=interval)},
        running_since=touched,
    )
    await _tick(harness)
    pending = _read_label(harness, main.id)
    assert pending is not None and pending.a is not None
    assert harness.forward.pings() == [
        {
            "session_id": main.id,
            "body": {
                "type": "keep_warm_ping",
                "attempt_id": pending.a,
                "family": family,
                "harness": harness_id,
            },
        }
    ]
    assert (
        await harness.sweeper.settle_receipt(main.id, {"attempt_id": pending.a, "outcome": "ok"})
        is True
    )
    settled = _read_label(harness, main.id)
    assert settled is not None and settled.w == harness.now + interval + _SLACK_S


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("default", True),
        ("harness", True),
        ("direct", True),
        ("template", True),
        ("disabled-template", False),
    ],
)
async def test_keep_warm_exception_tiers_drive_ping(
    harness: _Harness, source: str, expected: bool
) -> None:
    rows: dict[str, dict[str, bool]] = {}
    if source in ("harness", "direct", "template", "disabled-template"):
        rows["harness:claude-native"] = {"main": source == "harness"}
    if source in ("direct", "template", "disabled-template"):
        rows[_CLAUDE_AGENT] = {"main": source == "direct"}
    if source in ("template", "disabled-template"):
        rows["ca_42"] = {"main": source == "template"}
    harness.prefs.keep_warm = {
        "default": {"main": source == "default"},
        "agents": rows,
    }
    touched = harness.now - _CLAUDE_INTERVAL_S - 1
    main = _main(
        harness,
        labels={
            KEEP_WARM_LABEL: _warm_label(t=touched),
            **(
                {AGENT_TEMPLATE_ID_LABEL: "ca_42"}
                if source in ("template", "disabled-template")
                else {}
            ),
        },
        running_since=touched,
    )
    await _tick(harness)
    assert (len(harness.forward.pings()) == 1) is expected
    if expected:
        assert harness.forward.pings()[0]["session_id"] == main.id


async def test_sweeper_stamps_the_family_on_label_writes(harness: _Harness) -> None:
    """A fresh episode and a due ping both persist ``y`` for label readers."""
    main = _main(harness, running_since=harness.now - 50)
    await _tick(harness)
    opened = _read_label(harness, main.id)
    assert opened is not None and opened.y == "claude"

    child = _child(
        harness,
        main.id,
        labels={
            KEEP_WARM_LABEL: _warm_label(
                t=harness.now - 100, u=harness.now - _CLAUDE_INTERVAL_S - 1
            )
        },
        running_since=harness.now - 100,
    )
    assert _read_label(harness, child.id).y is None
    await _tick(harness)
    due = _read_label(harness, child.id)
    assert due is not None and due.y == "claude"
    assert due.a is not None


async def test_keep_warm_status_maps_state_reasons_and_costs() -> None:
    """The status object reads on / paused / stopped / off from the label."""
    now = 1_000_000
    stats = child_keep_warm._WarmStats(
        ep_p=3,
        ep_c=40_000,
        ep_e=True,
        ep_s=now - 3600,
        tot_p=9,
        tot_c=120_000,
        tot_e=True,
        lr_at=now - 50,
        lr_r="hit",
    ).to_label()

    def _status(raw: str | None, *, archived: bool = False) -> dict[str, Any] | None:
        labels = {} if raw is None else {KEEP_WARM_LABEL: raw, KEEP_WARM_STATS_LABEL: stats}
        return keep_warm_status_from_labels(labels, archived=archived, now=now)

    on = _status(_label(s="w", y="claude", t=1, u=now - 100, w=now + 100))
    assert on is not None
    assert on["state"] == "on"
    assert on["stop_reason"] is None
    # Micro-USD converts to float USD; the last return passes through.
    assert on["episode"] == {
        "pings": 3,
        "cost_usd": pytest.approx(0.04),
        "estimated": True,
        "started_at": now - 3600,
    }
    assert on["total"] == {"pings": 9, "cost_usd": pytest.approx(0.12), "estimated": True}
    assert on["last_return"] == {"at": now - 50, "result": "hit"}
    assert on["last_reason"] is None

    paused = _status(_label(s="p", why="miss", y="claude", t=1))
    assert paused is not None
    assert paused["state"] == "paused"
    assert paused["stop_reason"] == "misses"

    stopped = _status(_label(s="c", why="cap", y="claude", t=1))
    assert stopped is not None
    assert stopped["state"] == "stopped"
    assert stopped["stop_reason"] == "cap"

    off = _status(_label(s="c", y="claude", t=1))
    assert off is not None
    assert off["state"] == "off"
    assert off["stop_reason"] is None

    # Expiry is a recorded close reason, even if no ping was sent.
    unknown = _status(_label(s="c", why="exp", y="claude", t=1))
    assert unknown is not None
    assert unknown["state"] == "stopped"
    assert unknown["stop_reason"] == "expired"

    assert _status(None) is None
    assert _status(_label(s="w", y="claude", t=1), archived=True) is None


@pytest.mark.parametrize(
    ("why", "reason"),
    [
        ("cap", "cap"),
        ("exp", "expired"),
        ("rev", "archive_revision"),
        ("miss", "misses"),
        ("fail", "failures"),
        ("pol", "policy"),
        ("mom", "parent_inactive"),
    ],
)
async def test_every_recorded_close_reason_has_status(why: str, reason: str) -> None:
    from omnigent.server.schemas import KeepWarmStatus

    result = keep_warm_status_from_labels(
        {KEEP_WARM_LABEL: _label(s="c", why=why)}, archived=False, now=1_000_000
    )
    assert result is not None and result["stop_reason"] == reason
    assert KeepWarmStatus.model_validate(result).stop_reason == reason


@pytest.mark.parametrize(
    "blocker",
    [
        "not_inspectable",
        "switch_off",
        "missing_running_since",
        "session_closed",
        "ancestor_archived",
        "runner_offline",
        "host_unavailable",
        "status_not_idle",
        "running",
        "pending_card",
    ],
)
async def test_first_window_blocker_survives_expiry(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    u = harness.now - _CLAUDE_INTERVAL_S
    parent = _parent(harness)
    child = _child(harness, parent.id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    harness.sweeper._tracked[child.id] = harness.now + _SLACK_S
    if blocker == "not_inspectable":
        harness.store.set_labels(child.id, {_WRAPPER_LABEL_KEY: _MIRRORED_CLAUDE_WRAPPER})
    elif blocker == "switch_off":
        harness.prefs.keep_warm = {"agents": {_CLAUDE_AGENT: {"child": False}}}
    elif blocker == "missing_running_since":
        monkeypatch.setattr(child_keep_warm, "_running_since", lambda _conv: None)
    elif blocker == "session_closed":
        harness.store.set_labels(child.id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    elif blocker == "ancestor_archived":
        monkeypatch.setattr(harness.sweeper, "_ancestor_archived", lambda _conv: True)
    elif blocker == "runner_offline":
        harness.liveness.runner_online = False
    elif blocker == "host_unavailable":
        harness.host_ok.ok = False
    elif blocker in ("status_not_idle", "running"):
        harness.store.set_session_live_status(
            child.id, "running" if blocker == "running" else "failed"
        )
    else:
        pending_elicitations.record_publish(
            child.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "sync",
                "params": {"message": "Allow build?"},
            },
        )
    await _tick(harness)
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.now)
    expected = "status_not_idle" if blocker == "running" else blocker
    assert result is not None and result["blocked_by"] == expected
    first_label = conv.labels[KEEP_WARM_LABEL]
    await _tick(harness)
    assert harness.store.get_conversation(child.id).labels[KEEP_WARM_LABEL] == first_label
    # A later blocker must not replace the first observation.
    harness.host_ok.ok = False
    if blocker == "running":
        harness.store.set_session_live_status(child.id, "failed")
    harness.clock.now += _SLACK_S + 1
    await _tick(harness)
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert result is not None and result["state"] == "stopped"
    assert result["stop_reason"] == "expired"
    assert result["blocked_by"] == expected
    assert harness.forward.pings() == []


@pytest.mark.parametrize(
    "blocker", ["missing_running_since", "ancestor_archived", "status_not_idle"]
)
async def test_historical_blocker_preserves_current_gate(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    u = harness.now - _CLAUDE_INTERVAL_S
    child = _child(
        harness, _parent(harness).id, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u
    )
    if blocker == "missing_running_since":
        monkeypatch.setattr(child_keep_warm, "_running_since", lambda _conv: None)
    elif blocker == "ancestor_archived":
        monkeypatch.setattr(harness.sweeper, "_ancestor_archived", lambda _conv: True)
    else:
        harness.store.set_session_live_status(child.id, "failed")
        pending_elicitations.record_publish(
            child.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "sync",
                "params": {"message": "Allow build?"},
            },
        )
    harness.liveness.runner_online = blocker == "status_not_idle"
    await _tick(harness)
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.now)
    assert result is not None and result["state"] == "paused"
    assert result["last_reason"] == ("card" if blocker == "status_not_idle" else "runner")
    assert result["blocked_by"] == blocker


async def test_blocker_only_records_in_ping_window_and_resets_on_real_turn(
    harness: _Harness,
) -> None:
    u = harness.now - _CLAUDE_INTERVAL_S + 60
    main = _main(harness, labels={KEEP_WARM_LABEL: _warm_label(t=u)}, running_since=u)
    harness.host_ok.ok = False
    await _tick(harness)
    conv = harness.store.get_conversation(main.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.now)
    assert result is not None and result["blocked_by"] is None
    harness.clock.now += 60
    await _tick(harness)
    # Recovering eligibility clears k but preserves the historical blocker.
    harness.host_ok.ok = True
    await _tick(harness)
    await _settle(harness, main.id)
    conv = harness.store.get_conversation(main.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert result is not None and result["blocked_by"] == "host_unavailable"
    _set_running_since(harness, main.id, harness.clock.now)
    await _tick(harness)
    conv = harness.store.get_conversation(main.id)
    assert conv is not None
    result = keep_warm_status_from_labels(conv.labels, archived=False, now=harness.clock.now)
    assert result is not None and result["blocked_by"] is None


async def test_keep_warm_status_reports_a_blocking_gate() -> None:
    """A warm label blocked by a gate reads off / paused with its gate reason."""
    now = 1_000_000

    def _gate(k: str) -> dict[str, Any] | None:
        return keep_warm_status_from_labels(
            {KEEP_WARM_LABEL: _label(s="w", k=k, y="claude", t=1, u=now - 100)},
            archived=False,
            now=now,
        )

    switch = _gate("switch")
    assert switch is not None
    assert switch["state"] == "off"
    assert switch["stop_reason"] == "switch_off"
    assert switch["last_reason"] == "switch"

    runner = _gate("runner")
    assert runner is not None
    assert runner["state"] == "paused"
    assert runner["stop_reason"] == "host"
    assert runner["last_reason"] == "runner"

    host = _gate("host")
    assert host is not None
    assert host["state"] == "paused"
    assert host["stop_reason"] == "host"
    assert host["last_reason"] == "host"

    card = _gate("card")
    assert card is not None
    assert card["state"] == "paused"
    assert card["stop_reason"] == "card"
    assert card["last_reason"] == "card"


async def test_keep_warm_status_keeps_a_receipt_code_on() -> None:
    """A non-gate receipt code leaves a warm episode on with no stop reason."""
    now = 1_000_000
    status = keep_warm_status_from_labels(
        {KEEP_WARM_LABEL: _label(s="w", k="btw_unavailable", y="claude", t=1, u=now - 100)},
        archived=False,
        now=now,
    )
    assert status is not None
    assert status["state"] == "on"
    assert status["stop_reason"] is None
    assert status["last_reason"] == "btw_unavailable"


async def test_keep_warm_status_names_the_failure_cause() -> None:
    """A failures pause carries the last ping's raw skip / fail code."""
    status = keep_warm_status_from_labels(
        {KEEP_WARM_LABEL: _label(s="p", why="fail", k="btw_unavailable", y="claude", t=1, f=3)},
        archived=False,
        now=1_000_000,
    )
    assert status is not None
    assert status["state"] == "paused"
    assert status["stop_reason"] == "failures"
    assert status["last_reason"] == "btw_unavailable"


# ── Label mechanics ──────────────────────────────────────


async def test_start_seeds_tracked_warm_labels_and_shutdown_stops(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``start`` seeds the tracked map from stored warm labels, both kinds."""
    parent = _parent(harness)
    u = harness.now - 55 * 60
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=u)},
        running_since=u,
    )
    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=u)},
        running_since=u,
        title="seeded main",
    )
    monkeypatch.setattr(harness.sweeper, "_list_ping_candidates", lambda _now: set())

    await harness.sweeper.start(harness.sweeper._app)
    try:
        assert child.id in harness.sweeper._tracked
        assert main.id in harness.sweeper._tracked
    finally:
        await harness.sweeper.shutdown()
    assert harness.sweeper._task is None


async def test_label_round_trips_through_the_store_at_its_largest(
    harness: _Harness,
) -> None:
    """The largest state stays under 256 chars and survives."""
    main = _main(harness)
    state = child_keep_warm._WarmState(
        s="p",
        why="miss",
        t=2**31 - 1,
        c=2**31 - 1,
        u=2**31 - 1,
        p=2**31 - 1,
        a="deadbeef",
        f=99,
        m=2,
        b=[2**31 - 1, 2**31 - 1],
        v=99,
        w=2**31 - 1,
        o=[2**31 - 1, 1],
        r=True,
        e=True,
        k="x" * 24,
        y="claude",
        g="t",
    )
    value = state.to_label()
    assert len(value) <= 256

    harness.store.set_labels(main.id, {KEEP_WARM_LABEL: value})

    stored = harness.store.get_conversation(main.id)
    assert stored is not None
    assert stored.labels[KEEP_WARM_LABEL] == value
    assert child_keep_warm._WarmState.parse(stored.labels[KEEP_WARM_LABEL]) == state


async def test_stats_label_round_trips(harness: _Harness) -> None:
    """The stats label round-trips and tolerates garbage."""
    stats = child_keep_warm._WarmStats(
        ep_p=3,
        ep_c=45000,
        ep_e=True,
        ep_s=100,
        tot_p=9,
        tot_c=80000,
        tot_e=True,
        lr_at=200,
        lr_r="miss",
    )
    assert child_keep_warm._WarmStats.parse(stats.to_label()) == stats
    assert child_keep_warm._WarmStats.parse(None) == child_keep_warm._WarmStats()
    assert child_keep_warm._WarmStats.parse("garbage") == child_keep_warm._WarmStats()
    assert child_keep_warm._WarmStats.parse(json.dumps({"lr": [100, "bogus"]})) == (
        child_keep_warm._WarmStats(lr_at=100)
    )


async def test_parse_rejects_malformed_labels() -> None:
    """Garbage or partial labels parse to ``None`` instead of raising."""
    assert child_keep_warm._WarmState.parse(None) is None
    assert child_keep_warm._WarmState.parse("") is None
    assert child_keep_warm._WarmState.parse("not json") is None
    assert child_keep_warm._WarmState.parse("[1,2]") is None
    assert child_keep_warm._WarmState.parse(json.dumps({"s": "x"})) is None
    state = child_keep_warm._WarmState.parse(json.dumps({"s": "w", "t": "nope", "b": "x"}))
    assert state is not None and state.t is None and state.b is None
    odd = child_keep_warm._WarmState.parse(json.dumps({"s": "c", "why": "zzz"}))
    assert odd is not None and odd.why is None
    # A pending attempt from the old quiet-turn format has no id: inert.
    legacy = child_keep_warm._WarmState.parse(json.dumps({"s": "w", "p": 100, "q": 1}))
    assert legacy is not None and legacy.a is None


async def test_legacy_why_codes_round_trip() -> None:
    """The legacy ``mom`` / ``pol`` codes are never written but still parse."""
    for why in ("mom", "pol"):
        state = child_keep_warm._WarmState(s="c", why=why, t=1, c=1, u=1, w=1)
        assert child_keep_warm._WarmState.parse(state.to_label()) == state


# ── Host-offline archive pass ────────────────────────────


class _HostStore:
    """Host store fake with scripted rows."""

    def __init__(self, hosts: dict[str, Host]) -> None:
        self._hosts = hosts

    def get_host(self, host_id: str) -> Host | None:
        return self._hosts.get(host_id)


def _wire_host(harness: _Harness, host_id: str, *, status: str, updated_at: int) -> Host:
    """Attach a scripted host row to the sweeper's app state."""
    host = Host(
        host_id=host_id,
        name="keep-warm-test-host",
        user_id=RESERVED_USER_LOCAL,
        status=status,
        created_at=updated_at,
        updated_at=updated_at,
    )
    harness.sweeper._app.state.host_store = _HostStore({host_id: host})
    return host


async def _tick_archive_pass(harness: _Harness) -> None:
    """Drive enough ticks to run the host-offline archive pass exactly once."""
    for _ in range(child_keep_warm._ARCHIVE_PASS_TICK_INTERVAL):
        await _tick(harness)


def _archived(harness: _Harness, session_id: str) -> bool:
    conv = harness.store.get_conversation(session_id)
    assert conv is not None
    return bool(conv.archived)


async def test_host_offline_past_threshold_archives_the_child(harness: _Harness) -> None:
    """A child whose host is offline past the configured 4 h delay is archived, stamped."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is True
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    assert conv.labels[ARCHIVE_REASON_LABEL] == "host_offline"
    assert conv.labels[ARCHIVED_BY_LABEL] == "keep_warm"
    assert conv.archive_close_requested_revision is None
    assert (child.id, None) in harness.published
    # The mother is a top-level row: never touched by the pass.
    assert _archived(harness, parent.id) is False


async def test_host_offline_archive_requests_cleanup_only_under_delete_safe(
    harness: _Harness,
) -> None:
    parent = _parent(
        harness, host_id=_HOST_ID, workspace="/opt/work/sample-app", live_status="idle"
    )
    child = _child(harness, parent.id, live_status="idle")
    harness.store.set_host_id(
        child.id, _HOST_ID, workspace="/opt/work/sample-app/child", git_branch="feature/child"
    )
    coordinator = SimpleNamespace(trigger=lambda session_id: triggered.append(session_id))
    triggered: list[str] = []
    harness.sweeper._app.state.archive_close_coordinator = coordinator
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    harness.prefs.archive = {"mode": "delete_safe"}
    await _tick_archive_pass(harness)
    row = harness.store.get_conversation(child.id)
    assert row is not None
    assert row.archive_close_requested_revision == row.archive_revision
    assert triggered == [child.id]


async def test_host_offline_archive_stamps_provenance_before_the_archive_flag(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The labels are already stored when the archive flag is committed."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))
    original = harness.store.update_conversation
    observed: list[dict[str, str]] = []

    def _spy(session_id: str, **kwargs: Any) -> Conversation | None:
        if kwargs.get("archived") is True:
            conv = harness.store.get_conversation(session_id)
            assert conv is not None
            observed.append(dict(conv.labels))
        return original(session_id, **kwargs)

    monkeypatch.setattr(harness.store, "update_conversation", _spy)

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is True
    assert len(observed) == 1
    assert observed[0][ARCHIVE_REASON_LABEL] == "host_offline"
    assert observed[0][ARCHIVED_BY_LABEL] == "keep_warm"


async def test_host_offline_archive_clears_provenance_when_the_update_returns_none(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused archive update leaves the live row with neither label."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))
    original = harness.store.update_conversation

    def _refuse(session_id: str, **kwargs: Any) -> Conversation | None:
        if kwargs.get("archived") is True:
            return None
        return original(session_id, **kwargs)

    monkeypatch.setattr(harness.store, "update_conversation", _refuse)

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is False
    conv = harness.store.get_conversation(child.id)
    assert conv is not None
    assert ARCHIVE_REASON_LABEL not in conv.labels
    assert ARCHIVED_BY_LABEL not in conv.labels


async def test_host_offline_under_threshold_leaves_the_child(harness: _Harness) -> None:
    """One minute short of the 4 h default, nothing is archived."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 - 60))

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is False


async def test_host_offline_archive_never_touches_top_level_sessions(
    harness: _Harness,
) -> None:
    """The pass scans ``kind="sub_agent"`` only, even for a host-bound main."""
    main = harness.store.create_conversation(
        agent_id=_CLAUDE_AGENT,
        host_id=_HOST_ID,
        workspace="/tmp/kw-main",
    )
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    await _tick_archive_pass(harness)

    assert _archived(harness, main.id) is False


@pytest.mark.parametrize("threshold", [None, 0, 7200, 14400])
async def test_host_offline_archive_setting(harness: _Harness, threshold: int | None) -> None:
    """An absent preference is off and explicit thresholds still take effect."""
    harness.prefs.keep_warm = {
        "agents": {_CLAUDE_AGENT: {"main": True, "child": True}},
    }
    if threshold is not None:
        harness.prefs.keep_warm["hostOfflineArchiveSeconds"] = threshold
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is bool(threshold)


async def test_host_offline_archive_has_no_recency_window(harness: _Harness) -> None:
    """A child untouched for days is still archived — the pass has no updated_after."""
    from sqlalchemy import update as sql_update
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlConversation

    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))
    # Backdate the row three days, well outside the ping candidate window.
    with Session(harness.store._engine) as session:
        session.execute(
            sql_update(SqlConversation)
            .where(SqlConversation.id == child.id)
            .values(updated_at=harness.now - 3 * 86400)
        )
        session.commit()

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is True


async def test_unarchive_exemption_skips_the_same_offline_spell(harness: _Harness) -> None:
    """A row pinned to the host's current last-seen stamp is not re-archived."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    host = _wire_host(
        harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60)
    )
    harness.store.set_labels(child.id, {ARCHIVE_EXEMPT_SINCE_LABEL: str(host.updated_at)})

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is False


async def test_unarchive_exemption_expires_when_the_host_last_seen_moves(
    harness: _Harness,
) -> None:
    """A stamp from a PREVIOUS offline spell no longer exempts the row."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    host = _wire_host(
        harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60)
    )
    # The exemption names an older last-seen stamp: the host reconnected (and
    # died again) since the user unarchived, so the pass applies once more.
    harness.store.set_labels(child.id, {ARCHIVE_EXEMPT_SINCE_LABEL: str(host.updated_at - 7200)})

    await _tick_archive_pass(harness)

    assert _archived(harness, child.id) is True


async def test_host_offline_archive_caps_a_pass_at_fifty(harness: _Harness) -> None:
    """A dead host's fleet archives in bounded batches, not one burst."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    children = [
        _child(harness, parent.id, live_status=None, title=f"researcher:task{i}")
        for i in range(55)
    ]
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    await _tick_archive_pass(harness)

    archived = [child.id for child in children if _archived(harness, child.id)]
    assert len(archived) == child_keep_warm._ARCHIVE_PASS_MAX_ARCHIVES


async def test_host_offline_archive_runs_only_every_tenth_tick(harness: _Harness) -> None:
    """The pass cadence: ticks before the interval boundary archive nothing."""
    parent = _parent(harness, host_id=_HOST_ID, workspace="/tmp/kw-archive", live_status="idle")
    child = _child(harness, parent.id, live_status="idle")
    _wire_host(harness, _HOST_ID, status="offline", updated_at=harness.now - (4 * 3600 + 60))

    for _ in range(child_keep_warm._ARCHIVE_PASS_TICK_INTERVAL - 1):
        await _tick(harness)
    assert _archived(harness, child.id) is False

    await _tick(harness)
    assert _archived(harness, child.id) is True


@pytest.mark.parametrize("release_mode", ["floor", "external-router"])
async def test_quota_stop_skips_ping_then_release_allows_it(harness, db_uri, release_mode):
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import FloorOff
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from tests.server.test_agent_quota import service_with_store, usage_report
    from tests.server.test_session_choice import document

    main = _main(
        harness,
        labels={KEEP_WARM_LABEL: _warm_label(t=harness.now - 3300)},
        running_since=harness.now - 3300,
    )
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.patch_namespace(RESERVED_USER_LOCAL, "keep_warm", harness.prefs.keep_warm)
    value = document()
    value["limits"] = {"a": {"reserve": {"mode": "total", "window": "weekly", "stopPct": 5}}}
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL, value, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    )
    quota = service_with_store(db_uri)
    quota.report_account(
        RESERVED_USER_LOCAL,
        "a",
        usage_report(
            account_product="claude",
            observed_at=harness.now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 96,
                    "window_minutes": 10080,
                    "resets_at": harness.now + 86400,
                }
            ],
        ),
        now=harness.now,
    )
    harness.sweeper._app = SimpleNamespace(
        state=SimpleNamespace(
            user_preferences_store=prefs,
            agent_quota_service=quota,
            conversation_store=harness.store,
            permission_store=None,
            agent_store=None,
            agent_cache=None,
        )
    )
    await _tick(harness)
    assert harness.forward.pings() == []
    if release_mode == "floor":
        prefs.set_choice_floor_off(RESERVED_USER_LOCAL, "a", FloorOff(until="manual"))
    else:
        harness.store.set_host_id(main.id, _HOST_ID, workspace="/opt/work/project")
        value["externalAdmission"] = [
            {"host": _HOST_ID, "agent": main.agent_id, "admittedByRouter": True}
        ]
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL, value, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        )
    await _tick(harness)
    assert [ping["session_id"] for ping in harness.forward.pings()] == [main.id]


async def test_ag_acp_capability_and_child_keep_warm_ping_and_settle(harness: _Harness) -> None:
    """ag-acp advertises the antigravity keep-warm family and sweeps idle children."""
    from omnigent.harness_plugins import capabilities_by_harness
    from omnigent.server.child_keep_warm import (
        keep_warm_family_for_harness,
        keep_warm_status_from_labels,
    )

    caps = capabilities_by_harness()
    assert caps["ag-acp"]["keep_warm_family"] == "antigravity"
    assert caps["acp"]["keep_warm_family"] is None
    assert keep_warm_family_for_harness("ag-acp") == "antigravity"
    assert keep_warm_family_for_harness("acp") is None

    ag_acp_agent = "a9ac9a" * 5 + "a9"
    harness.prefs.keep_warm["agents"][ag_acp_agent] = {"main": True, "child": True}
    parent = _parent(harness, live_status="running")
    u = harness.now - 1500
    child = _child(
        harness,
        parent.id,
        harness_override="ag-acp",
        agent_id=ag_acp_agent,
        labels={KEEP_WARM_LABEL: _warm_label(t=u, interval=1500)},
        running_since=u,
    )

    await _tick(harness)

    pings = harness.forward.pings()
    assert len(pings) == 1
    assert pings[0]["session_id"] == child.id
    assert pings[0]["body"]["family"] == "antigravity"
    assert pings[0]["body"]["harness"] == "ag-acp"

    await _settle(harness, child.id, input_total=20000, cache_read=15000, cache_write=0)
    updated = harness.store.get_conversation(child.id)
    assert updated is not None
    assert (
        warm_state_for_labels(
            updated.labels,
            archived=False,
            busy=False,
            now=harness.now,
            family="antigravity",
        )
        == "warm"
    )
    status = keep_warm_status_from_labels(updated.labels, archived=False, now=harness.now)
    assert status is not None
    assert status["state"] == "on"
    assert status["episode"]["pings"] == 1


async def test_child_keep_warm_emits_liveness_edge_on_state_transitions(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep-warm startup seed drift and tick transitions propagate liveness edges cleanly."""
    from omnigent.stores.session_liveness_store import SessionLivenessStore

    edges: list[tuple[str, bool]] = []

    def record_edge(session_id: str, *, propagate: bool = True) -> None:
        edges.append((session_id, propagate))

    monkeypatch.setattr(child_keep_warm, "note_liveness_edge", record_edge)
    parent = _parent(harness, live_status="running")
    child = _child(
        harness,
        parent.id,
        labels={KEEP_WARM_LABEL: _warm_label(t=harness.now - 100, interval=1500)},
        running_since=harness.now - 100,
    )

    # Startup seed sees s=="w" without liveness_state=="keep_warm" -> emits edge.
    await harness.sweeper._seed_tracked()
    assert (child.id, True) in edges

    # Advancing clock past max_s expires s=="w" -> emits edge during _tick.
    edges.clear()
    harness.clock.now += _MAX_S + 10
    await _tick(harness)
    assert edges == [(child.id, True)]

    # Settling dismiss_failed transitions s=="w" -> "p" inside settle_receipt -> emits edge.
    edges.clear()
    failing_child = _child(
        harness,
        parent.id,
        title="failing:task",
        labels={KEEP_WARM_LABEL: _warm_label(t=harness.clock.now - 100, a="att-fail")},
        running_since=harness.clock.now - 100,
    )
    assert (
        await harness.sweeper.settle_receipt(
            failing_child.id,
            {"attempt_id": "att-fail", "outcome": "failed", "reason": "dismiss_failed"},
        )
        is True
    )
    assert (failing_child.id, True) in edges

    # End-to-end with SessionLivenessStore: idle child entering keep_warm clears parent rollup.
    monkeypatch.undo()
    harness.clock.now = harness.now
    liveness_store = SessionLivenessStore(harness.store)
    session_live_state.configure(harness.store, liveness_store=liveness_store)
    try:
        parent_live = _main(harness, live_status="idle")
        warm_child = _child(
            harness,
            parent_live.id,
            live_status="idle",
            running_since=harness.clock.now - 20,
        )
        liveness_store.refresh(warm_child.id, now=harness.clock.now - 20.0)
        liveness_store.refresh(parent_live.id, now=harness.clock.now - 20.0)
        assert liveness_store.get_many(
            RESERVED_USER_LOCAL, {parent_live.id}, (), now=harness.clock.now
        ) == {parent_live.id: "children"}

        await _tick(harness)
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
        assert liveness_store.get_many(
            RESERVED_USER_LOCAL, {parent_live.id, warm_child.id}, (), now=harness.clock.now
        ) == {parent_live.id: "settling", warm_child.id: "keep_warm"}
        assert liveness_store.get_many(
            RESERVED_USER_LOCAL, {parent_live.id, warm_child.id}, (), now=harness.clock.now + 200
        ) == {parent_live.id: "stopped", warm_child.id: "keep_warm"}
    finally:
        session_live_state.configure(None)
