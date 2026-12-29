"""Server handover-endpoint tests.

``POST /v1/sessions/{id}/handover`` persists the calling session's handover
as a visible assistant message, points ``omnigent.handover_item`` at it, and
(with ``rotate``) arms ``omnigent.rotate_requested`` plus a visible notice.
Only a top-level session with a supported rotation harness may call it.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent._wrapper_labels import (
    CLAUDE_NATIVE_WRAPPER_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.db.utils import generate_task_id
from omnigent.entities import ErrorData, MessageData, NewConversationItem
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auto_rotation import FAILED_ATTEMPT_LABEL_KEY, INJECTED_REVISION_LABEL_KEY
from omnigent.server.routes import sessions as sessions_facade
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import (
    HANDOVER_ITEM_LABEL_KEY,
    ROTATE_REQUESTED_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.asyncio


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyConversationStore:
    """A conversation store backed by the per-test SQLite database."""
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture()
def published(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture every SSE event published on a session stream."""
    events: list[tuple[str, dict[str, Any]]] = []

    def _capture(
        conversation_id: str,
        event: dict[str, Any],
        track_pending: bool = True,
    ) -> None:
        del track_pending
        events.append((conversation_id, event))

    monkeypatch.setattr(sessions_facade.session_stream, "publish", _capture)
    return events


