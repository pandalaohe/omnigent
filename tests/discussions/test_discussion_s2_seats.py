"""Integration and store tests for discussion mode S2 (seat sourcing, exemptions, fences)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.datastructures import Headers

from omnigent.entities import NewConversationItem
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    UnifiedAuthProvider,
)
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY
from omnigent.server.discussions import (
    DISCUSSION_FOCUS_LABEL_KEY,
    DISCUSSION_SEAT_LABEL_KEY,
    DiscussionStatus,
    HeldProducerKind,
    SeatState,
)
from omnigent.server.discussions.coordinator import DiscussionCoordinator
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
from omnigent.server.host_load_queue import HostLoadQueue, decide_hold, start_allowed
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.session_choice import SLOT_LABEL, holds_slot
from omnigent.server.session_open_rate import CREATE_ORIGIN_AGENT, CREATE_ORIGIN_HEADER
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.helpers import create_test_agent

HOST = "1" * 32
MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
}


class _HeaderAuth:
    host_terminal_signing_secret: bytes | None = None

    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("X-Test-User") or request.headers.get("X-Forwarded-Email")


def _build_s2_app(
    tmp_path: Path,
    db_uri: str,
    *,
    conv_db_uri: str | None = None,
    auth_provider: Any = None,
    with_permissions: bool = True,
    with_projects: bool = True,
    with_prefs: bool = True,
    with_hosts: bool = True,
    features: dict[str, str] | None = None,
) -> Any:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri, conversation_storage_location=conv_db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri) if with_permissions else None
    if with_permissions and auth_provider is None:
        auth_provider = UnifiedAuthProvider(source="header", local_single_user=True)
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri) if with_prefs else None
    host_store = HostStore(db_uri) if with_hosts else None
    proj_store = SqlAlchemyProjectStore(db_uri) if with_projects else None
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=perm_store,
        auth_provider=auth_provider,
        user_preferences_store=prefs_store,
        host_store=host_store,
        project_store=proj_store,
        feature_flags=resolve_feature_flags(features or {"OMNIGENT_FEATURES": "discussions"}),
    )


async def test_reserved_labels_rejected_on_create_and_patch(tmp_path: Path) -> None:
    """Reserved labels omnigent.discussion_seat and omnigent.discussion_focus return 400."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client)
        base_id = agent["_session_id"]
        for key in (
            DISCUSSION_SEAT_LABEL_KEY,
            DISCUSSION_FOCUS_LABEL_KEY,
            f"{DISCUSSION_SEAT_LABEL_KEY}.extra",
            f"{DISCUSSION_FOCUS_LABEL_KEY}.extra",
        ):
            bad_create = await client.post(
                "/v1/sessions",
                json={"agent_id": agent["id"], "labels": {key: "disc-1"}},
            )
            assert bad_create.status_code == 400, bad_create.text

            bad_patch = await client.patch(
                f"/v1/sessions/{base_id}",
                json={"labels": {key: "disc-1"}},
            )
            assert bad_patch.status_code == 400, bad_patch.text


