"""Focused contract tests for failed-check handback session delivery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from omnigent.api.workspace.v1alpha1 import workspace_pb2
from omnigent.host.frames import (
    CAP_WORKSPACE_API,
    HostHelloFrame,
    HostWorkspaceCallFrame,
    HostWorkspaceReplyFrame,
    decode_host_frame,
)
from omnigent.runner.session_runtime_lifecycle import (
    SessionRuntimeLifecycle,
    warm_runtime_state,
)
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.check_handback_delivery import (
    DeliveryOutcome,
    deliver_check_handback,
    recover_check_handback,
)
from omnigent.server.check_handback_models import stable_id
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PENDING_INPUT_RESPONSE_ID,
)

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.test"
PROJECT = "a" * 32
ORIGINAL = "1" * 32
PARENT = "2" * 32
DELIVERY = "d" * 32
HEAD = "e" * 40
HOST = "host_test"
AGENT = "agent_test"
RUNNER = "runner_test"
WORKSPACE = "/repo/checkout"


def _conv(
    session_id: str,
    *,
    parent: str | None = None,
    root: str | None = None,
    kind: str = "default",
    host_id: str | None = HOST,
    workspace: str | None = WORKSPACE,
    agent_id: str | None = AGENT,
    project_id: str = PROJECT,
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=session_id,
        project_id=project_id,
        agent_id=agent_id,
        host_id=host_id,
        workspace=workspace,
        worktree=None,
        parent_conversation_id=parent,
        root_conversation_id=root or session_id,
        kind=kind,
        archived=False,
        labels=dict(labels or {}),
        title="",
        runner_id=RUNNER if host_id else None,
    )


class FakePermissionStore:
    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.grants: dict[str, dict[str, int]] = {}
        self.users: set[str] = set()

    def set_grant(self, session_id: str, user_id: str, level: int) -> None:
        self.grants.setdefault(session_id, {})[user_id] = level

    def ensure_user(self, user_id: str) -> None:
        self.users.add(user_id)

    def grant(self, user_id: str, conversation_id: str, level: int, **_kwargs: Any) -> Any:
        self.set_grant(conversation_id, user_id, level)
        return SimpleNamespace(user_id=user_id, conversation_id=conversation_id, level=level)

    def revoke(self, user_id: str, conversation_id: str) -> bool:
        return self.grants.get(conversation_id, {}).pop(user_id, None) is not None

    def get(self, user_id: str, conversation_id: str) -> Any | None:
        level = self.grants.get(conversation_id, {}).get(user_id)
        if level is None:
            return None
        return SimpleNamespace(user_id=user_id, conversation_id=conversation_id, level=level)

    def list_direct_for_session(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[Any], str | None]:
        items = sorted(self.grants.get(conversation_id, {}).items())
        if after_user_id is not None:
            items = [item for item in items if item[0] > after_user_id]
        page = items[:limit]
        more = page[-1][0] if len(items) > limit else None
        return (
            [
                SimpleNamespace(user_id=user_id, conversation_id=conversation_id, level=level)
                for user_id, level in page
            ],
            more,
        )

    def list_for_session(
        self, conversation_id: str, *, limit: int = 100, after_user_id: str | None = None
    ) -> tuple[list[Any], str | None]:
        return self.list_direct_for_session(
            conversation_id, limit=limit, after_user_id=after_user_id
        )


class FakeConversationStore:
    def __init__(self, owner: str) -> None:
        self.conversations: dict[str, SimpleNamespace] = {}
        self.items: dict[tuple[str, str], SimpleNamespace] = {}
        self.owner = owner
        self.get_calls: list[str] = []

    def add(self, conv: SimpleNamespace) -> None:
        self.conversations[conv.id] = conv

    def get_conversation(self, session_id: str) -> Any | None:
        self.get_calls.append(session_id)
        return self.conversations.get(session_id)

    def get_item(self, session_id: str, item_id: str) -> Any | None:
        return self.items.get((session_id, item_id))

    def transition_pending_input(
        self,
        session_id: str,
        item_id: str,
        *,
        expected: str,
        status: str | None,
        **_kwargs: Any,
    ) -> bool:
        item = self.items.get((session_id, item_id))
        if item is None or item.status != expected:
            return False
        item.status = status
        return True

    def count_counted_children(self, parent_id: str) -> int:
        return sum(
            1
            for conv in self.conversations.values()
            if conv.parent_conversation_id == parent_id and not conv.archived
        )


class FakeProjectStore:
    def __init__(self, owner: str, project_id: str = PROJECT) -> None:
        self.owner = owner
        self.project = SimpleNamespace(id=project_id, archived_at=None, config={})

    def get(self, project_id: str, *, user_id: str | None = None) -> Any | None:
        if project_id != self.project.id or (user_id is not None and user_id != self.owner):
            return None
        return self.project


class FakeAccessProvider:
    def __init__(self) -> None:
        self.shared = False

    def grants(self, project: Any, *, after: str | None, limit: int) -> Any:
        del project, after, limit
        return SimpleNamespace(items=[object()] if self.shared else [])


class FakeStartupInputs:
    def __init__(self, store: FakeConversationStore) -> None:
        self.store = store
        self.enqueued: list[dict[str, Any]] = []
        self.deliver_saved_calls: list[tuple[str, str]] = []
        self.deliver_pending_calls: list[str] = []
        self.deliver_saved_result = "submitted"
        self.deliver_pending_result = True
        self.delivery_error: Exception | None = None

    async def enqueue(
        self,
        session_id: str,
        event: Any,
        *,
        user_id: str | None,
        headers: Any,
        first: bool = True,
        stable_id: str | None = None,
        **_kwargs: Any,
    ) -> Any:
        del headers
        assert stable_id is not None
        existing = self.store.items.get((session_id, stable_id))
        if existing is not None:
            existing.deduplicated = True
            return existing
        saved = SimpleNamespace(
            id=stable_id,
            stable_id=stable_id,
            response_id=PENDING_INPUT_RESPONSE_ID,
            status="in_progress",
            created_by=user_id,
            data=event.data,
            deduplicated=False,
        )
        self.store.items[(session_id, stable_id)] = saved
        self.enqueued.append(
            {
                "session_id": session_id,
                "stable_id": stable_id,
                "first": first,
                "event": event,
            }
        )
        return saved

    async def deliver_saved(self, app: Any, session_id: str, item: Any) -> str:
        del app
        self.deliver_saved_calls.append((session_id, item.id))
        if self.delivery_error is not None:
            raise self.delivery_error
        if self.deliver_saved_result == "not_dispatched":
            item.status = "failed"
        elif self.deliver_saved_result == "unconfirmed":
            item.status = "incomplete"
        return self.deliver_saved_result

    async def deliver_pending(self, app: Any, session_id: str) -> bool:
        del app
        self.deliver_pending_calls.append(session_id)
        return self.deliver_pending_result


class FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeRunnerClient:
    def __init__(
        self,
        *,
        probe_status: int = 200,
        probe_payload: dict[str, Any] | None = None,
        post_status: int = 202,
        post_payload: dict[str, Any] | None = None,
        probe_exc: Exception | None = None,
        post_exc: Exception | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.probe_status = probe_status
        self.probe_payload = probe_payload or {"status": "ready"}
        self.post_status = post_status
        self.post_payload = post_payload or {"status": "accepted", "delivery_outcome": "started"}
        self.probe_exc = probe_exc
        self.post_exc = post_exc
        self.events = events if events is not None else []
        self.get_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.events.append("probe")
        self.get_calls.append({"url": url, **kwargs})
        if self.probe_exc is not None:
            raise self.probe_exc
        return FakeResponse(self.probe_status, self.probe_payload)

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.events.append("post")
        self.post_calls.append({"url": url, **kwargs})
        if self.post_exc is not None:
            raise self.post_exc
        return FakeResponse(self.post_status, self.post_payload)


class FakeHostConnection:
    def __init__(self) -> None:
        self.hello = HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="host",
            capabilities=[CAP_WORKSPACE_API],
        )
        self.pending_workspace_calls: dict[str, asyncio.Queue[HostWorkspaceReplyFrame]] = {}


class FakeHostRegistry:
    def __init__(
        self,
        *,
        head: str | None = HEAD,
        problem: int = 0,
        host_id: str = HOST,
        events: list[str] | None = None,
    ) -> None:
        self.host_id = host_id
        self.conn = FakeHostConnection()
        self.head = head
        self.problem = problem
        self.events = events if events is not None else []
        self.calls: list[HostWorkspaceCallFrame] = []

    def get(self, host_id: str) -> Any | None:
        return self.conn if host_id == self.host_id else None

    def send_text(self, conn: FakeHostConnection, text: str) -> None:
        self.events.append("head_rpc")
        frame = decode_host_frame(text)
        assert isinstance(frame, HostWorkspaceCallFrame)
        self.calls.append(frame)
        queue = conn.pending_workspace_calls.get(frame.request_id)
        if queue is None:
            raise ConnectionError("closed")
        response = workspace_pb2.ResolveRepositoryContextResponse(
            problem=self.problem,
            head_sha=self.head or "",
        )
        queue.put_nowait(
            HostWorkspaceReplyFrame(
                request_id=frame.request_id,
                message=response.SerializeToString(),
                done=True,
            )
        )


class FakeHostStore:
    def __init__(self, owner: str | None = OWNER) -> None:
        self.owner = owner

    def get_host(self, host_id: str) -> Any | None:
        if host_id != HOST:
            return None
        return SimpleNamespace(host_id=host_id, user_id=self.owner)


class AppFixture:
    def __init__(
        self,
        *,
        head: str | None = HEAD,
        problem: int = 0,
        grant: bool = True,
    ) -> None:
        self.events: list[str] = []
        self.permissions = FakePermissionStore(OWNER)
        self.store = FakeConversationStore(OWNER)
        original = _conv(ORIGINAL)
        parent = _conv(PARENT)
        self.original = original
        self.parent = parent
        self.store.add(original)
        self.store.add(parent)
        if grant:
            self.permissions.set_grant(ORIGINAL, OWNER, LEVEL_OWNER)
            self.permissions.set_grant(PARENT, OWNER, LEVEL_OWNER)
        self.projects = FakeProjectStore(OWNER)
        self.access = FakeAccessProvider()
        self.startup = FakeStartupInputs(self.store)
        self.host_registry = FakeHostRegistry(head=head, problem=problem, events=self.events)
        self.host_store = FakeHostStore(OWNER)
        self.runner: FakeRunnerClient | None = None
        self.create_calls: list[dict[str, Any]] = []
        self.create_exc: Exception | None = None
        self.created_conversation: SimpleNamespace | None = None
        self.state = SimpleNamespace(
            conversation_store=self.store,
            permission_store=self.permissions,
            project_store=self.projects,
            project_access_provider=self.access,
            host_registry=self.host_registry,
            host_store=self.host_store,
            startup_inputs=self.startup,
            session_create=self._create_session,
            child_cap_locks=self._locks(),
            user_preferences_store=None,
        )
        self.app = SimpleNamespace(state=self.state)

    def _locks(self) -> Any:
        from omnigent.server.child_cap import ChildCapLocks

        return ChildCapLocks()

    async def _create_session(
        self,
        request: Any,
        user_id: str | None,
        body: Any,
        *,
        conversation_id: str | None = None,
        created_by_session_id: str | None = None,
        created_by_project_id: str | None = None,
        suppress_default_public: bool = False,
    ) -> Any:
        self.events.append("create")
        self.create_calls.append(
            {
                "request": request,
                "user_id": user_id,
                "body": body,
                "conversation_id": conversation_id,
                "created_by_session_id": created_by_session_id,
                "created_by_project_id": created_by_project_id,
                "suppress_default_public": suppress_default_public,
            }
        )
        if self.create_exc is not None:
            raise self.create_exc
        new_id = conversation_id or stable_id("created")
        labels = {}
        if created_by_session_id is not None:
            labels[CREATED_BY_SESSION_LABEL_KEY] = created_by_session_id
        parent_id = body.parent_session_id
        conv = _conv(
            new_id,
            parent=parent_id,
            root=parent_id or new_id,
            kind="sub_agent" if parent_id else "default",
            host_id=body.host_id,
            workspace=body.workspace,
            agent_id=body.agent_id,
            project_id=body.project_id or PROJECT,
            labels=labels,
        )
        self.store.add(conv)
        if parent_id is None:
            self.permissions.set_grant(new_id, self.permissions.owner, LEVEL_OWNER)
        self.created_conversation = conv
        return SimpleNamespace(id=new_id)

    def set_runner(self, client: FakeRunnerClient | None) -> None:
        self.runner = client
        self.state.check_handback_runner_client = (
            (lambda _session_id, _conv, c=client: c) if client is not None else None
        )

    async def deliver(
        self,
        *,
        target: str = "original",
        parent_session_id: str | None = None,
        expected_head: str = HEAD,
        allow_cold: bool = False,
        text: str = "Triage the failed checks.",
        delivery_id: str = DELIVERY,
        admit: Any | None = None,
    ) -> DeliveryOutcome:
        async def default_admit() -> bool:
            self.events.append("admit")
            return True

        callback = admit or default_admit
        return await deliver_check_handback(
            self.app,
            owner=OWNER,
            project_id=PROJECT,
            original_session_id=ORIGINAL,
            target=target,
            parent_session_id=parent_session_id,
            expected_head=expected_head,
            text=text,
            delivery_id=delivery_id,
            allow_cold=allow_cold,
            admit=callback,
        )


async def test_live_workspace_head_rpc_and_expected_head_are_required() -> None:
    fixture = AppFixture()
    outcome = await fixture.deliver()
    assert outcome == DeliveryOutcome("held", "cold_original", None)
    assert fixture.host_registry.calls
    assert fixture.host_registry.calls[0].method == "ResolveRepositoryContext"
    assert fixture.host_registry.calls[0].workspace == WORKSPACE
    received = workspace_pb2.ResolveRepositoryContextRequest.FromString(
        fixture.host_registry.calls[0].request
    )
    assert received == workspace_pb2.ResolveRepositoryContextRequest()

    mismatch = await fixture.deliver(expected_head="f" * 40)
    assert mismatch == DeliveryOutcome("held", "head_mismatch", None)
    assert not fixture.startup.enqueued


async def test_access_and_private_project_check_deny_before_delivery() -> None:
    shared_project = AppFixture()
    shared_project.access.shared = True
    assert await shared_project.deliver() == DeliveryOutcome("held", "project_shared", None)

    shared_session = AppFixture()
    shared_session.permissions.set_grant(ORIGINAL, "viewer@example.test", 1)
    assert await shared_session.deliver() == DeliveryOutcome("held", "original_shared", None)

    other_host_owner = AppFixture()
    other_host_owner.host_store = FakeHostStore("someoneelse@example.test")
    other_host_owner.state.host_store = other_host_owner.host_store
    assert await other_host_owner.deliver() == DeliveryOutcome("held", "host_forbidden", None)

    missing_grant = AppFixture(grant=False)
    assert await missing_grant.deliver() == DeliveryOutcome("held", "original_shared", None)


@pytest.mark.parametrize(
    ("probe_status", "probe_payload", "allow_cold", "expected"),
    [
        (200, {"status": "cold"}, False, DeliveryOutcome("held", "cold_original", None)),
        (
            404,
            {"error": "not_implemented"},
            False,
            DeliveryOutcome("held", "warm_only_unsupported", None),
        ),
        (409, {"error": "busy"}, False, DeliveryOutcome("retry", "busy", None)),
        (409, {"error": "cold"}, False, DeliveryOutcome("held", "cold_original", None)),
    ],
)
async def test_original_without_cold_consent_never_initializes_or_admits(
    probe_status: int,
    probe_payload: dict[str, Any],
    allow_cold: bool,
    expected: DeliveryOutcome,
) -> None:
    fixture = AppFixture()
    runner = FakeRunnerClient(probe_status=probe_status, probe_payload=probe_payload)
    fixture.set_runner(runner)
    admit_calls = 0

    async def admit() -> bool:
        nonlocal admit_calls
        admit_calls += 1
        return True

    outcome = await fixture.deliver(allow_cold=allow_cold, admit=admit)
    assert outcome == expected
    assert admit_calls == 0
    assert not runner.get_calls[0]["url"].startswith("POST")
    assert runner.get_calls[0]["url"] == f"/v1/sessions/{ORIGINAL}/check-handback"


async def test_original_warm_consent_admits_before_send_and_returns_delivered() -> None:
    fixture = AppFixture()
    runner = FakeRunnerClient(events=fixture.events)
    fixture.set_runner(runner)
    outcome = await fixture.deliver()
    assert outcome == DeliveryOutcome("delivered", None, ORIGINAL)
    assert [event for event in fixture.events if event in {"head_rpc", "admit", "post"}] == [
        "head_rpc",
        "head_rpc",
        "admit",
        "post",
    ]
    assert runner.post_calls[0]["url"] == f"/v1/sessions/{ORIGINAL}/check-handback"
    assert runner.post_calls[0]["json"]["stable_id"] == DELIVERY
    assert runner.post_calls[0]["json"]["content"][0]["text"] == "Triage the failed checks."


async def test_original_warm_send_uncertain_outcome_is_unconfirmed() -> None:
    import httpx

    fixture = AppFixture()
    runner = FakeRunnerClient(post_exc=httpx.ReadTimeout("timed out"))
    fixture.set_runner(runner)
    outcome = await fixture.deliver()
    assert outcome == DeliveryOutcome("unconfirmed", "delivery_unconfirmed", ORIGINAL)


async def test_runner_202_unconfirmed_is_not_a_delivery_receipt() -> None:
    fixture = AppFixture()
    fixture.set_runner(FakeRunnerClient(post_payload={"delivery_outcome": "unconfirmed"}))
    assert await fixture.deliver() == DeliveryOutcome(
        "unconfirmed", "delivery_unconfirmed", ORIGINAL
    )


async def test_original_cold_fallback_requires_consent_and_uses_stable_input() -> None:
    fixture = AppFixture()
    runner = FakeRunnerClient(probe_status=200, probe_payload={"status": "cold"})
    fixture.set_runner(runner)
    outcome = await fixture.deliver(allow_cold=True)
    assert outcome == DeliveryOutcome("delivered", None, ORIGINAL)
    assert fixture.startup.enqueued == [
        {
            "session_id": ORIGINAL,
            "stable_id": DELIVERY,
            "first": False,
            "event": fixture.startup.enqueued[0]["event"],
        }
    ]
    assert fixture.startup.enqueued[0]["event"].data["stable_id"] == DELIVERY
    assert fixture.startup.deliver_saved_calls == [(ORIGINAL, DELIVERY)]

    retry_fixture = AppFixture()
    retry_runner = FakeRunnerClient(probe_status=200, probe_payload={"status": "cold"})
    retry_fixture.set_runner(retry_runner)
    retry_fixture.startup.deliver_saved_result = "not_dispatched"
    outcome = await retry_fixture.deliver(allow_cold=True)
    assert outcome == DeliveryOutcome("retry", "not_dispatched", ORIGINAL)
    assert retry_fixture.store.items[(ORIGINAL, DELIVERY)].status == "in_progress"


async def test_receipt_preload_prevents_reforwarding_and_reports_outcome() -> None:
    fixture = AppFixture()
    runner = FakeRunnerClient()
    fixture.set_runner(runner)
    assert await recover_check_handback(fixture.app, DELIVERY, ORIGINAL, "original") == (
        DeliveryOutcome("unconfirmed", "delivery_unconfirmed")
    )
    assert not runner.get_calls and not runner.post_calls
    assert fixture.host_registry.calls == []
    item = SimpleNamespace(
        id=DELIVERY, status="in_progress", response_id=PENDING_INPUT_RESPONSE_ID
    )
    fixture.store.items[(ORIGINAL, DELIVERY)] = item
    assert await recover_check_handback(fixture.app, DELIVERY, ORIGINAL, "original") == (
        DeliveryOutcome("queued", None, ORIGINAL)
    )
    item.status, item.response_id = "completed", "runner-response"
    assert await recover_check_handback(fixture.app, DELIVERY, ORIGINAL, "original") == (
        DeliveryOutcome("delivered", None, ORIGINAL)
    )
    assert not runner.get_calls and not runner.post_calls


async def test_new_session_is_deterministic_and_reuses_persisted_input() -> None:
    fixture = AppFixture()
    outcome = await fixture.deliver(target="new_session")
    assert outcome == DeliveryOutcome("queued", None, DELIVERY)
    assert len(fixture.create_calls) == 1
    call = fixture.create_calls[0]
    assert call["request"].app is fixture.app
    assert call["user_id"] == OWNER
    assert call["conversation_id"] == DELIVERY
    assert call["created_by_session_id"] == ORIGINAL
    assert call["created_by_project_id"] == PROJECT
    assert call["suppress_default_public"] is True
    body = call["body"]
    assert body.agent_id == AGENT
    assert body.project_id == PROJECT
    assert body.host_id == HOST
    assert body.workspace == WORKSPACE
    assert body.parent_session_id is None
    assert body.host_type == "external"
    assert fixture.startup.enqueued[0]["session_id"] == DELIVERY
    assert fixture.startup.enqueued[0]["stable_id"] == DELIVERY
    assert fixture.startup.enqueued[0]["first"] is True
    assert fixture.permissions.grants[DELIVERY] == {OWNER: LEVEL_OWNER}
    assert fixture.startup.deliver_pending_calls == [DELIVERY]

    # A retry reuses the persisted session and its stable input without creating again.
    retry = await fixture.deliver(target="new_session")
    assert retry == DeliveryOutcome("queued", None, DELIVERY)
    assert len(fixture.create_calls) == 1
    assert len(fixture.startup.enqueued) == 1
    assert fixture.startup.enqueued[0]["stable_id"] == DELIVERY


async def test_reused_session_binding_mismatch_is_held_without_admission() -> None:
    fixture = AppFixture()
    fixture.store.add(
        _conv(
            DELIVERY,
            host_id="other_host",
            labels={CREATED_BY_SESSION_LABEL_KEY: ORIGINAL},
        )
    )
    admit_calls = 0

    async def admit() -> bool:
        nonlocal admit_calls
        admit_calls += 1
        return True

    outcome = await fixture.deliver(target="new_session", admit=admit)
    assert outcome == DeliveryOutcome("held", "session_binding_mismatch", None)
    assert admit_calls == 0
    assert not fixture.create_calls and not fixture.startup.enqueued


async def test_child_uses_eligible_private_parent_and_never_messages_parent() -> None:
    fixture = AppFixture()
    outcome = await fixture.deliver(target="child", parent_session_id=PARENT)
    assert outcome == DeliveryOutcome("queued", None, DELIVERY)
    assert len(fixture.create_calls) == 1
    call = fixture.create_calls[0]
    assert call["body"].parent_session_id == PARENT
    assert call["body"].workspace == WORKSPACE
    assert call["body"].host_id == HOST
    assert fixture.startup.enqueued[0]["session_id"] == DELIVERY
    assert fixture.startup.enqueued[0]["stable_id"] == DELIVERY
    # No startup input or runner route is aimed at the parent.
    assert all(
        session_id != PARENT for session_id, _item_id in fixture.startup.deliver_saved_calls
    )
    assert fixture.startup.deliver_pending_calls == [DELIVERY]

    # A reused child must still bind to the same parent and workspace.
    fixture.created_conversation.parent_conversation_id = ORIGINAL
    second = await fixture.deliver(target="child", parent_session_id=PARENT)
    assert second == DeliveryOutcome("held", "session_binding_mismatch", None)
    assert len(fixture.create_calls) == 1


async def test_child_admission_rejects_ineligible_or_shared_parent_and_cap() -> None:
    shared = AppFixture()
    shared.permissions.set_grant(PARENT, "viewer@example.test", 1)
    outcome = await shared.deliver(target="child", parent_session_id=PARENT)
    assert outcome.status == "held"
    assert outcome.reason == "parent_forbidden"
    assert not shared.create_calls

    ineligible = AppFixture()
    ineligible.store.conversations[PARENT].parent_conversation_id = ORIGINAL
    ineligible.store.conversations[PARENT].root_conversation_id = ORIGINAL
    outcome = await ineligible.deliver(target="child", parent_session_id=PARENT)
    assert outcome == DeliveryOutcome("held", "parent_ineligible", None)
    assert not ineligible.create_calls

    capped = AppFixture()
    capped.create_exc = HTTPException(409, detail={"code": "child_cap"})
    outcome = await capped.deliver(target="child", parent_session_id=PARENT)
    assert outcome == DeliveryOutcome("held", "child_cap", None)
    assert len(capped.create_calls) == 1 and not capped.startup.enqueued


async def test_admission_refusal_and_never_sent_retry() -> None:
    fixture = AppFixture()

    async def refuse() -> bool:
        return False

    assert await fixture.deliver(target="new_session", admit=refuse) == DeliveryOutcome(
        "held", "admission_denied", None
    )
    assert not fixture.create_calls

    async def broken() -> bool:
        raise RuntimeError("store unavailable")

    assert await fixture.deliver(target="new_session", admit=broken) == DeliveryOutcome(
        "retry", "admission_unavailable", None
    )
    assert not fixture.create_calls

    # Create fails before persisting: retry, with no input sent.
    create_retry = AppFixture()
    create_retry.create_exc = HTTPException(503)
    assert await create_retry.deliver(target="new_session") == DeliveryOutcome(
        "retry", "session_create_failed", None
    )
    assert not create_retry.startup.enqueued

    # Saved input is a retry when the server proves dispatch never happened.
    input_retry = AppFixture()
    input_retry.startup.deliver_saved_result = "not_dispatched"
    runner = FakeRunnerClient(probe_status=200, probe_payload={"status": "cold"})
    input_retry.set_runner(runner)
    assert await input_retry.deliver(allow_cold=True) == DeliveryOutcome(
        "retry", "not_dispatched", ORIGINAL
    )


async def test_persisted_incomplete_input_is_unconfirmed_and_failed_input_retries() -> None:
    fixture = AppFixture()
    fixture.store.items[(ORIGINAL, DELIVERY)] = SimpleNamespace(
        id=DELIVERY,
        stable_id=DELIVERY,
        response_id="response-done",
        status="incomplete",
    )
    runner = FakeRunnerClient(probe_status=200, probe_payload={"status": "cold"})
    fixture.set_runner(runner)
    assert await fixture.deliver(allow_cold=True) == DeliveryOutcome(
        "unconfirmed", "input_unconfirmed", ORIGINAL
    )
    assert not fixture.startup.deliver_saved_calls

    failed_fixture = AppFixture()
    failed_fixture.store.items[(ORIGINAL, DELIVERY)] = SimpleNamespace(
        id=DELIVERY,
        stable_id=DELIVERY,
        response_id=PENDING_INPUT_RESPONSE_ID,
        status="failed",
    )
    failed_runner = FakeRunnerClient(probe_status=200, probe_payload={"status": "cold"})
    failed_fixture.set_runner(failed_runner)
    assert await failed_fixture.deliver(allow_cold=True) == DeliveryOutcome(
        "delivered", None, ORIGINAL
    )
    assert failed_fixture.startup.deliver_saved_calls == [(ORIGINAL, DELIVERY)]


async def test_workspace_changing_head_problem_returns_retry() -> None:
    problem = (
        workspace_pb2.ResolveRepositoryContextResponse.DESCRIPTOR.fields_by_name["problem"]
        .enum_type.values_by_name["REPOSITORY_CONTEXT_PROBLEM_REPOSITORY_CHANGING"]
        .number
    )
    fixture = AppFixture(problem=problem)
    outcome = await fixture.deliver()
    assert outcome == DeliveryOutcome("retry", "workspace_changing", None)


async def test_warm_runtime_state_does_not_infer_warmth_from_registration_or_tokens() -> None:
    lifecycle = SessionRuntimeLifecycle()
    lifecycle.mark_live("session")
    unavailable = SimpleNamespace(running_client=lambda _: None)
    available = SimpleNamespace(running_client=lambda _: object())
    assert warm_runtime_state(lifecycle, unavailable, "session").status == "cold"
    assert warm_runtime_state(lifecycle, available, "session", busy=True).status == "busy"
    assert (
        warm_runtime_state(lifecycle, available, "session", expected_runtime_token="wrong").status
        == "cold"
    )