@pytest.fixture()
def handover_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Any,
) -> FastAPI:
    """App with real stores and no permission store (single-user posture)."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
    )


@pytest_asyncio.fixture()
async def client(handover_app: FastAPI) -> Any:
    """Async client wired to the handover app."""
    transport = httpx.ASGITransport(app=handover_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _create(
    store: SqlAlchemyConversationStore,
    *,
    parent: str | None = None,
    native: bool = True,
) -> str:
    """Create a conversation, optionally stamped as a claude-native wrapper."""
    conversation = store.create_conversation(parent_conversation_id=parent, title="session")
    if native:
        store.set_labels(
            conversation.id,
            {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE},
        )
    return conversation.id


def _handover_messages(store: SqlAlchemyConversationStore, session_id: str) -> list[Any]:
    """All persisted message items on a session."""
    page = store.list_items(session_id, limit=200, order="desc", type="message")
    return list(page.data)


def _rotation_notices(store: SqlAlchemyConversationStore, session_id: str) -> list[Any]:
    """All persisted rotation notices on a session."""
    page = store.list_items(session_id, limit=200, order="desc", type="error")
    return [item for item in page.data if getattr(item.data, "code", None) == "session_rotation"]


async def test_handover_records_item_and_labels(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    published: list[tuple[str, dict[str, Any]]],
) -> None:
    """One note item, both labels, and a rotation notice land on the session."""
    session_id = _create(store)

    response = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "Continue the migration."},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rotate"] is True
    assert isinstance(body["item_id"], str) and body["item_id"]

    messages = _handover_messages(store, session_id)
    assert len(messages) == 1
    assert messages[0].id == body["item_id"]
    assert messages[0].data.role == "assistant"
    assert messages[0].data.is_handover_note is True
    assert messages[0].data.content == [{"type": "output_text", "text": "Continue the migration."}]

    row = store.get_conversation(session_id)
    assert row is not None
    assert row.labels[HANDOVER_ITEM_LABEL_KEY] == body["item_id"]
    assert row.labels[ROTATE_REQUESTED_LABEL_KEY] == str(row.archive_revision)

    notices = _rotation_notices(store, session_id)
    assert len(notices) == 1
    assert notices[0].data.message == (
        "Rotation requested: this session moves to a new session once the current turn ends and "
        "the session is idle. If it cannot, a notice follows."
    )

    published_items = {
        event["item"]["id"]: event["item"]
        for session, event in published
        if session == session_id and event.get("type") == "response.output_item.done"
    }
    note_event = published_items[body["item_id"]]
    assert note_event["is_handover_note"] is True
    assert note_event["content"] == messages[0].data.content
    assert notices[0].id in published_items


async def test_handover_marker_survives_history_copy(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    session_id = _create(store)
    text = "Continue  here.\n\n  Keep the indentation."
    response = await client.post(f"/v1/sessions/{session_id}/handover", json={"handover": text})
    assert response.status_code == 200, response.text
    original = _handover_messages(store, session_id)[0]

    # Copy up to the note, excluding the subsequent rotation notice.
    fork = store.fork_conversation(session_id, up_to_response_id=original.response_id)
    for history_id in (session_id, fork.id):
        response = await client.get(f"/v1/sessions/{history_id}/items")
        assert response.status_code == 200, response.text
        messages = response.json()["data"]
        assert len(messages) == (1 if history_id == fork.id else 2)
        note = messages[0]
        assert (note["id"] == original.id) == (history_id == session_id)
        assert note["is_handover_note"] is True
        assert note["content"] == [{"type": "output_text", "text": text}]


@pytest.mark.parametrize("attempt", [None, "initial", "0:previous-attempt"])
async def test_history_marks_only_legacy_notes_with_a_matching_original_id(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    attempt: str | None,
) -> None:
    session_id = _create(store)
    if attempt == "0:previous-attempt":
        store.set_labels(session_id, {FAILED_ATTEMPT_LABEL_KEY: attempt})
    text = "Remember the exact text."
    message = MessageData(
        role="assistant", agent="example-agent", content=[{"type": "output_text", "text": text}]
    )
    legacy_text = f"{text}\0{attempt}" if attempt else text
    stable_id = hashlib.sha256(
        f"session_handover:{session_id}:{legacy_text}".encode()
    ).hexdigest()[:32]
    reply, note = store.append(
        session_id,
        [
            NewConversationItem(type="message", response_id=generate_task_id(), data=message),
            NewConversationItem(
                type="message", response_id=generate_task_id(), data=message, stable_id=stable_id
            ),
        ],
    )

    response = await client.get(f"/v1/sessions/{session_id}/items")
    assert response.status_code == 200, response.text
    messages = {item["id"]: item for item in response.json()["data"]}
    assert messages[note.id]["is_handover_note"] is True
    assert "is_handover_note" not in messages[reply.id]
    assert messages[note.id]["content"] == messages[reply.id]["content"]
    assert not _handover_messages(store, session_id)[0].data.is_handover_note

    if attempt is None:
        fork = store.fork_conversation(session_id, up_to_response_id=note.response_id)
        response = await client.get(f"/v1/sessions/{fork.id}/items")
        assert response.status_code == 200, response.text
        copied = response.json()["data"]
        assert len(copied) == 2
        assert all("is_handover_note" not in item for item in copied)


async def test_handover_rotate_false_records_only_the_note(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """``rotate=false`` records the note but arms nothing."""
    session_id = _create(store)

    response = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "Context for later.", "rotate": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["rotate"] is False

    row = store.get_conversation(session_id)
    assert row is not None
    assert row.labels[HANDOVER_ITEM_LABEL_KEY] == response.json()["item_id"]
    assert ROTATE_REQUESTED_LABEL_KEY not in row.labels
    assert _rotation_notices(store, session_id) == []


async def test_handover_same_text_does_not_duplicate(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """A retry with the same text reuses the stable item and notice ids."""
    session_id = _create(store)

    first = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "Same note."},
    )
    second = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "Same note."},
    )
    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["item_id"] == first.json()["item_id"]
    assert len(_handover_messages(store, session_id)) == 1
    assert len(_rotation_notices(store, session_id)) == 1


async def test_handover_child_session_refused(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """A sub-agent session cannot record a handover."""
    parent_id = _create(store)
    child_id = _create(store, parent=parent_id)

    response = await client.post(
        f"/v1/sessions/{child_id}/handover",
        json={"handover": "Child note."},
    )
    assert response.status_code == 400, response.text
    assert "not_top_level" in response.text
    assert _handover_messages(store, child_id) == []


async def test_handover_non_native_session_refused(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """A session that is not claude-native / codex-native cannot rotate."""
    session_id = _create(store, native=False)

    response = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "SDK note."},
    )
    assert response.status_code == 400, response.text
    assert "not_native" in response.text
    assert _handover_messages(store, session_id) == []


@pytest.mark.parametrize("harness", ["pi", "pi-native", "antigravity-native", "ag-acp"])
@pytest.mark.parametrize("rotate", [True, False])
async def test_pi_handover_is_recorded_for_top_level_session(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    harness: str,
    rotate: bool,
) -> None:
    session = store.create_conversation(harness_override=harness)

    response = await client.post(
        f"/v1/sessions/{session.id}/handover",
        json={"handover": "Continue with the children.", "rotate": rotate},
    )

    assert response.status_code == 200, response.text
    row = store.get_conversation(session.id)
    assert row is not None
    assert row.labels[HANDOVER_ITEM_LABEL_KEY] == response.json()["item_id"]
    if rotate:
        assert row.labels[ROTATE_REQUESTED_LABEL_KEY] == str(row.archive_revision)
    else:
        assert ROTATE_REQUESTED_LABEL_KEY not in row.labels


async def test_ag_acp_handover_succession_delivers_note_and_drops_clear_boundary(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end ag-acp handover rotate=true creates successor, delivers note, archives parent."""
    from omnigent.server import session_succession
    from omnigent.stores.conversation_store import (
        HISTORY_CLEAR_AFTER_LABEL_KEY,
        SUCCEEDED_BY_LABEL_KEY,
        SUCCEEDS_LABEL_KEY,
    )

    class _FakeSuccessionRunner:
        def __init__(self) -> None:
            self.posts: list[tuple[str, dict[str, Any] | None]] = []

        async def post(
            self,
            url: str,
            *,
            json: dict[str, Any] | None = None,
            timeout: float | None = None,
        ) -> httpx.Response:
            del timeout
            self.posts.append((url, json))
            if url.endswith("/succession"):
                return httpx.Response(200, json={"status": "rekeyed", "dropped": []})
            if url.endswith("/succession/release"):
                return httpx.Response(200, json={"status": "released", "delivered": 0})
            return httpx.Response(200, json={})

    fake_runner = _FakeSuccessionRunner()
    delivered: list[tuple[str, str]] = []

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> _FakeSuccessionRunner:
        return fake_runner

    async def _capture_system_message(
        target_session_id: str,
        text: str,
        **_kw: Any,
    ) -> bool:
        delivered.append((target_session_id, text))
        return True

    monkeypatch.setattr(sessions_facade, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(session_succession, "_post_system_message", _capture_system_message)

    agent = SqlAlchemyAgentStore(store.storage_location).create(
        "d" * 32, "ag-acp-handover-agent", "unused-bundle"
    )
    source = store.create_conversation(
        agent_id=agent.id,
        runner_id="b1b2c3d4e5f60718293a4b5c6d7e8f02",
        harness_override="ag-acp",
        workspace="/opt/work/acp-handover",
        labels={HISTORY_CLEAR_AFTER_LABEL_KEY: "item_old_clear"},
    )
    handover_resp = await client.post(
        f"/v1/sessions/{source.id}/handover",
        json={"handover": "Resume ag-acp work from checkpoint.", "rotate": True},
    )
    assert handover_resp.status_code == 200, handover_resp.text

    succ_create = await client.post(f"/v1/sessions/{source.id}/successor")
    assert succ_create.status_code == 200, succ_create.text
    successor_id = succ_create.json()["id"]

    succession = await client.post(
        f"/v1/sessions/{source.id}/succession",
        json={"target_session_id": successor_id, "allow_empty": True},
    )
    assert succession.status_code == 200, succession.text
    assert succession.json()["status"] == "done"

    old_row = store.get_conversation(source.id)
    new_row = store.get_conversation(successor_id)
    assert old_row is not None and new_row is not None
    assert old_row.archived is True
    assert old_row.labels[SUCCEEDED_BY_LABEL_KEY] == successor_id
    assert new_row.labels[SUCCEEDS_LABEL_KEY] == source.id
    assert HISTORY_CLEAR_AFTER_LABEL_KEY not in new_row.labels
    assert delivered and delivered[0][0] == successor_id
    assert "Resume ag-acp work from checkpoint." in delivered[0][1]


async def test_handover_empty_text_refused(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """Whitespace-only handover text is rejected."""
    session_id = _create(store)

    response = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "   \n"},
    )
    assert response.status_code == 400, response.text
    assert "invalid_input" in response.text
    assert _handover_messages(store, session_id) == []