async def test_s2_seat_sourcing_modes_bounds_owner_and_rollback(tmp_path: Path) -> None:
    """4 sourcing modes, starter busy fallback, bounds, permissions, same-owner, and rollback."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, auth_provider=_HeaderAuth(), with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    perm_store: SqlAlchemyPermissionStore = app.state.permission_store
    headers_alice = {"X-Test-User": "alice"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client, name="s2-agent", user="alice")
        agent_id = agent["id"]

        starter = conv_store.create_conversation(agent_id=agent_id, title="starter")
        idle_s = conv_store.create_conversation(agent_id=agent_id, title="idle-seat")
        busy_s = conv_store.create_conversation(agent_id=agent_id, title="busy-seat")
        conv_store.set_session_live_status(busy_s.id, "running")
        bob_s = conv_store.create_conversation(agent_id=agent_id, title="bob-seat")
        for sid in (starter.id, idle_s.id, busy_s.id):
            perm_store.ensure_user("alice")
            perm_store.grant("alice", sid, LEVEL_OWNER)
        perm_store.ensure_user("bob")
        perm_store.grant("bob", bob_s.id, LEVEL_OWNER)
        # Share bob_s with alice at LEVEL_EDIT, but effective_owner_id is still bob != alice.
        from omnigent.server.auth import LEVEL_EDIT

        perm_store.grant("alice", bob_s.id, LEVEL_EDIT)

        # Bounds: max_seats=4 refuses 5 seats.
        too_many = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Too many?",
                "settings": {"seat_sourcing": "fresh_others", "max_seats": 4},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B"},
                    {"letter": "C"},
                    {"letter": "D"},
                    {"letter": "E"},
                ],
            },
        )
        assert too_many.status_code == 400

        # Same-owner refusal on reused seat.
        diff_owner = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Owner mismatch?",
                "settings": {"seat_sourcing": "reuse"},
                "seats": [
                    {"letter": "A", "session_id": starter.id, "role": "moderator"},
                    {"letter": "B", "session_id": idle_s.id},
                    {"letter": "C", "session_id": bob_s.id},
                ],
            },
        )
        assert diff_owner.status_code == 403

        # Permission refusal when bob has only LEVEL_READ on starter.
        perm_store.grant("bob", starter.id, LEVEL_READ)
        no_edit = await client.post(
            "/v1/discussions",
            headers={"X-Test-User": "bob"},
            json={
                "starting_session_id": starter.id,
                "question": "Read only?",
                "settings": {"seat_sourcing": "fresh_all"},
                "seats": [{"role": "moderator"}, {}, {}],
            },
        )
        assert no_edit.status_code == 403

        # fresh_others refuses existing session_id on member.
        bad_fresh = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Invalid fresh_others?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": idle_s.id},
                    {"letter": "C"},
                ],
            },
        )
        assert bad_fresh.status_code == 400

        # fresh_all refuses passing starter as seat.
        bad_fresh_all = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Invalid fresh_all?",
                "settings": {"seat_sourcing": "fresh_all"},
                "seats": [
                    {"letter": "A", "session_id": starter.id, "role": "moderator"},
                    {"letter": "B"},
                    {"letter": "C"},
                ],
            },
        )
        assert bad_fresh_all.status_code == 400

        # Rollback check: failing seat create leaves no child session or active starter behind.
        bad_create_rollback = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Rollback check",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "create": {"agent": agent_id}},
                    {"letter": "C", "create": {"agent": "missing-agent-id"}},
                ],
            },
        )
        assert bad_create_rollback.status_code == 404
        assert conv_store.list_child_conversation_ids_by_parent([starter.id])[starter.id] == []
        assert app.state.discussion_store.get_active_discussion_by_starter(starter.id) is None

        # Cancellation mid-seat-creation rolls back created seats, files, and SETUP row.
        assert app.state.file_store is not None
        orig_session_create = app.state.session_create
        create_calls = 0
        rolled_file_ids: list[str] = []

        async def _cancel_on_second(*args: Any, **kwargs: Any) -> Any:
            nonlocal create_calls
            create_calls += 1
            if create_calls == 2:
                raise asyncio.CancelledError()
            created = await orig_session_create(*args, **kwargs)
            stored = app.state.file_store.create("rolled.txt", 3, session_id=created.id)
            rolled_file_ids.append(stored.id)
            return created

        from starlette.requests import Request

        from omnigent.server.discussions.seats import (
            SeatCreateSpec,
            SeatRequestInput,
            create_discussion_with_seats,
        )
        from omnigent.server.discussions.types import DiscussionSettings

        fake_req = Request(
            {
                "type": "http",
                "app": app,
                "headers": [(b"x-test-user", b"alice")],
                "method": "POST",
                "path": "/v1/discussions",
                "query_string": b"",
                "scheme": "http",
                "server": ("test", 80),
            }
        )
        starter_row = conv_store.get_conversation(starter.id)
        assert starter_row is not None
        app.state.session_create = _cancel_on_second
        try:
            with pytest.raises(asyncio.CancelledError):
                await create_discussion_with_seats(
                    request=fake_req,
                    starting_session_id=starter.id,
                    starter_conv=starter_row,
                    starter_owner="alice",
                    user_id="alice",
                    question="Cancel check",
                    settings=DiscussionSettings(seat_sourcing="fresh_others"),
                    seat_inputs=[
                        SeatRequestInput(letter="A", role="moderator"),
                        SeatRequestInput(letter="B", create=SeatCreateSpec(agent_id=agent_id)),
                        SeatRequestInput(letter="C", create=SeatCreateSpec(agent_id=agent_id)),
                    ],
                    discussion_store=app.state.discussion_store,
                    conversation_store=conv_store,
                    permission_store=perm_store,
                    now_ms=app.state.discussion_coordinator._clock_ms(),
                )
        finally:
            app.state.session_create = orig_session_create
        assert conv_store.list_child_conversation_ids_by_parent([starter.id])[starter.id] == []
        assert app.state.discussion_store.get_active_discussion_by_starter(starter.id) is None
        assert len(rolled_file_ids) == 1
        assert app.state.file_store.get(rolled_file_ids[0]) is None

        # Active deletion claim on starter refuses concurrent discussion open (409).
        import time

        assert (
            conv_store.claim_conversation_deletion(
                starter.id, "claim-1", claimed_at=int(time.time()), stale_before=0
            )
            == "claimed"
        )
        try:
            while_deleting = await client.post(
                "/v1/discussions",
                headers=headers_alice,
                json={
                    "starting_session_id": starter.id,
                    "question": "While deleting?",
                    "settings": {"seat_sourcing": "fresh_all"},
                    "seats": [{"role": "moderator"}, {}, {}],
                },
            )
            assert while_deleting.status_code == 409
        finally:
            conv_store.release_conversation_deletion(starter.id, "claim-1")

        # Starter default (D1): idle candidate reused, busy candidate replaced with created seat,
        # explicit on-the-spot create honoured.
        ok_starter = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter.id,
                "question": "Starter mode",
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": idle_s.id, "auto_source": True},
                    {"letter": "C", "session_id": busy_s.id, "auto_source": True},
                    {"letter": "D", "create": {"agent": agent_id, "title": "On-spot D"}},
                ],
            },
        )
        assert ok_starter.status_code == 200, ok_starter.text
        rec = ok_starter.json()
        by_letter = {s["letter"]: s for s in rec["seats"]}
        assert by_letter["A"]["origin"] == "reused"
        assert by_letter["A"]["session_id"] == starter.id
        assert by_letter["B"]["origin"] == "reused"
        assert by_letter["B"]["session_id"] == idle_s.id
        assert by_letter["C"]["origin"] == "created"
        assert by_letter["C"]["session_id"] not in (None, busy_s.id)
        assert by_letter["D"]["origin"] == "created"
        created_c = conv_store.get_conversation(by_letter["C"]["session_id"])
        created_d = conv_store.get_conversation(by_letter["D"]["session_id"])
        assert created_c is not None and created_c.parent_conversation_id == starter.id
        assert created_c.labels[DISCUSSION_SEAT_LABEL_KEY] == rec["id"]
        assert created_d is not None and created_d.title == "On-spot D"
        assert created_d.labels[DISCUSSION_SEAT_LABEL_KEY] == rec["id"]

        # End discussion so we can verify fresh_all.
        end_resp = await client.post(
            f"/v1/discussions/{rec['id']}/actions",
            headers=headers_alice,
            json={"action": "end"},
        )
        assert end_resp.status_code == 200

        # fresh_all: all seats created (incl. moderator); starter is not a seat & has no focus.
        starter2 = conv_store.create_conversation(agent_id=agent_id, title="starter-2")
        perm_store.grant("alice", starter2.id, LEVEL_OWNER)
        ok_fresh_all = await client.post(
            "/v1/discussions",
            headers=headers_alice,
            json={
                "starting_session_id": starter2.id,
                "question": "Fresh all",
                "settings": {"seat_sourcing": "fresh_all"},
                "seats": [
                    {"role": "moderator"},
                    {},
                    {},
                ],
            },
        )
        assert ok_fresh_all.status_code == 200, ok_fresh_all.text
        fresh_rec = ok_fresh_all.json()
        assert [s["letter"] for s in fresh_rec["seats"]] == ["A", "B", "C"]
        for s in fresh_rec["seats"]:
            assert s["origin"] == "created"
            assert s["session_id"] != starter2.id
            assert s["focus_required"] is False
        assert app.state.discussion_store.get_release_obligation(starter2.id) is None


async def test_s2_child_cap_exemption_and_open_rate_preserved(tmp_path: Path) -> None:
    """Created seats pass child_cap; ordinary cap & agent open-rate stay enforced."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    perm_store: SqlAlchemyPermissionStore = app.state.permission_store
    prefs: SqlAlchemyUserPreferencesStore = app.state.user_preferences_store

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client)
        starter_id = agent["_session_id"]
        perm_store.ensure_user(RESERVED_USER_LOCAL)
        perm_store.grant(RESERVED_USER_LOCAL, starter_id, LEVEL_OWNER)
        conv_store.set_labels(starter_id, {CHILD_CAP_LABEL_KEY: "1"})
        # Fill the child cap with 1 ordinary child.
        r1 = await client.post(
            "/v1/sessions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
            json={
                "agent_id": agent["id"],
                "parent_session_id": starter_id,
                "reasoning_effort": "high",
            },
        )
        assert r1.status_code == 201, r1.text
        assert conv_store.count_counted_children(starter_id) == 1

        # Ordinary child create is refused at cap.
        r_refused = await client.post(
            "/v1/sessions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
            json={
                "agent_id": agent["id"],
                "parent_session_id": starter_id,
                "reasoning_effort": "high",
            },
        )
        assert r_refused.status_code == 409
        assert r_refused.json()["detail"]["code"] == "child_cap"

        # Discussion fresh_others creates 2 member seats despite child cap being full!
        disc_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_id,
                "question": "Bypass child cap?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B"},
                    {"letter": "C"},
                ],
            },
        )
        assert disc_resp.status_code == 200, disc_resp.text
        assert conv_store.count_counted_children(starter_id) == 1

        # Ordinary child create is STILL refused at cap.
        r_still_refused = await client.post(
            "/v1/sessions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
            json={
                "agent_id": agent["id"],
                "parent_session_id": starter_id,
                "reasoning_effort": "high",
            },
        )
        assert r_still_refused.status_code == 409

        # Agent-started discussion still pays open-rate (429 when 2nd seat exceeds 1/window).
        from omnigent.server.session_open_rate import _OPEN_TIMESTAMPS

        starter_rate = conv_store.create_conversation(agent_id=agent["id"], title="starter-rate")
        perm_store.grant(RESERVED_USER_LOCAL, starter_rate.id, LEVEL_OWNER)
        prefs.patch_namespace(RESERVED_USER_LOCAL, "session_collab", {"openRateCount": 1})
        # Reset open-rate bucket so the first created seat spends 1/1 and the second hits 429.
        _OPEN_TIMESTAMPS.pop(RESERVED_USER_LOCAL, None)
        agent_disc = await client.post(
            "/v1/discussions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
            json={
                "starting_session_id": starter_rate.id,
                "question": "Open rate?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "create": {"reasoning_effort": "high"}},
                    {"letter": "C", "create": {"reasoning_effort": "high"}},
                ],
            },
        )
        assert agent_disc.status_code == 429, agent_disc.text
        children_by_parent = conv_store.list_child_conversation_ids_by_parent([starter_rate.id])
        assert children_by_parent[starter_rate.id] == []