@pytest.mark.parametrize(
    "harness", ["claude-native", "codex-native", "pi", "pi-native", "antigravity-native", "ag-acp"]
)
@pytest.mark.parametrize("mode", ["off", "due", "compacted", "above_threshold"])
async def test_auto_handover_rechecks_context(client, store, harness, mode):
    from omnigent.server.auto_rotation import FRESH_ROUND_LABEL_KEY, NOTICED_COUNT_LABEL_KEY
    from tests.server.test_auto_rotation import _compact

    conv = store.create_conversation(harness_override=harness)
    if harness in {"antigravity-native", "ag-acp"}:
        marker = "4"
    else:
        for _ in range(4):
            _compact(store, conv.id)
        marker = str(store.get_compaction_stats(conv.id).last_compaction_at * 1_000_000)
    store.set_labels(
        conv.id,
        {
            "omnigent.auto_rotation": "off" if mode == "off" else "on",
            "omnigent.last_context_tokens": "100000" if mode == "above_threshold" else "150000",
            "omnigent.last_auto_compact_token_limit": "200000",
            "omnigent.auto_rotation_state.inferred_compactions": "4",
            FRESH_ROUND_LABEL_KEY: marker,
            NOTICED_COUNT_LABEL_KEY: "previous" if mode == "compacted" else marker,
        },
    )
    response = await client.post(
        f"/v1/sessions/{conv.id}/handover",
        json={"handover": "Continue.", "rotate": True, "auto": True},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["rotate"] is (mode == "due")
    assert (
        result["deferred"]
        == {
            "off": "switch_off",
            "due": None,
            "compacted": "compacted",
            "above_threshold": "above_threshold",
        }[mode]
    )
    labels = store.get_conversation(conv.id).labels
    assert HANDOVER_ITEM_LABEL_KEY in labels
    assert (ROTATE_REQUESTED_LABEL_KEY in labels) is (mode == "due")
    if mode in {"off", "above_threshold"}:
        assert NOTICED_COUNT_LABEL_KEY not in labels


async def test_auto_without_rotation_is_invalid(client, store):
    session_id = _create(store)
    response = await client.post(
        f"/v1/sessions/{session_id}/handover",
        json={"handover": "Continue.", "rotate": False, "auto": True},
    )
    assert response.status_code == 400
    assert _handover_messages(store, session_id) == []


async def test_metadata_exposes_archive_revision_for_stale_rotation_guard(client, store):
    agent = SqlAlchemyAgentStore(store.storage_location).create(
        "a" * 32, "test-agent", "unused-bundle"
    )
    session_id = store.create_conversation(agent_id=agent.id, harness_override="codex-native").id
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    store.update_conversation(session_id, archived=True)
    store.update_conversation(session_id, archived=False)
    response = await client.get(
        f"/v1/sessions/{session_id}",
        params={"include_items": "false", "include_liveness": "false"},
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["archive_revision"] == store.get_conversation(session_id).archive_revision
    assert snapshot["archive_revision"] > 0
    assert snapshot["labels"][ROTATE_REQUESTED_LABEL_KEY] == "0"


async def test_injection_claim_serializes_replays_and_new_revision(client, store):
    session_id = _create(store)
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    url = f"/v1/sessions/{session_id}/handover/injection"
    replies = await asyncio.gather(
        *(client.post(url, json={"archive_revision": "0"}) for _ in range(2))
    )
    assert sorted(r.json()["status"] for r in replies) == ["claimed", "unconfirmed"]
    assert store.get_conversation(session_id).labels[INJECTED_REVISION_LABEL_KEY] == "0"
    await client.post(url, json={"archive_revision": "0", "input_cleared": "true"})
    store.update_conversation(session_id, archived=True)
    store.update_conversation(session_id, archived=False)
    revision = str(store.get_conversation(session_id).archive_revision)
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: revision})
    assert (await client.post(url, json={"archive_revision": revision})).json() == {
        "status": "claimed"
    }
    assert store.get_conversation(session_id).labels[INJECTED_REVISION_LABEL_KEY] == revision
    response = await client.patch(
        f"/v1/sessions/{session_id}", json={"labels": {INJECTED_REVISION_LABEL_KEY: "0"}}
    )
    assert response.status_code == 400
    assert store.get_conversation(session_id).labels[INJECTED_REVISION_LABEL_KEY] == revision


@pytest.mark.parametrize(
    "state", ["archived", "child", "superseded", "stale", "missing", "unsupported"]
)
async def test_injection_claim_rejects_ineligible_request(client, store, state):
    session_id = _create(store, native=state != "unsupported")
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    if state == "archived":
        store.update_conversation(session_id, archived=True)
    elif state == "child":
        parent = _create(store)
        session_id = _create(store, parent=parent)
        store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    elif state == "superseded":
        store.set_labels(session_id, {"omnigent.succeeded_by": "conv_next"})
    elif state == "stale":
        store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "1"})
    elif state == "missing":
        store.delete_label(session_id, ROTATE_REQUESTED_LABEL_KEY)
    response = await client.post(
        f"/v1/sessions/{session_id}/handover/injection", json={"archive_revision": "0"}
    )
    assert response.json() == {"status": "not_requested"}
    assert INJECTED_REVISION_LABEL_KEY not in store.get_conversation(session_id).labels


async def test_injection_claim_rejects_invalid_or_absent_session(client, store):
    session_id = _create(store)
    response = await client.post(
        f"/v1/sessions/{session_id}/handover/injection", json={"archive_revision": "bad"}
    )
    assert response.status_code == 400
    response = await client.post(
        "/v1/sessions/conv_missing/handover/injection", json={"archive_revision": "0"}
    )
    assert response.status_code == 404