async def test_s2_session_choice_exemption_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seat enters full pool without slot marker; paused pool & agent block still refuse."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    prefs: SqlAlchemyUserPreferencesStore = app.state.user_preferences_store
    projects: SqlAlchemyProjectStore = app.state.project_store
    host_store: HostStore = app.state.host_store
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent0 = await create_test_agent(client, name="choice-seat-0")
        agent1 = await create_test_agent(client, name="choice-seat-1")
        perm_store: SqlAlchemyPermissionStore = app.state.permission_store
        perm_store.ensure_user(RESERVED_USER_LOCAL)
        starter_conv = conv_store.create_conversation(
            agent_id=agent0["id"],
            host_id=HOST,
            workspace="/opt/work/project",
            title="choice-starter",
        )
        perm_store.grant(RESERVED_USER_LOCAL, starter_conv.id, LEVEL_OWNER)
        starter_id = starter_conv.id
        host_store.upsert_on_connect(HOST, "sample-host", RESERVED_USER_LOCAL)

        # Configure Session Choice with pool-0 (maxRunning=1), then fill the 1 slot cleanly.

        settings = {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "presets": [
                {
                    "id": "p0",
                    "name": "Choice 0",
                    "links": [
                        {
                            "agent": agent0["id"],
                            "model": "test-model",
                            "meter": "pool-0",
                            "effort": "high",
                        }
                    ],
                }
            ],
            "hosts": {
                HOST: {
                    "work": [
                        [
                            {
                                "preset": "p0",
                                "links": [
                                    {
                                        "agent": agent0["id"],
                                        "model": "test-model",
                                        "meter": "pool-0",
                                        "effort": "high",
                                    }
                                ],
                                "weight": 1,
                            }
                        ]
                    ]
                }
            },
            "limits": {"pool-0": {"maxRunning": 1}},
        }
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            settings,
            prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )

        # First normal Session Choice create takes the only slot in pool-0 (maxRunning=1).
        first_norm = await client.post(
            "/v1/sessions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT, "X-Omnigent-Session-Choice": "1"},
            json={"parent_session_id": starter_id, "work_type": "work"},
        )
        assert first_norm.status_code == 201, first_norm.text
        assert first_norm.json()["labels"].get(SLOT_LABEL, "").startswith("admitted@")

        # Second normal Session Choice create is held/queued because pool-0 is full.
        norm_create = await client.post(
            "/v1/sessions",
            headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT, "X-Omnigent-Session-Choice": "1"},
            json={"parent_session_id": starter_id, "work_type": "work"},
        )
        assert norm_create.status_code == 201
        assert norm_create.json()["labels"].get(SLOT_LABEL, "").startswith("queued@")

        # Discussion seat enters the full pool with NO SLOT_LABEL and holds_slot == False!
        disc_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_id,
                "question": "Full pool seat?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "create": {"work_type": "work"}},
                    {"letter": "C", "create": {"work_type": "work"}},
                ],
            },
        )
        assert disc_resp.status_code == 200, disc_resp.text
        disc = disc_resp.json()
        seat_b_id = next(s["session_id"] for s in disc["seats"] if s["letter"] == "B")
        seat_b_conv = conv_store.get_conversation(seat_b_id)
        assert seat_b_conv is not None
        assert SLOT_LABEL not in seat_b_conv.labels
        assert holds_slot(seat_b_conv, 9999999999.0) is False

        coord: DiscussionCoordinator = app.state.discussion_coordinator
        disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
        await coord.end(disc["id"])
        disc_row = disc_store.get_discussion(disc["id"])
        if disc_row is not None and disc_row.status != DiscussionStatus.ADJOURNED:
            gen = disc_store.claim_or_renew_lease(
                disc["id"], owner="test", ttl_s=60, now_ms=coord._clock_ms(), force=True
            )
            assert gen is not None
            await coord._finalize_auto_closing(
                disc_row, disc_store.list_seats(disc["id"]), gen=gen, now_ms=coord._clock_ms()
            )

        # Turned-off pool (maxRunning=0) still refuses seat creation on a fresh starter.
        starter_paused = conv_store.create_conversation(
            agent_id=agent0["id"],
            host_id=HOST,
            workspace="/opt/work/project",
            title="choice-paused-starter",
        )
        perm_store.grant(RESERVED_USER_LOCAL, starter_paused.id, LEVEL_OWNER)
        paused_settings = dict(settings)
        paused_settings["limits"] = {"pool-0": {"maxRunning": 0}}
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            paused_settings,
            prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
        paused_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_paused.id,
                "question": "Paused pool?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "create": {"agent_id": agent0["id"], "work_type": "work"}},
                    {"letter": "C", "create": {"agent_id": agent0["id"], "work_type": "work"}},
                ],
            },
        )
        assert paused_resp.status_code == 409, paused_resp.text
        assert paused_resp.json()["detail"].get("code") == "agent_paused"

        # Restore pool-0, add a project agent block -> assert_agent_allowed still refuses!
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            settings,
            prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
        starter_blocked = conv_store.create_conversation(
            agent_id=agent0["id"],
            host_id=HOST,
            workspace="/opt/work/project",
            title="choice-blocked-starter",
        )
        perm_store.grant(RESERVED_USER_LOCAL, starter_blocked.id, LEVEL_OWNER)
        proj = projects.create(
            "a" * 32,
            "Blocked Project",
            RESERVED_USER_LOCAL,
            config={"blocked_agents": {HOST: [agent1["id"]]}},
        )
        conv_store.set_conversation_project(starter_blocked.id, proj.id)
        blocked_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_blocked.id,
                "question": "Blocked agent?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "create": {"agent_id": agent1["id"], "work_type": "work"}},
                    {"letter": "C", "create": {"agent_id": agent0["id"], "work_type": "work"}},
                ],
            },
        )
        assert blocked_resp.status_code == 409, blocked_resp.text
        assert "blocked" in blocked_resp.text.lower()