async def test_runner_restart_keeps_injection_claim_and_reports_unconfirmed(
    client, store, monkeypatch, tmp_path
):
    from omnigent.harnesses.claude_native import bridge
    from omnigent.runner.resource_registry import SessionResourceView
    from tests._helpers.providers import isolate_provider_resolution
    from tests.runner.conftest import _runner_client
    from tests.runner.test_pending_rotation_idle_edge import _build_app, _RotationServerClient
    from tests.server.test_auto_rotation_notices import service

    # Both runners exercise the real rotation routes without launching a vendor terminal.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    isolate_provider_resolution(monkeypatch, tmp_path / "config")

    async def launch(ctx):
        return SessionResourceView(
            id="terminal_claude_main", type="terminal", session_id=ctx.session_id, name="claude"
        )

    def unavailable_relay(**_kwargs):
        # Session creation also starts a listener independently of terminal launch.
        raise OSError("No tool relay for the simulated terminal")

    monkeypatch.setattr("omnigent.runner.native._launch_claude", launch)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    monkeypatch.setattr(bridge, "start_tool_relay", unavailable_relay)
    session_id = store.create_conversation(harness_override="claude-native").id
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0", "omnigent.auto_rotation": "on"})
    effects = []

    def inject(*args, **kwargs):
        # Observe committed server state at the actual injection boundary.
        assert store.get_conversation(session_id).labels[INJECTED_REVISION_LABEL_KEY] == "0"
        effects.append(kwargs["command"])

    monkeypatch.setattr(bridge, "inject_slash_command", inject)

    class Server(_RotationServerClient):
        async def get(self, url, **kwargs):
            row = store.get_conversation(session_id)
            self.labels, self.archive_revision = row.labels, row.archive_revision
            return await super().get(url, **kwargs)

        async def post(self, url, **kwargs):
            if url.endswith("/handover/injection"):
                return await client.post(url, **kwargs)
            return await super().post(url, **kwargs)

    server = Server()
    url = f"/v1/sessions/{session_id}/pending-rotation"
    async with _runner_client(_build_app(server)) as runner:
        response = await runner.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": "ag_rotation"}
        )
        assert response.status_code == 201
        assert (await runner.post(url)).json() == {"status": "started"}
    assert effects == ["/clear"]
    # A new app creates a genuinely empty rotations_started closure.
    async with _runner_client(_build_app(server)) as restarted:
        response = await restarted.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": "ag_rotation"}
        )
        assert response.status_code == 201
        assert (await restarted.post(url)).json() == {"status": "unconfirmed"}
        notices = service(store, restarted, [], ["idle"], [{}])
        await notices.start(SimpleNamespace())
        try:
            for _ in range(6):
                await notices.tick()
            assert effects == ["/clear"]
            errors = [
                i.data
                for i in store.list_items(session_id, type="error").data
                if isinstance(i.data, ErrorData) and i.data.code == "session_rotation_failed"
            ]
            assert len(errors) == 1
            assert "unconfirmed" in errors[0].message
            assert "will not be retried automatically" in errors[0].message
            # A distinct round at the same archive revision can inject once.
            store.set_labels(session_id, {"omnigent.auto_rotation_state.attempt": "next-round"})
            notices.track(session_id, "0")
            assert (await restarted.post(url)).json() == {"status": "started"}
            assert (await restarted.post(url)).json() == {"status": "unconfirmed"}
            for _ in range(2):
                await notices.tick()
            assert effects == ["/clear", "/clear"]
            assert len(store.list_items(session_id, type="error").data) == 2
        finally:
            await notices.shutdown()


async def test_new_attempt_same_revision_claims_once_and_rejects_old_request(client, store):
    prefix = "omnigent.auto_rotation_state."
    session_id = _create(store)
    store.set_labels(
        session_id,
        {
            ROTATE_REQUESTED_LABEL_KEY: "0",
            INJECTED_REVISION_LABEL_KEY: "0",
            prefix + "attempt": "next-round",
        },
    )
    url = f"/v1/sessions/{session_id}/handover/injection"
    assert (await client.post(url, json={"archive_revision": "0"})).json()[
        "status"
    ] == "not_requested"
    body = {"archive_revision": "0", "attempt": "next-round"}
    replies = await asyncio.gather(*(client.post(url, json=body) for _ in range(2)))
    assert sorted(r.json()["status"] for r in replies) == ["claimed", "unconfirmed"]
    assert (await client.post(url, json=body | {"draft_may_remain": "true"})).json()[
        "status"
    ] == "draft_may_remain"
    store.set_labels(session_id, {prefix + "attempt": "later-round"})
    assert (
        await client.post(url, json={"archive_revision": "0", "attempt": "later-round"})
    ).json()["status"] == "draft_may_remain"


@pytest.mark.parametrize("harness", ["claude-native", "antigravity-native"])
async def test_failed_round_retries_without_resetting_compactions(client, store, harness):
    from omnigent.server.auto_rotation import (
        ATTEMPT_LABEL_KEY,
        DRAFT_LABEL_KEY,
        FAILED_ATTEMPT_LABEL_KEY,
        FRESH_ROUND_LABEL_KEY,
        INFERRED_COMPACTIONS_LABEL_KEY,
        auto_rotation_for,
        rotation_attempt,
    )
    from tests.server.test_auto_rotation import _compact

    conv = store.create_conversation(harness_override=harness)
    if harness != "antigravity-native":
        for _ in range(3):
            _compact(store, conv.id)
    store.set_labels(
        conv.id,
        {
            "omnigent.auto_rotation": "on",
            "omnigent.auto_rotation.compactions": "3",
            INFERRED_COMPACTIONS_LABEL_KEY: "3",
            "omnigent.last_context_tokens": "150000",
            "omnigent.last_context_window": "200000",
        },
    )
    status = auto_rotation_for(store.get_conversation(conv.id), store)
    store.set_labels(conv.id, {FRESH_ROUND_LABEL_KEY: str(status.round_marker)})
    url = f"/v1/sessions/{conv.id}/handover"
    body = {"handover": "Same note", "rotate": True, "auto": True}
    assert (await client.post(url, json=body)).json()["rotate"] is True
    first = store.get_conversation(conv.id)
    store.set_labels(conv.id, {FAILED_ATTEMPT_LABEL_KEY: rotation_attempt(first.labels, 0)})
    assert auto_rotation_for(store.get_conversation(conv.id), store).due
    # The fourth round retains the cumulative eligibility from the first three.
    if harness == "antigravity-native":
        store.set_labels(conv.id, {INFERRED_COMPACTIONS_LABEL_KEY: "4"})
    else:
        _compact(store, conv.id)
    status = auto_rotation_for(store.get_conversation(conv.id), store)
    store.set_labels(conv.id, {FRESH_ROUND_LABEL_KEY: str(status.round_marker)})
    assert auto_rotation_for(store.get_conversation(conv.id), store).due
    assert (await client.post(url, json=body)).json()["rotate"] is True
    row = store.get_conversation(conv.id)
    assert row.labels[ATTEMPT_LABEL_KEY] != first.labels[ATTEMPT_LABEL_KEY]
    claim = {"archive_revision": "0", "attempt": row.labels[ATTEMPT_LABEL_KEY]}
    claim_url = url + "/injection"
    assert (await client.post(claim_url, json=claim)).json()["status"] == "claimed"
    assert store.get_conversation(conv.id).labels[DRAFT_LABEL_KEY] == "true"
    assert (await client.post(claim_url, json=claim | {"input_cleared": "true"})).json()[
        "status"
    ] == "unconfirmed"
    store.set_labels(conv.id, {FAILED_ATTEMPT_LABEL_KEY: rotation_attempt(row.labels, 0)})
    assert not auto_rotation_for(store.get_conversation(conv.id), store).due
    assert (await client.post(url, json=body)).json()["rotate"] is False