async def test_s2_host_load_hold_ui_started_release_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UI-started seats obey decide_hold(discussion_seat=True), release, and timeout."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    host_store: HostStore = app.state.host_store
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    class _FakeStatusHub:
        def __init__(self, level: str = "new_session_hold") -> None:
            self.level = level

        def queue_enabled(self, workspace: int) -> bool:
            del workspace
            return True

        def host_load(self, workspace: int, host_id: str) -> dict[str, Any]:
            del workspace, host_id
            return {
                "level": self.level,
                "load_per_core": 2.0,
                "lines": {"heavy": 1.0, "new_session": 1.5},
            }

    hub = _FakeStatusHub("new_session_hold")
    app.state.system_status = hub

    # Direct decide_hold check for UI request (no agent origin header).
    ui_req = SimpleNamespace(app=app, headers=Headers())
    assert await decide_hold(ui_req, "p1", HOST, conv_store, discussion_seat=False) is None
    assert await decide_hold(ui_req, "p1", HOST, conv_store, discussion_seat=True) is not None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client)
        perm_store: SqlAlchemyPermissionStore = app.state.permission_store
        perm_store.ensure_user(RESERVED_USER_LOCAL)
        starter_conv = conv_store.create_conversation(
            agent_id=agent["id"],
            host_id=HOST,
            workspace="/opt/work/project",
            title="hold-starter",
        )
        perm_store.grant(RESERVED_USER_LOCAL, starter_conv.id, LEVEL_OWNER)
        starter_id = starter_conv.id
        host_store.upsert_on_connect(HOST, "sample-host", RESERVED_USER_LOCAL)

        # UI-started discussion creates seats under host-load hold.
        disc_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_id,
                "question": "Host load held?",
                "settings": {"seat_sourcing": "fresh_others", "seat_ready_timeout_s": 10},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B"},
                    {"letter": "C"},
                ],
            },
        )
        assert disc_resp.status_code == 200, disc_resp.text
        rec = disc_resp.json()
        assert rec["status"] == "starting"
        seat_b = next(s for s in rec["seats"] if s["letter"] == "B")
        assert seat_b["state"] == "held"
        b_conv = conv_store.get_conversation(seat_b["session_id"])
        assert b_conv is not None
        assert not start_allowed(b_conv)
        assert SLOT_LABEL not in b_conv.labels
        assert b_conv.labels[HOST_LOAD_LABEL] == f"queued@{HOST}"

        # Release via HostLoadQueue without a slot marker -> coordinator promotes HELD -> RUNNING.
        queue = HostLoadQueue(conv_store)
        queue._start = AsyncMock(return_value=None)  # type: ignore[method-assign]
        hub.level = "normal"
        for s in rec["seats"]:
            if s["origin"] == "created":
                assert await queue.release(app, s["session_id"], HOST) is True
                rel_conv = conv_store.get_conversation(s["session_id"])
                assert rel_conv is not None and start_allowed(rel_conv)

        coord: DiscussionCoordinator = app.state.discussion_coordinator
        ticked = await coord.tick_discussion(rec["id"])
        assert ticked is not None
        assert ticked.status == DiscussionStatus.RUNNING
        seats_after = app.state.discussion_store.list_seats(rec["id"])
        assert all(s.state == SeatState.READY for s in seats_after)
        await coord.end(rec["id"])

        # Timeout case: fresh_all with held moderator -> timeout adjourns seats_unavailable
        # and archives created seats.
        hub.level = "new_session_hold"
        fake_clock_ms = 1_000_000
        coord._clock_ms = lambda: fake_clock_ms
        starter2 = conv_store.create_conversation(
            agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project"
        )
        timeout_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter2.id,
                "question": "Ready timeout?",
                "settings": {"seat_sourcing": "fresh_all", "seat_ready_timeout_s": 5},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B"},
                    {"letter": "C"},
                ],
            },
        )
        assert timeout_resp.status_code == 200, timeout_resp.text
        t_rec = timeout_resp.json()
        assert t_rec["status"] == "starting"
        fake_clock_ms += 6_000
        adj = await coord.tick_discussion(t_rec["id"])
        assert adj is not None
        assert adj.status == DiscussionStatus.ADJOURNED
        assert adj.stop_reason == "seats_unavailable"
        for s in t_rec["seats"]:
            sc = conv_store.get_conversation(s["session_id"])
            assert sc is not None and sc.archived is True


async def test_s2_archive_at_adjourn_and_active_starter_archive_delete_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Created seats archive at adjourn; starter archive/delete fences cleanly."""
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
    coord: DiscussionCoordinator = app.state.discussion_coordinator
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client)
        perm_store: SqlAlchemyPermissionStore = app.state.permission_store
        perm_store.ensure_user(RESERVED_USER_LOCAL)
        starter_id = agent["_session_id"]
        perm_store.grant(RESERVED_USER_LOCAL, starter_id, LEVEL_OWNER)
        reused_b = conv_store.create_conversation(agent_id=agent["id"], title="reused-b")
        perm_store.grant(RESERVED_USER_LOCAL, reused_b.id, LEVEL_OWNER)

        # 1. Normal adjourn archives created seats, leaves reused unarchived;
        #    later starter archive + unarchive keeps created seats archived.
        d1_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_id,
                "question": "Archive at adjourn",
                "settings": {"seat_sourcing": "starter"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": reused_b.id},
                    {"letter": "C"},
                ],
            },
        )
        assert d1_resp.status_code == 200, d1_resp.text
        d1 = d1_resp.json()
        seat_c_id = next(s["session_id"] for s in d1["seats"] if s["letter"] == "C")
        await coord.tick_discussion(d1["id"])
        # Adjourn cleanly via _finalize_auto_closing / end
        await coord.end(d1["id"])
        await coord.tick_discussion(d1["id"])
        # Force second attempt fail -> _finalize_auto_closing
        disc_row = disc_store.get_discussion(d1["id"])
        assert disc_row is not None
        if disc_row.status != DiscussionStatus.ADJOURNED:
            gen = disc_store.claim_or_renew_lease(
                d1["id"], owner="test", ttl_s=60, now_ms=coord._clock_ms(), force=True
            )
            assert gen is not None
            await coord._finalize_auto_closing(
                disc_row,
                disc_store.list_seats(d1["id"]),
                gen=gen,
                now_ms=coord._clock_ms(),
            )
        assert conv_store.get_conversation(seat_c_id).archived is True
        assert conv_store.get_conversation(reused_b.id).archived is False

        # Archive then unarchive starter: created seat C stays archived!
        arch_starter = await client.patch(f"/v1/sessions/{starter_id}", json={"archived": True})
        assert arch_starter.status_code == 200
        unarch_starter = await client.patch(f"/v1/sessions/{starter_id}", json={"archived": False})
        assert unarch_starter.status_code == 200
        assert conv_store.get_conversation(seat_c_id).archived is True

        # 2. Active starter archive ends discussion with starter_archived & archives seats.
        starter2 = conv_store.create_conversation(
            agent_id=agent["id"], title="starter-active-arch"
        )
        reused2 = conv_store.create_conversation(agent_id=agent["id"], title="reused-2")
        perm_store.grant(RESERVED_USER_LOCAL, starter2.id, LEVEL_OWNER)
        perm_store.grant(RESERVED_USER_LOCAL, reused2.id, LEVEL_OWNER)
        d2_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter2.id,
                "question": "Archive while active",
                "settings": {"seat_sourcing": "starter"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": reused2.id},
                    {"letter": "C"},
                ],
            },
        )
        assert d2_resp.status_code == 200, d2_resp.text
        d2 = d2_resp.json()
        c2_id = next(s["session_id"] for s in d2["seats"] if s["letter"] == "C")
        await coord.tick_discussion(d2["id"])

        arch2 = await client.patch(f"/v1/sessions/{starter2.id}", json={"archived": True})
        assert arch2.status_code == 200, arch2.text
        d2_after = disc_store.get_discussion(d2["id"])
        assert d2_after is not None
        assert d2_after.status == DiscussionStatus.ADJOURNED
        assert d2_after.stop_reason == "starter_archived"
        assert d2_after.auto_assembled is True
        assert disc_store.get_active_discussion_by_starter(starter2.id) is None
        assert conv_store.get_conversation(c2_id).archived is True

        # 3. Active starter delete ends discussion, checks fences, and purges rows+blobs.
        starter3 = conv_store.create_conversation(agent_id=agent["id"], title="starter-active-del")
        reused3 = conv_store.create_conversation(agent_id=agent["id"], title="reused-3")
        perm_store.grant(RESERVED_USER_LOCAL, starter3.id, LEVEL_OWNER)
        perm_store.grant(RESERVED_USER_LOCAL, reused3.id, LEVEL_OWNER)
        d3_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter3.id,
                "question": "Delete while active",
                "settings": {"seat_sourcing": "starter"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": reused3.id},
                    {"letter": "C"},
                ],
            },
        )
        assert d3_resp.status_code == 200, d3_resp.text
        d3 = d3_resp.json()
        c3_id = next(s["session_id"] for s in d3["seats"] if s["letter"] == "C")
        await coord.tick_discussion(d3["id"])

        # Add an evidence artifact to verify blob cleanup on starter delete.
        conv_store.append(
            reused3.id,
            [
                NewConversationItem(
                    id="it_ev_1",
                    type="message",
                    status="completed",
                    data={"role": "user", "content": [{"type": "input_text", "text": "ev"}]},
                    response_id="resp_1",
                )
            ],
        )
        ev = disc_store.save_evidence(
            discussion_id=d3["id"],
            starting_session_id=starter3.id,
            source_session_id=reused3.id,
            kind="search",
            title="Search",
            excerpt="ex",
            full_text_bytes=b"hello evidence",
            redacted=False,
            source="tool",
            host="local",
            by_seat="B",
            round_num=1,
            source_item_id="it_ev_1",
            source_response_id="resp_1",
            now_ms=coord._clock_ms(),
        )
        ev_key = ev.full_artifact_key
        assert app.state.artifact_store.exists(ev_key) is True

        # Deleting foreign active seat (reused3) while active is refused (409).
        del_foreign = await client.delete(f"/v1/sessions/{reused3.id}")
        assert del_foreign.status_code == 409

        # Enqueue a held input on reused3 -> starter3 delete stays fenced (409) until open.
        disc_store.enqueue_held_input(
            session_id=reused3.id,
            discussion_id=d3["id"],
            input_id=uuid.uuid4().hex,
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id=None,
            event_type="message",
            payload_bytes=b"{}",
            producer_context={},
            cancel_generation=None,
            now_ms=coord._clock_ms(),
        )
        del_fenced = await client.delete(f"/v1/sessions/{starter3.id}")
        assert del_fenced.status_code == 409
        # Discussion adjourned + fenced + created seat archived until obligations open.
        d3_fenced = disc_store.get_discussion(d3["id"])
        assert d3_fenced is not None
        assert d3_fenced.status == DiscussionStatus.ADJOURNED
        assert d3_fenced.stop_reason == "starter_deleted"
        assert d3_fenced.delete_fenced_at is not None
        assert conv_store.get_conversation(c3_id).archived is True

        # Settle held input & open reused3 obligation -> starter3 delete succeeds and purges blobs!
        from omnigent.server.discussions.types import HeldReplayState

        ob = disc_store.get_release_obligation(reused3.id)
        assert ob is not None
        draining = disc_store.transition_obligation_draining(
            reused3.id, discussion_id=d3["id"], now_ms=coord._clock_ms()
        )
        assert draining is not None
        attempt_id = uuid.uuid4().hex
        row = disc_store.claim_next_held_input(
            reused3.id,
            attempt_id=attempt_id,
            expected_fence_generation=draining.fence_generation,
            now_ms=coord._clock_ms(),
        )
        assert row is not None
        assert (
            disc_store.settle_held_input(
                reused3.id,
                seq=row.seq,
                attempt_id=attempt_id,
                new_state=HeldReplayState.DELIVERED,
                advance_cursor=True,
                now_ms=coord._clock_ms(),
                expected_fence_generation=draining.fence_generation,
            )
            is True
        )
        assert (
            disc_store.atomic_open_obligation_if_empty(
                reused3.id,
                expected_fence_generation=draining.fence_generation,
                now_ms=coord._clock_ms(),
            )
            is True
        )

        del_ok = await client.delete(f"/v1/sessions/{starter3.id}")
        assert del_ok.status_code == 200, del_ok.text
        assert conv_store.get_conversation(starter3.id) is None
        assert conv_store.get_conversation(c3_id) is None
        assert disc_store.get_discussion(d3["id"]) is None
        assert app.state.artifact_store.exists(ev_key) is False


async def test_s2_split_db_delete_claim_and_concurrent_fence_adjourn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Split-DB claim checks hit AP DB, and concurrent active fence-misses adjourn cleanly."""
    om_uri = f"sqlite:///{tmp_path / 'omnigent.db'}"
    ap_uri = f"sqlite:///{tmp_path / 'ap.db'}"
    app = _build_s2_app(tmp_path, om_uri, conv_db_uri=ap_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    perm_store: SqlAlchemyPermissionStore = app.state.permission_store
    disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
    coord: DiscussionCoordinator = app.state.discussion_coordinator
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client, name="split-db-agent")
        perm_store.ensure_user(RESERVED_USER_LOCAL)
        starter = conv_store.create_conversation(agent_id=agent["id"], title="split-starter")
        perm_store.grant(RESERVED_USER_LOCAL, starter.id, LEVEL_OWNER)

        import time

        assert (
            conv_store.claim_conversation_deletion(
                starter.id, "split-claim", claimed_at=int(time.time()), stale_before=0
            )
            == "claimed"
        )
        try:
            refused = await client.post(
                "/v1/discussions",
                json={
                    "starting_session_id": starter.id,
                    "question": "Split DB claim?",
                    "settings": {"seat_sourcing": "fresh_all"},
                    "seats": [{"role": "moderator"}, {}, {}],
                },
            )
            assert refused.status_code == 409
        finally:
            conv_store.release_conversation_deletion(starter.id, "split-claim")

        # Concurrent active race: simulate active starter missed by initial active scan
        # so fence_discussions_for_starters returns it in still_active.
        raced_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter.id,
                "question": "Raced active?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [{"letter": "A", "role": "moderator"}, {"letter": "B"}, {"letter": "C"}],
            },
        )
        assert raced_resp.status_code == 200, raced_resp.text
        raced = raced_resp.json()
        seat_b_id = next(s["session_id"] for s in raced["seats"] if s["letter"] == "B")
        monkeypatch.setattr(disc_store, "list_active_starters_for_sessions", lambda _sids: [])
        await coord.prepare_starter_delete([starter.id])

        raced_row = disc_store.get_discussion(raced["id"])
        assert raced_row is not None
        assert raced_row.status == DiscussionStatus.ADJOURNED
        assert raced_row.stop_reason == "starter_deleted"
        assert raced_row.delete_fenced_at is not None
        assert disc_store.get_active_discussion_by_starter(starter.id) is None
        assert conv_store.get_conversation(seat_b_id).archived is True