async def test_claude_clear_reconciles_failed_attempt_and_starts_new_round(
    client, store, published
):
    from omnigent.server.auto_rotation import (
        ATTEMPT_LABEL_KEY,
        FRESH_ROUND_LABEL_KEY,
        auto_rotation_for,
        rotation_attempt,
    )
    from tests.server.test_auto_rotation import _compact

    binding = "bound-runner-fixture"
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: binding}
    conv = store.create_conversation(
        harness_override="claude-native", runner_id=token_bound_runner_id(binding)
    )
    store.set_labels(
        conv.id,
        {
            "omnigent.auto_rotation": "on",
            "omnigent.auto_rotation.compactions": "3",
            "omnigent.last_context_window": "200000",
        },
    )

    def mark_round_due():
        row = store.get_conversation(conv.id)
        store.set_labels(
            conv.id,
            {
                FRESH_ROUND_LABEL_KEY: str(auto_rotation_for(row, store).round_marker),
                "omnigent.last_context_tokens": "180000",
            },
        )

    for _ in range(6):
        _compact(store, conv.id)
    mark_round_due()
    status_url = f"/v1/sessions/{conv.id}/auto-rotation"
    handover_url = f"/v1/sessions/{conv.id}/handover"
    claim_url = handover_url + "/injection"
    body = {"handover": "Handover note", "rotate": True, "auto": True}
    assert (await client.post(handover_url, json=body)).json()["rotate"] is True
    labels = store.get_conversation(conv.id).labels
    claim = {"archive_revision": "0", "attempt": labels[ATTEMPT_LABEL_KEY]}
    runner_time = str(time.time_ns() // 1_000_000 - 86_400_000)
    assert (
        await client.post(
            claim_url, headers=headers, json=claim | {"injection_started_at": runner_time}
        )
    ).json() == {"status": "claimed"}
    await client.post(claim_url, json=claim | {"input_cleared": "true"})
    store.set_labels(conv.id, {FAILED_ATTEMPT_LABEL_KEY: rotation_attempt(labels, 0)})
    status = (await client.get(status_url)).json()
    assert (status["compactions"], status["rotation_request"]) == (6, "unconfirmed")
    stale = await client.post(claim_url, headers=headers, json=claim | {"clear_observed_at": "1"})
    assert stale.json() == {"status": "not_requested"}
    evidence = claim | {"clear_observed_at": str(int(runner_time) + 1)}
    assert (await client.post(claim_url, json=evidence)).status_code == 403
    assert (
        await client.post(
            claim_url, headers={RUNNER_TUNNEL_TOKEN_HEADER: "other-runner-fixture"}, json=evidence
        )
    ).status_code == 403
    assert store.get_conversation(conv.id).labels[FAILED_ATTEMPT_LABEL_KEY] == rotation_attempt(
        labels, 0
    )
    assert (await client.post(claim_url, headers=headers, json=evidence)).json() == {
        "status": "reconciled"
    }
    status = (await client.get(status_url)).json()
    assert (status["compactions"], status["compactions_setting"], status["rotation_request"]) == (
        0,
        3,
        None,
    )
    assert store.get_compaction_stats(conv.id).count == 6
    assert (await client.post(claim_url, headers=headers, json=evidence)).json() == {
        "status": "reconciled"
    }
    count_event = "session.compaction_count.changed"
    events_url = f"/v1/sessions/{conv.id}/events"
    finished = await client.post(
        events_url, json={"type": "external_compaction_status", "data": {"status": "completed"}}
    )
    assert finished.is_success
    assert [event for _, event in published if event["type"] == count_event] == [
        {"type": count_event}
    ]
    assert (await client.get(status_url)).json()["compactions"] == 0
    compact_event = {
        "type": "compaction",
        "data": {
            "summary": "Summary",
            "last_item_id": "a" * 32,
            "model": "example/model",
            "token_count": 10,
            "source_id": "summary-source",
        },
    }
    first = await client.post(events_url, json=compact_event)
    assert first.is_success and not first.json()["replayed"]
    repeated = await client.post(events_url, json=compact_event)
    assert repeated.is_success and repeated.json()["replayed"]
    assert (await client.get(status_url)).json()["compactions"] == 1
    mark_round_due()
    assert (await client.post(handover_url, json=body)).json()["rotate"] is False
    for _ in range(2):
        _compact(store, conv.id)
    mark_round_due()
    assert (await client.post(handover_url, json=body)).json()["rotate"] is True
    next_claim = {
        "archive_revision": "0",
        "attempt": store.get_conversation(conv.id).labels[ATTEMPT_LABEL_KEY],
    }
    assert next_claim != claim
    assert (await client.post(claim_url, json=next_claim)).json() == {"status": "claimed"}
    assert (await client.post(claim_url, headers=headers, json=evidence)).json() == {
        "status": "not_requested"
    }
    assert [event for _, event in published if event["type"] == count_event] == [
        {"type": count_event},
        {"type": count_event},
    ]


@pytest.mark.parametrize(
    "key",
    [
        "attempt",
        "injected_attempt",
        "failed_attempt",
        "attempt_item",
        "attempt_compactions",
        "draft_may_remain",
        "injected_at",
        "compactions_after",
        "reconciled_clear",
    ],
)
async def test_rotation_state_cannot_be_seeded_or_patched(client, store, key):
    key = "omnigent.auto_rotation_state." + key
    session_id = _create(store)
    assert (
        await client.patch(f"/v1/sessions/{session_id}", json={"labels": {key: "forged"}})
    ).status_code == 400
    from omnigent.server.routes._sessions.helpers import _strip_succession_operation_labels

    labels = {key: "copied", "omnigent.auto_rotation": "on"}
    _strip_succession_operation_labels(labels)
    assert labels == {"omnigent.auto_rotation": "on"}


@pytest.mark.parametrize("harness", ["pi", "ag-acp"])
async def test_pi_claim_never_marks_terminal_draft(client, store, harness):
    conv = store.create_conversation(harness_override=harness)
    store.set_labels(
        conv.id,
        {ROTATE_REQUESTED_LABEL_KEY: "0", "omnigent.auto_rotation_state.attempt": "rpc-attempt"},
    )
    response = await client.post(
        f"/v1/sessions/{conv.id}/handover/injection",
        json={"archive_revision": "0", "attempt": "rpc-attempt"},
    )
    assert response.json()["status"] == "claimed"
    assert (
        "omnigent.auto_rotation_state.draft_may_remain"
        not in store.get_conversation(conv.id).labels
    )


async def test_manual_request_keeps_a_typed_attempt_fenced_until_it_fails(client, store):
    """A typed, unconfirmed command defers a manual request; a failed one gets a new attempt."""
    from omnigent.server.auto_rotation import ATTEMPT_LABEL_KEY, rotation_attempt

    session_id = _create(store)
    url = f"/v1/sessions/{session_id}/handover"
    claim_url = url + "/injection"
    body = {"handover": "Same note", "rotate": True}
    assert (await client.post(url, json=body)).json()["rotate"] is True
    first = store.get_conversation(session_id).labels[ATTEMPT_LABEL_KEY]
    claim = {"archive_revision": "0", "attempt": first}
    assert (await client.post(claim_url, json=claim)).json()["status"] == "claimed"
    assert (await client.post(claim_url, json=claim | {"input_cleared": "true"})).json()[
        "status"
    ] == "unconfirmed"
    response = (await client.post(url, json=body)).json()
    assert (response["rotate"], response["deferred"]) == (False, "unconfirmed")
    assert store.get_conversation(session_id).labels[ATTEMPT_LABEL_KEY] == first
    labels = store.get_conversation(session_id).labels
    store.set_labels(session_id, {FAILED_ATTEMPT_LABEL_KEY: rotation_attempt(labels, 0)})
    assert (await client.post(url, json=body)).json()["rotate"] is True
    second = store.get_conversation(session_id).labels[ATTEMPT_LABEL_KEY]
    assert second != first
    claim = {"archive_revision": "0", "attempt": second}
    assert (await client.post(claim_url, json=claim)).json()["status"] == "claimed"


async def test_manual_request_during_a_pending_claim_keeps_its_attempt(client, store):
    """Either order of a manual request and a claim leaves one attempt and a working receipt."""
    from omnigent.server.auto_rotation import ATTEMPT_LABEL_KEY, DRAFT_LABEL_KEY

    session_id = _create(store)
    url = f"/v1/sessions/{session_id}/handover"
    claim_url = url + "/injection"
    body = {"handover": "Continue.", "rotate": True}
    assert (await client.post(url, json=body)).json()["rotate"] is True
    attempt = store.get_conversation(session_id).labels[ATTEMPT_LABEL_KEY]
    # A request before the claim reuses the never-typed attempt, so the claim still matches.
    assert (await client.post(url, json=body)).json()["rotate"] is True
    assert store.get_conversation(session_id).labels[ATTEMPT_LABEL_KEY] == attempt
    claim = {"archive_revision": "0", "attempt": attempt}
    assert (await client.post(claim_url, json=claim)).json()["status"] == "claimed"
    # A request after the claim defers and leaves the claim's receipt applicable.
    response = (await client.post(url, json=body)).json()
    assert (response["rotate"], response["deferred"]) == (False, "draft_may_remain")
    assert (await client.post(claim_url, json=claim | {"input_cleared": "true"})).json()[
        "status"
    ] == "unconfirmed"
    assert DRAFT_LABEL_KEY not in store.get_conversation(session_id).labels


async def test_manual_request_with_a_possible_draft_is_deferred(client, store):
    """A command that may remain typed needs a person; the request says so instead of rotating."""
    from omnigent.server.auto_rotation import DRAFT_LABEL_KEY

    session_id = _create(store)
    store.set_labels(session_id, {DRAFT_LABEL_KEY: "true"})
    response = await client.post(
        f"/v1/sessions/{session_id}/handover", json={"handover": "Continue.", "rotate": True}
    )
    assert response.json()["rotate"] is False
    assert response.json()["deferred"] == "draft_may_remain"
    row = store.get_conversation(session_id)
    assert ROTATE_REQUESTED_LABEL_KEY not in row.labels
    assert row.labels[HANDOVER_ITEM_LABEL_KEY] == response.json()["item_id"]
    assert _rotation_notices(store, session_id) == []


@pytest.mark.parametrize("attempt_id", ["busy-round", ""])
async def test_released_claim_lets_the_same_attempt_claim_again(client, store, attempt_id):
    """A refusal that typed nothing returns its claim; a stale release changes nothing."""
    from omnigent.server.auto_rotation import DRAFT_LABEL_KEY, INJECTED_ATTEMPT_LABEL_KEY

    session_id = _create(store)
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    if attempt_id:
        store.set_labels(session_id, {"omnigent.auto_rotation_state.attempt": attempt_id})
    url = f"/v1/sessions/{session_id}/handover/injection"
    claim = {"archive_revision": "0", "attempt": attempt_id}
    assert (await client.post(url, json=claim)).json()["status"] == "claimed"
    stale = {"archive_revision": "0", "attempt": "other-round", "released": "true"}
    assert (await client.post(url, json=stale)).json()["status"] == "not_requested"
    assert store.get_conversation(session_id).labels[DRAFT_LABEL_KEY] == "true"
    release = claim | {"released": "true"}
    assert (await client.post(url, json=release)).json()["status"] == "released"
    labels = store.get_conversation(session_id).labels
    assert DRAFT_LABEL_KEY not in labels and INJECTED_ATTEMPT_LABEL_KEY not in labels
    # A request without an attempt id was also fenced by revision; that fence goes too.
    assert (INJECTED_REVISION_LABEL_KEY in labels) is bool(attempt_id)
    assert (await client.post(url, json=claim)).json()["status"] == "claimed"


async def test_release_after_the_attempt_changed_keeps_the_old_claim(client, store):
    """A release names the current attempt; an older claim left in the labels stays fenced."""
    from omnigent.server.auto_rotation import DRAFT_LABEL_KEY, INJECTED_ATTEMPT_LABEL_KEY

    session_id = _create(store)
    prefix = "omnigent.auto_rotation_state."
    store.set_labels(session_id, {ROTATE_REQUESTED_LABEL_KEY: "0", prefix + "attempt": "old"})
    url = f"/v1/sessions/{session_id}/handover/injection"
    assert (await client.post(url, json={"archive_revision": "0", "attempt": "old"})).json()[
        "status"
    ] == "claimed"
    store.set_labels(session_id, {prefix + "attempt": "new"})
    release = {"archive_revision": "0", "attempt": "old", "released": "true"}
    assert (await client.post(url, json=release)).json()["status"] == "not_requested"
    labels = store.get_conversation(session_id).labels
    assert labels[INJECTED_ATTEMPT_LABEL_KEY] == "0:old" and labels[DRAFT_LABEL_KEY] == "true"


@pytest.mark.parametrize("switch", ["on", "off"])
async def test_manual_request_is_tracked_with_auto_rotation_on_or_off(
    client, store, handover_app, switch
):
    """Off, nothing retries; the tracker still reports a request that did not run."""
    # Auto-rotation eligibility reads the resolved harness, not the wrapper label.
    session_id = store.create_conversation(harness_override="claude-native").id
    store.set_labels(session_id, {"omnigent.auto_rotation": switch})
    response = await client.post(
        f"/v1/sessions/{session_id}/handover", json={"handover": "Continue.", "rotate": True}
    )
    assert response.json()["rotate"] is True
    notices = handover_app.state.auto_rotation_notices
    assert any(key[1] == session_id for key in notices._retry)