async def test_s2_setup_rollback_drains_held_reused_seat_and_setup_barrier_revalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed SETUP drains held inputs; reused seats revalidate barriers in SETUP."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.discussions.focus import hold_event_for_discussion
    from omnigent.server.discussions.types import FocusState
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    app = _build_s2_app(tmp_path, db_uri, with_permissions=True)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    perm_store: SqlAlchemyPermissionStore = app.state.permission_store
    disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
    focus_mgr = app.state.discussion_focus_manager
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    replayed: list[str] = []

    async def _fake_post_event(
        request: Any, session_id: str, body: Any, **kwargs: Any
    ) -> dict[str, Any]:
        del request, kwargs
        replayed.append(f"{session_id}:{body.data['content'][0]['text']}")
        return {"queued": True, "forwarded": True, "item_id": uuid.uuid4().hex}

    app.state.discussion_post_event_impl = _fake_post_event

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client, name="setup-race-agent")
        perm_store.ensure_user(RESERVED_USER_LOCAL)

        # 1. Mixed setup fails mid-way after reused moderator held an incoming message.
        starter_fail = conv_store.create_conversation(agent_id=agent["id"], title="fail-starter")
        perm_store.grant(RESERVED_USER_LOCAL, starter_fail.id, LEVEL_OWNER)
        orig_create = app.state.session_create
        calls = {"count": 0}

        async def _fail_second_create(req: Any, uid: Any, body: Any, **kw: Any) -> Any:
            calls["count"] += 1
            if calls["count"] == 1:
                ob = disc_store.get_release_obligation(starter_fail.id)
                assert ob is not None and ob.focus_state == FocusState.ACTIVE
                hold_event_for_discussion(
                    discussion_store=disc_store,
                    session_id=starter_fail.id,
                    obligation=ob,
                    body=SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "held-during-setup"}],
                        },
                    ),
                    acting_user_id=RESERVED_USER_LOCAL,
                    now_ms=1_000,
                )
                return await orig_create(req, uid, body, **kw)
            raise OmnigentError("second seat failed", code=ErrorCode.INTERNAL_ERROR)

        app.state.session_create = _fail_second_create
        fail_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_fail.id,
                "question": "Hold then abort setup?",
                "settings": {"seat_sourcing": "fresh_others"},
                "seats": [{"letter": "A", "role": "moderator"}, {"letter": "B"}, {"letter": "C"}],
            },
        )
        assert fail_resp.status_code == 500
        ob_after = disc_store.get_release_obligation(starter_fail.id)
        assert ob_after is not None
        assert ob_after.focus_state == FocusState.DRAINING
        await focus_mgr.run_once()
        assert replayed == [f"{starter_fail.id}:held-during-setup"]
        assert disc_store.get_release_obligation(starter_fail.id).focus_state == FocusState.OPEN

        # A new prefocus barrier during SETUP demotes the reused READY seat to JOINING.
        app.state.session_create = orig_create
        starter_demote = conv_store.create_conversation(
            agent_id=agent["id"], title="demote-starter"
        )
        reused_member = conv_store.create_conversation(agent_id=agent["id"], title="reused-member")
        for sid in (starter_demote.id, reused_member.id):
            perm_store.grant(RESERVED_USER_LOCAL, sid, LEVEL_OWNER)

        seen_status_during_create: list[DiscussionStatus] = []

        async def _inject_barrier_during_create(req: Any, uid: Any, body: Any, **kw: Any) -> Any:
            did = kw.get("discussion_seat_id")
            if did:
                row = disc_store.get_discussion(did)
                if row is not None:
                    seen_status_during_create.append(row.status)
            conv_store.set_labels(reused_member.id, {HOST_LOAD_LABEL: "queued@host-1"})
            return await orig_create(req, uid, body, **kw)

        app.state.session_create = _inject_barrier_during_create
        ok_resp = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": starter_demote.id,
                "question": "Demote reused on barrier?",
                "settings": {"seat_sourcing": "starter"},
                "seats": [
                    {"letter": "A", "role": "moderator"},
                    {"letter": "B", "session_id": reused_member.id},
                    {"letter": "C"},
                ],
            },
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert seen_status_during_create == [DiscussionStatus.SETUP]
        payload = ok_resp.json()
        assert payload["status"] == "starting"
        seat_b = next(s for s in payload["seats"] if s["letter"] == "B")
        assert seat_b["state"] == "joining"

        # 3. Conflict on PATCH archived=True must not adjourn the starter's active discussion.
        starter_snap = conv_store.get_conversation(starter_demote.id)
        assert starter_snap is not None
        orig_update = conv_store.update_conversation_with_changes

        def _stale_archive_conflict(sid: str, *args: Any, **kwargs: Any) -> Any:
            if sid == starter_demote.id and kwargs.get("archived") is True:
                kwargs = {**kwargs, "expect_revision": starter_snap.archive_revision + 99}
            return orig_update(sid, *args, **kwargs)

        monkeypatch.setattr(
            conv_store, "update_conversation_with_changes", _stale_archive_conflict
        )
        conflict_patch = await client.patch(
            f"/v1/sessions/{starter_demote.id}",
            json={"archived": True},
        )
        assert conflict_patch.status_code == 409
        still_active = disc_store.get_discussion(payload["id"])
        assert still_active is not None
        assert still_active.status != DiscussionStatus.ADJOURNED
