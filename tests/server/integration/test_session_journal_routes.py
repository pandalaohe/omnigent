"""HTTP tests for ``/v1/sessions/{id}/journal``: appending, paging and access."""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlSessionJournalEntry
from omnigent.entities import MessageData, NewConversationItem
from omnigent.entities.workflow_questions import workflow_answer_input_id, workflow_elicitation_id
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.stores import session_journal_store
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.debug_log_helpers import capture_debug_rows
from tests.server.conftest import ControllableMockClient
from tests.server.integration.test_scheduled_tasks_routes import (
    _build_app,
    _headers,
    _make_user,
    _serve,
)

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
_RUNNER_TOKEN = "journal-test-runner"


@pytest.fixture()
def app(
    runtime_init: None, db_uri: str, tmp_path: Path, request: pytest.FixtureRequest
) -> FastAPI:
    app = _build_app(
        db_uri, tmp_path, workflows=True, local_single_user=getattr(request, "param", False)
    )
    for user in (ALICE, BOB, CAROL):
        _make_user(db_uri, user)
    return app


@pytest_asyncio.fixture()
async def client(
    app: FastAPI, mock_llm: ControllableMockClient, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    async with _serve(app, mock_llm, tmp_path) as client:
        yield client


def _session(
    db_uri: str,
    *,
    labels: dict[str, str] | None = None,
    title: str | None = None,
    owner: str = ALICE,
    parent_conversation_id: str | None = None,
    runner_token: str | None = _RUNNER_TOKEN,
) -> str:
    """A session *owner* owns, alice by default."""
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        title=title, parent_conversation_id=parent_conversation_id
    )
    SqlAlchemyPermissionStore(db_uri).grant(owner, session.id, 4)
    if labels:
        conversations.set_labels(session.id, labels)
    if runner_token is not None:
        conversations.set_runner_id(session.id, token_bound_runner_id(runner_token))
    return session.id


def _runner(session_id: str, user: str = ALICE) -> dict[str, str]:
    """Headers of a call the session's runner relays for its agent."""
    return {
        **_headers(user),
        ORCHESTRATION_SOURCE_HEADER: session_id,
        RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
    }


def _oversized_description() -> str:
    """CJK noise within the 2,000-character limit whose stored form is over 2,000 bytes."""
    noise = random.Random(0)
    return "".join(chr(noise.randrange(0x4E00, 0x9FFF)) for _ in range(2000))


def _write(kind: str, content: dict[str, object], key: str, **fields: object) -> dict[str, object]:
    return {"kind": kind, "content": content, "idempotency_key": key, **fields}


async def test_telemetry_reconstructs_workflow_usage_cohorts_without_retry_or_planning_counts(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [100]
    monkeypatch.setattr("omnigent.stores.session_journal_store.now_epoch", lambda: clock[0])
    steps = [{"id": "private-step", "name": "Private task", "goal": "Private instructions"}]
    saved = await client.post(
        "/v1/workflows",
        json={"name": "Private workflow", "description": "Private description", "steps": steps},
        headers=_headers(),
    )
    assert saved.status_code == 200, saved.text
    workflow_id = saved.json()["id"]
    task_id, run_id = uuid.uuid4().hex, uuid.uuid4().hex
    automation = _session(
        db_uri,
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id, SCHEDULED_TASK_RUN_LABEL_KEY: run_id},
    )
    worker = _session(db_uri, labels={CREATED_BY_SESSION_LABEL_KEY: automation})
    child = _session(db_uri, parent_conversation_id=worker)
    sessions = [
        (_session(db_uri), "interactive", "saved"),
        (_session(db_uri), "interactive", "ad_hoc"),
        (automation, "automation", "saved"),
        (worker, "automation", "ad_hoc"),
        (child, "automation", "saved"),
    ]
    proposal = _session(db_uri)
    plans = {}
    with capture_debug_rows("server") as rows:
        for session_id, _, kind in sessions:
            url = f"/v1/sessions/{session_id}/journal"
            body = _write("plan", {"name": "Private plan", "steps": steps}, "plan")
            if kind == "saved":
                body["workflow_id"] = workflow_id
            clock[0] = 100
            for _ in range(2):
                response = await client.post(url, json=body, headers=_runner(session_id))
                assert response.status_code == 200, response.text
            plans[session_id] = response.json()["id"]
            for status, elapsed in (("started", 5), ("done", 11)):
                clock[0] = 100 + elapsed
                body = _write("status", {"status": status, "text": "Private result"}, status)
                for _ in range(2):
                    response = await client.post(url, json=body, headers=_runner(session_id))
                    assert response.status_code == 200, response.text

        proposed = await client.post(
            f"/v1/sessions/{proposal}/journal",
            json=_write("plan", {"name": "Private proposal", "steps": steps}, "proposal"),
            headers=_runner(proposal),
        )
        assert proposed.status_code == 200, proposed.text
        # Saving an already-executed ad hoc plan only associates a new plan version.
        adhoc = sessions[1][0]
        associated = await client.post(
            f"/v1/sessions/{adhoc}/journal",
            json=_write(
                "plan", {"name": "Private plan", "steps": steps}, "save", workflow_id=workflow_id
            ),
            headers=_runner(adhoc),
        )
        assert associated.status_code == 200, associated.text

    events = [row for row in rows if (row["event_name"] or "").startswith("workflow_")]
    plan_events = [row for row in events if row["event_name"] == "workflow_plan_written"]
    status_events = [row for row in events if row["event_name"] == "workflow_step_status_written"]
    assert len(plan_events) == 7 and len(status_events) == 10
    assert len({row["attributes"]["journal_entry_id"] for row in events}) == len(events)
    assert "Private" not in str(events) and "private-step" not in str(events)

    # A dashboard gets only serialized rows, not access to the live stores.
    observed = {
        (
            row["session_id"],
            row["attributes"]["execution_source"],
            row["attributes"]["workflow_kind"],
        )
        for row in status_events
    }
    assert observed == set(sessions)
    assert Counter((source, kind) for _, source, kind in observed) == {
        ("interactive", "saved"): 1,
        ("interactive", "ad_hoc"): 1,
        ("automation", "saved"): 2,
        ("automation", "ad_hoc"): 1,
    }
    assert {row["user_id"] for row in status_events} == {ALICE}
    plan_keys = {
        row["attributes"]["plan_id"]: json.loads(row["attributes"]["step_keys"])
        for row in plan_events
    }
    for row in status_events:
        attrs = row["attributes"]
        assert attrs["plan_id"] == plans[row["session_id"]]
        assert attrs["step_key"] in plan_keys[attrs["plan_id"]]
        assert attrs["plan_elapsed_seconds"] == ("5" if attrs["status"] == "started" else "11")
        if attrs["execution_source"] == "automation":
            assert attrs["automation_session_id"] == automation and attrs["task_id"] == task_id
        if row["session_id"] == automation:
            assert attrs["scheduled_task_run_id"] == run_id
        else:
            # A worker must not be attributed to an ancestor's newer continued run.
            assert "scheduled_task_run_id" not in attrs
    association = plan_events[-1]["attributes"]
    assert association["plan_change"] == "association_changed"
    assert association["previous_plan_id"] == plans[adhoc]
    assert json.loads(association["previous_step_keys"]) == plan_keys[plans[adhoc]]
    assert json.loads(association["step_keys"]) != plan_keys[plans[adhoc]]

    # Plan-local keys retain their lineage when a step moves after a newly added step.
    with capture_debug_rows("server") as replanned_rows:
        replanned = await client.post(
            f"/v1/sessions/{adhoc}/journal",
            json=_write(
                "plan",
                {
                    "name": "Private plan",
                    "steps": [{"id": "new-step", "name": "New task"}, *steps],
                },
                "replan",
            ),
            headers=_runner(adhoc),
        )
        assert replanned.status_code == 200, replanned.text
        status = await client.post(
            f"/v1/sessions/{adhoc}/journal",
            json=_write(
                "status",
                {"status": "done", "text": "Private result"},
                "replanned-status",
                step="private-step",
            ),
            headers=_runner(adhoc),
        )
        assert status.status_code == 200, status.text
    replanned_event, status_event = [
        row["attributes"] for row in replanned_rows if row["event_name"].startswith("workflow_")
    ]
    assert json.loads(replanned_event["previous_step_keys"]) == [
        None,
        *json.loads(association["step_keys"]),
    ]
    assert status_event["step_key"] == json.loads(replanned_event["step_keys"])[1]
    assert "Private" not in str(replanned_rows) and "private-step" not in str(replanned_rows)


async def test_telemetry_records_failed_and_waiting_steps_but_not_rejected_writes(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    with capture_debug_rows("server") as rows:
        response = await client.post(
            url,
            json=_write(
                "plan", {"name": "Plan", "steps": [{"id": "check", "name": "Check"}]}, "p"
            ),
            headers=_runner(session_id),
        )
        assert response.status_code == 200, response.text
        for status in ("failed", "needs_input"):
            response = await client.post(
                url,
                json=_write("status", {"status": status, "text": "Private blocker"}, status),
                headers=_runner(session_id),
            )
            assert response.status_code == 200, response.text
        refused = await client.post(
            url,
            json=_write("status", {"status": "done", "text": "Finished"}, "foreign"),
            headers=_runner(session_id, BOB),
        )
        assert refused.status_code == 404
        invalid = await client.post(
            url, json=_write("status", {"status": "nope"}, "invalid"), headers=_runner(session_id)
        )
        assert invalid.status_code == 400
    statuses = [row for row in rows if row["event_name"] == "workflow_step_status_written"]
    assert [row["attributes"]["status"] for row in statuses] == ["failed", "needs_input"]


async def test_a_logging_failure_does_not_fail_a_committed_workflow_write(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import workflow_telemetry

    def unavailable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Logging sink unavailable")

    # Exercise a failed logging dependency while keeping the route and persistence real.
    monkeypatch.setattr(workflow_telemetry._logger, "info", unavailable)
    created = await client.post(
        "/v1/workflows",
        json={"name": "Workflow", "description": "Check the result"},
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    response = await client.post(
        url,
        json=_write("plan", {"name": "Plan", "steps": [{"id": "check", "name": "Check"}]}, "p"),
        headers=_runner(session_id),
    )
    assert response.status_code == 200, response.text
    page = await client.get(url, headers=_headers())
    assert [entry["id"] for entry in page.json()["data"]] == [response.json()["id"]]


async def test_plans_and_statuses_mark_the_chat_once_each(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    steps = [
        {"id": "deploy", "name": "Deploy the swap"},
        {"id": "verify", "name": "Verify routing", "depends_on": ["deploy"]},
    ]
    added = [*steps, {"id": "video", "name": "Record the video"}]
    for body in (
        _write("plan", {"name": "Ship the demo", "steps": steps}, "tool:1"),
        _write("status", {"status": "started"}, "tool:2", step="deploy"),
        _write("status", {"status": "done", "text": "Pod 1/1"}, "tool:3", step="deploy"),
        _write("note", {"body": "Notes get no visible marker"}, "tool:4"),
        # A retried status, the same plan again, then a replan that adds a task.
        _write("status", {"status": "done", "text": "Pod 1/1"}, "tool:3", step="deploy"),
        _write("plan", {"name": "Ship the demo", "steps": steps}, "tool:5"),
        _write("plan", {"name": "Ship the demo", "steps": added}, "tool:6"),
    ):
        resp = await client.post(url, json=body, headers=_runner(session_id))
        assert resp.status_code == 200, resp.text
    items = SqlAlchemyConversationStore(db_uri).list_items(session_id, limit=50).data
    markers = [
        item.data.resource
        for item in items
        if item.type == "resource_event" and item.data.event_type != "session.journal.checkpoint"
    ]
    checkpoints = [
        item
        for item in items
        if item.type == "resource_event" and item.data.event_type == "session.journal.checkpoint"
    ]
    assert len(checkpoints) == 2
    assert [(m.get("change") or m["status"], m["name"]) for m in markers] == [
        ("made", "Ship the demo"),
        ("started", "Deploy the swap"),
        ("done", "Deploy the swap"),
        ("updated", "Ship the demo"),
    ]
    assert markers[2]["text"] == "Pod 1/1" and markers[2]["native"] is False
    assert markers[3]["added"] == ["Record the video"] and markers[3]["removed"] == []
    statuses = (await client.get(url, params={"kind": "status"}, headers=_headers())).json()
    assert markers[2]["entry_id"] == statuses["data"][-1]["id"]


async def test_the_runner_appends_and_people_page_the_journal(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    plan = {
        "name": "Cut GET /orders p95 by 20%",
        "steps": [{"id": "baseline", "name": "Baseline"}, {"id": "goal", "name": "Goal"}],
    }
    written = []
    for body in (
        _write("plan", plan, "tool:1"),
        _write("status", {"status": "started"}, "tool:2", step="baseline"),
        _write("status", {"status": "done", "text": "p95 430 ms"}, "tool:3", step="baseline"),
        _write("note", {"body": "# Profile\nN+1 is the top cost"}, "tool:4", step="goal"),
    ):
        resp = await client.post(url, json=body, headers=_runner(session_id))
        assert resp.status_code == 200, resp.text
        written.append(resp.json())
    assert [entry["position"] for entry in written] == [0, 1, 2, 3]
    assert written[0]["content"]["version"] == 1
    assert written[0]["content"]["name"] == "Cut GET /orders p95 by 20%"
    assert written[0]["author"] == {"type": "agent"} and written[0]["step"] is None
    assert written[2]["content"] == {
        "status": "done",
        "text": "p95 430 ms",
        "graph_revision": written[0]["content"]["graph_revision"],
    }

    retried = await client.post(
        url, json=_write("note", {"body": "again"}, "tool:4"), headers=_runner(session_id)
    )
    assert retried.json() == written[3]

    newest = (
        await client.get(url, params={"order": "desc", "limit": 2}, headers=_headers())
    ).json()
    assert [entry["position"] for entry in newest["data"]] == [3, 2]
    assert (newest["first_id"], newest["last_id"], newest["has_more"]) == (
        written[3]["id"],
        written[2]["id"],
        True,
    )
    caught_up = await client.get(
        url, params={"order": "asc", "after": written[1]["id"]}, headers=_headers()
    )
    assert [entry["position"] for entry in caught_up.json()["data"]] == [2, 3]
    # Newest first after an entry, one entry: the one just before it, which places it.
    preceding = await client.get(
        url, params={"order": "desc", "after": written[2]["id"], "limit": 1}, headers=_headers()
    )
    assert [entry["position"] for entry in preceding.json()["data"]] == [1]
    current = await client.get(
        url, params={"kind": "plan", "order": "desc", "limit": 1}, headers=_headers()
    )
    assert current.json()["data"][0]["content"]["steps"][0]["id"] == "baseline"
    statuses = await client.get(
        url, params={"kind": "status", "step": "baseline"}, headers=_headers()
    )
    assert [entry["content"]["status"] for entry in statuses.json()["data"]] == ["started", "done"]
    stale = await client.get(url, params={"after": uuid.uuid4().hex}, headers=_headers())
    assert stale.status_code == 400 and "stale_cursor" in stale.text


async def test_entries_are_attributed_to_the_run_the_session_serves(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        uuid.uuid4().hex,
        "nightly-build",
        "Get the build green",
        "FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
    )
    run = tasks.create_run(
        uuid.uuid4().hex, task.id, "running", 1_762_498_800, fired_at=1_762_498_801
    )
    session_id = _session(db_uri, labels={SCHEDULED_TASK_RUN_LABEL_KEY: run.id})
    url = f"/v1/sessions/{session_id}/journal"
    resp = await client.post(
        url, json=_write("note", {"body": "Started"}, "tool:1"), headers=_runner(session_id)
    )
    assert resp.json()["scheduled_task_run_id"] == run.id
    SqlAlchemyConversationStore(db_uri).delete_label(session_id, SCHEDULED_TASK_RUN_LABEL_KEY)
    outside = await client.post(
        url, json=_write("note", {"body": "Later"}, "tool:2"), headers=_runner(session_id)
    )
    assert outside.json()["scheduled_task_run_id"] is None

    page = (await client.get(url, headers=_headers())).json()
    assert [entry["scheduled_task_run_id"] for entry in page["data"]] == [run.id, None]
    assert "runs" not in page


async def test_only_the_sessions_own_runner_writes(client: httpx.AsyncClient, db_uri: str) -> None:
    from omnigent.runtime import pending_elicitations

    session_id, other = _session(db_uri), _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    body = _write("note", {"body": "x"}, "tool:1")
    assert (
        await client.post(
            url, json=_write("plan", _ONE_TASK_PLAN, "plan"), headers=_runner(session_id)
        )
    ).status_code == 200
    requests = (
        (url, body),
        (
            url + "/input-requests",
            {"step": "deploy", "questions": [_DEPLOY_QUESTION], "idempotency_key": "ask"},
        ),
    )
    for headers in (
        _headers(),
        _runner(other),
        {**_headers(), ORCHESTRATION_SOURCE_HEADER: session_id},
        {**_runner(session_id), RUNNER_TUNNEL_TOKEN_HEADER: "another-runner"},
        {**_runner(session_id), RUNNER_TUNNEL_TOKEN_HEADER: " "},
    ):
        for path, request_body in requests:
            refused = await client.post(path, json=request_body, headers=headers)
            assert refused.status_code == 403, refused.text
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.clear_runner_id(session_id)
    for path, request_body in requests:
        refused = await client.post(path, json=request_body, headers=_runner(session_id))
        assert refused.status_code == 403, refused.text
    assert not pending_elicitations.snapshot_for(session_id)
    entries = (await client.get(url, headers=_headers())).json()["data"]
    assert [entry["kind"] for entry in entries] == ["plan"]
    conversations.set_runner_id(session_id, token_bound_runner_id(_RUNNER_TOKEN))
    assert (await client.post(url, json=body, headers=_runner(session_id))).status_code == 200


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_single_user_journals_accept_local_runner_identity(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri, owner=RESERVED_USER_LOCAL, runner_token=None)
    response = await client.post(
        f"/v1/sessions/{session_id}/journal",
        json=_write("note", {"body": "Local progress"}, "local"),
        headers={ORCHESTRATION_SOURCE_HEADER: session_id},
    )
    assert response.status_code == 200, response.text


async def test_reading_needs_read_access_and_writing_needs_edit(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    assert (
        await client.get(f"/v1/sessions/{session_id}/journal", headers=_headers(BOB))
    ).status_code in (
        403,
        404,
    )
    # Grants are cached per server, so each user's level is set before first use.
    readable = _session(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(BOB, readable, LEVEL_READ)
    permissions.grant(CAROL, readable, LEVEL_EDIT)
    url = f"/v1/sessions/{readable}/journal"
    body = _write("note", {"body": "x"}, "tool:1")
    assert (await client.get(url, headers=_headers(BOB))).status_code == 200
    assert (await client.post(url, json=body, headers=_runner(readable, BOB))).status_code == 403
    assert (
        await client.post(
            url,
            json=body,
            headers={**_headers(CAROL), ORCHESTRATION_SOURCE_HEADER: readable},
        )
    ).status_code == 403
    assert (await client.post(url, json=body, headers=_runner(readable, CAROL))).status_code == 200


@pytest.mark.parametrize(
    ("body", "status", "reason"),
    [
        (
            _write("status", {"status": "done"}, "k", step="a"),
            400,
            "invalid_entry: text is required",
        ),
        (
            _write("status", {"status": "done", "text": "x", "emoji": "✅"}, "k", step="a"),
            400,
            "invalid_entry",
        ),
        (_write("note", {"body": "x" * 5000}, "k"), 400, "entry_too_large: body is 5000 bytes"),
        (
            _write(
                "plan",
                {"name": "A", "steps": [{"id": "a", "name": "A", "depends_on": ["b"]}]},
                "k",
            ),
            400,
            "invalid_entry",
        ),
        (
            _write("status", {"status": "started"}, "k", step="Not An ID"),
            400,
            "invalid_entry: step",
        ),
        (
            _write(
                "plan",
                {"name": "A", "steps": [{"id": "a", "name": "A"}], "source": "workflow"},
                "k",
            ),
            400,
            "a plan's content has name and steps, and optionally description",
        ),
        (
            _write("plan", {"steps": [{"id": "a", "name": "A"}]}, "k"),
            400,
            "a plan's content has name and steps, and optionally description",
        ),
        (
            _write(
                "plan",
                {
                    "name": "A",
                    "steps": [{"id": "a", "name": "A"}],
                    "description": _oversized_description(),
                },
                "k",
            ),
            400,
            "stored bytes; the limit is 2000",
        ),
        (_write("dispatch", {"dispatch_id": "x"}, "k"), 422, "kind"),
        (
            {"kind": "note", "content": {"body": "x"}, "idempotency_key": ""},
            422,
            "idempotency_key",
        ),
    ],
)
async def test_invalid_entries_are_refused_without_writing(
    client: httpx.AsyncClient, db_uri: str, body: dict[str, object], status: int, reason: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    resp = await client.post(url, json=body, headers=_runner(session_id))
    assert resp.status_code == status, resp.text
    assert reason in resp.text
    assert (await client.get(url, headers=_headers())).json()["data"] == []


async def test_a_proposed_description_that_isnt_unicode_is_refused_without_writing(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    plan = {"name": "A", "steps": [{"id": "a", "name": "A"}], "description": "\ud800"}
    # ASCII JSON can carry an escaped lone surrogate that no UTF-8 text holds.
    resp = await client.post(
        url,
        content=json.dumps(_write("plan", plan, "k")).encode("ascii"),
        headers={**_runner(session_id), "content-type": "application/json"},
    )
    assert resp.status_code == 400, resp.text
    assert "description must be valid Unicode text" in resp.text
    assert (await client.get(url, headers=_headers())).json()["data"] == []


async def test_a_missing_session_is_not_found(client: httpx.AsyncClient) -> None:
    session_id = uuid.uuid4().hex
    url = f"/v1/sessions/{session_id}/journal"
    assert (await client.get(url, headers=_headers())).status_code == 404
    body = _write("note", {"body": "x"}, "tool:1")
    assert (await client.post(url, json=body, headers=_runner(session_id))).status_code == 404


async def test_a_full_journal_refuses_new_entries_with_journal_full(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 1)
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    first = _write("note", {"body": "x"}, "tool:1")
    assert (await client.post(url, json=first, headers=_runner(session_id))).status_code == 200
    second = _write("note", {"body": "y"}, "tool:2")
    full = await client.post(url, json=second, headers=_runner(session_id))
    assert full.status_code == 409 and "journal_full" in full.text
    # A retry of a write that already landed still returns its entry.
    assert (await client.post(url, json=first, headers=_runner(session_id))).status_code == 200


@pytest.mark.parametrize(
    "label",
    [
        SCHEDULED_TASK_RUN_LABEL_KEY,
        "omnigent.scheduled_task_activity",
        "omnigent.scheduled_task_initial_run",
        "omnigent.pending_scheduled_run.reserved",
        # The label naming a user's running /loop: an editor can't redirect it.
        "omnigent.loop_timer.reserved",
    ],
)
@pytest.mark.parametrize("user", [ALICE, BOB])
async def test_clients_cannot_set_the_run_label(
    client: httpx.AsyncClient, db_uri: str, label: str, user: str
) -> None:
    session_id = _session(db_uri)
    SqlAlchemyPermissionStore(db_uri).grant(BOB, session_id, LEVEL_EDIT)
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {label: uuid.uuid4().hex}},
        headers=_headers(user),
    )
    assert resp.status_code == 400, resp.text
    assert "server-internal" in resp.text
    assert label not in SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels


async def test_the_server_advertises_the_journal(client: httpx.AsyncClient) -> None:
    info = await client.get("/v1/info", headers=_headers())
    assert info.json()["session_journal"] is True


async def test_the_agents_tools_write_and_read_through_the_runner(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The runner's handlers drive the real routes: writes, live events and compact reads."""
    import json

    from omnigent.runner.journal_tools import execute_journal_tool

    session_id, worker = _session(db_uri), _session(db_uri)
    client.headers.update(_runner(session_id))
    published: list[tuple[str, dict[str, object]]] = []

    async def run(
        tool: str,
        args: dict[str, object],
        *,
        call_id: str | None = None,
        session: str = session_id,
    ) -> dict:
        output = await execute_journal_tool(
            tool,
            json.dumps(args),
            server_client=client,
            conversation_id=session,
            call_id=call_id,
            publish_event=lambda conversation_id, event: published.append(
                (conversation_id, event)
            ),
        )
        return json.loads(output)

    one_step = {
        "name": "Green nightly",
        "steps": [{"id": "nightly", "name": "Get the nightly build green", "depends_on": []}],
    }
    assert await run("sys_journal_write_plan", one_step, call_id="call_1") == {
        "id": published[0][1]["entry"]["id"],
        "position": 0,
        "version": 1,
    }
    assert published[0][0] == session_id and published[0][1]["type"] == "session.journal.appended"
    started = await run("sys_journal_write_status", {"status": "started"}, call_id="call_2")
    assert published[-1][1]["entry"]["step"] == "nightly"
    # A retried call with the same call ID writes nothing new.
    assert (
        await run("sys_journal_write_status", {"status": "started"}, call_id="call_2") == started
    )
    await run(
        "sys_journal_write_note",
        {"body": "Retry the flaky e2e first\nthen bump the image", "step": "nightly"},
    )
    replan = {
        "name": "Green nightly, then ship",
        "steps": [
            {"id": "nightly", "name": "Get the nightly build green", "depends_on": []},
            {"id": "ship", "name": "Ship", "depends_on": ["nightly"]},
        ],
        # A workflow planning chat's proposal also carries the description Save plan stores.
        "description": "Gets the nightly build green, then ships it.",
    }
    assert (await run("sys_journal_write_plan", replan))["version"] == 2
    assert published[-1][1]["entry"]["content"]["description"] == replan["description"]
    early = await run("sys_journal_write_status", {"status": "started", "step": "ship"})
    assert early["error"].startswith("step_not_ready: ship waits on nightly, not done yet")
    await run(
        "sys_journal_write_status",
        {"status": "queued", "step": "nightly", "text": "Waiting for child slot"},
    )
    await run(
        "sys_journal_write_status",
        {"status": "needs_input", "step": "nightly", "text": "CI is down: retry later?"},
    )

    read = await run("sys_journal_read", {})
    lines = read["entries"]
    assert [line.split(" · ", 1)[1] for line in lines] == [
        'plan v1 "Green nightly" (agent): 1 step: nightly',
        "status [nightly] ▶ started",
        "note [nightly]: Retry the flaky e2e first\n    then bump the image",
        'plan v2 "Green nightly, then ship" (agent): added ship',
        "status [nightly] ⏳ queued: Waiting for child slot",
        "status [nightly] ✋ needs_input: CI is down: retry later?",
    ]
    assert lines[0].startswith("#0 ") and read["page"] == {"has_more": False, "next_cursor": None}

    newest = await run("sys_journal_read", {"limit": 2})
    assert [line.split(" ", 1)[0] for line in newest["entries"]] == ["#4", "#5"]
    older = await run("sys_journal_read", {"limit": 2, "cursor": newest["page"]["next_cursor"]})
    assert [line.split(" ", 1)[0] for line in older["entries"]] == ["#2", "#3"]
    mismatched = await run(
        "sys_journal_read", {"kind": "note", "cursor": newest["page"]["next_cursor"]}
    )
    assert mismatched["error"].startswith(
        "invalid_entry: cursor belongs to a read with other arguments"
    )

    plans = await run("sys_journal_read", {"kind": "plan"})
    assert [
        (plan["version"], plan["name"], [step["id"] for step in plan["steps"]])
        for plan in plans["entries"]
    ] == [
        (1, "Green nightly", ["nightly"]),
        (2, "Green nightly, then ship", ["nightly", "ship"]),
    ]
    # Another session the caller can read, and one that doesn't exist.
    assert (await run("sys_journal_read", {"conversation_id": worker}))["entries"] == []
    missing = await run("sys_journal_read", {"conversation_id": uuid.uuid4().hex})
    assert missing["error"] == "session_not_found"
    assert (await run("sys_journal_read", {"conversation_id": "../info"}))["error"].startswith(
        "invalid_entry"
    )

    count = len(published)
    assert (await run("sys_journal_write_status", {"status": "done"}))["error"].startswith(
        "invalid_entry: text is required"
    )
    too_large = await run("sys_journal_write_note", {"body": "x" * 4097})
    assert too_large["error"].startswith("entry_too_large: body is 4097 bytes")
    # Two steps now, so a status must name one; the server says so.
    unnamed = await run("sys_journal_write_status", {"status": "started"})
    assert unnamed["error"].startswith("invalid_entry: step is required")
    assert len(published) == count


async def test_replacing_plan_with_unfinished_steps_warns_without_leaking_to_journal_or_sse(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    from fastapi.routing import APIRoute

    from omnigent.runner.journal_tools import execute_journal_tool
    from omnigent.server.schemas import SessionJournalAppendResponse, SessionJournalEntry

    append_route = next(
        route
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path == "/v1/sessions/{session_id}/journal"
        and "POST" in route.methods
    )
    assert append_route.response_model_exclude_unset is True
    assert (
        getattr(
            SessionJournalAppendResponse.model_fields["dropped_unfinished_steps"],
            "exclude_if",
            None,
        )
        is None
    )

    session_id = _session(db_uri, title="Lead session")
    client.headers.update(_runner(session_id))
    published: list[dict[str, object]] = []

    async def run(tool: str, args: dict[str, object], *, call_id: str | None = None) -> dict:
        output = await execute_journal_tool(
            tool,
            json.dumps(args),
            server_client=client,
            conversation_id=session_id,
            call_id=call_id,
            publish_event=lambda _session, event: published.append(event),
        )
        return json.loads(output)

    initial_steps = [
        {"id": "done-task", "name": "Done task", "depends_on": []},
        {"id": "started-task", "name": "Started task", "depends_on": ["done-task"]},
        {"id": "todo-task", "name": "Todo task", "depends_on": ["started-task"]},
    ]
    first = await run(
        "sys_journal_write_plan",
        {"name": "Lead round", "steps": initial_steps},
        call_id="lead-plan",
    )
    assert set(first) == {"id", "position", "version"}
    await run(
        "sys_journal_write_status",
        {"status": "done", "step": "done-task", "text": "Merged"},
        call_id="done-1",
    )
    await run(
        "sys_journal_write_status",
        {"status": "started", "step": "started-task"},
        call_id="start-1",
    )

    run_id = uuid.uuid4().hex
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_id}
    )
    overwrite = await run(
        "sys_journal_write_plan",
        {
            "name": "Progress report",
            "steps": [{"id": "progress", "name": "Report", "depends_on": []}],
        },
        call_id="auto-plan",
    )
    assert overwrite["version"] == 2
    assert overwrite["dropped_unfinished_steps"] == [
        {"id": "started-task", "name": "Started task", "status": "started"},
        {"id": "todo-task", "name": "Todo task", "status": "not_started"},
    ]
    assert "plan v2 replaced v1" in overwrite["warning"]
    assert 'sys_journal_read(kind="plan")' in overwrite["warning"]
    assert "dropped_unfinished_steps" not in published[-1]["entry"]  # type: ignore[operator]

    journal_entries = (
        await client.get(f"/v1/sessions/{session_id}/journal", headers=_headers(ALICE))
    ).json()["data"]
    assert all("dropped_unfinished_steps" not in entry for entry in journal_entries)

    plans = await run("sys_journal_read", {"kind": "plan"})
    v1 = next(entry for entry in plans["entries"] if entry["version"] == 1)
    merged_steps = [*v1["steps"], {"id": "progress", "name": "Report", "depends_on": []}]
    http_merged = await client.post(
        f"/v1/sessions/{session_id}/journal",
        json=_write("plan", {"name": v1["name"], "steps": merged_steps}, "restore-plan"),
        headers=_runner(session_id),
    )
    assert http_merged.status_code == 200
    assert set(http_merged.json()) == set(SessionJournalEntry.model_fields)

    http_clear = await client.post(
        f"/v1/sessions/{session_id}/journal",
        json=_write("plan", {"clear": True}, "clear-after-restore"),
        headers=_runner(session_id),
    )
    assert http_clear.status_code == 200
    assert set(http_clear.json()) == set(SessionJournalEntry.model_fields)


_DEPLOY_QUESTION = {
    "question": "Approve the deploy to prod?",
    "header": "Deploy",
    "options": [{"label": "Approve"}, {"label": "Hold", "description": "Wait for the freeze"}],
    "recommended": "Hold",
}
_ONE_TASK_PLAN = {
    "name": "Ship it",
    "steps": [{"id": "deploy", "name": "Deploy to prod", "depends_on": []}],
}


async def test_late_workflow_answer_replay_after_runner_acceptance(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    session_id = _session(db_uri)
    forwarded = _stub_late_runner_bind(monkeypatch)
    answer_id = workflow_elicitation_id(session_id, "tool:test")
    stable_id = workflow_answer_input_id(answer_id)
    body = {
        "type": "message",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": "The user chose the first option."}],
            "workflow_answer": answer_id,
            "stable_id": stable_id,
        },
    }
    events = f"/v1/sessions/{session_id}/events"
    response = await client.post(events, json=body, headers=_runner(session_id))
    assert response.status_code == 202, response.text
    assert response.json()["forwarded"] is True
    [(path, sent)] = forwarded["posts"]
    assert path == f"/v1/sessions/{session_id}/events"
    assert sent["input_admission_required"] is True
    assert sent["input_id"] == stable_id

    accepted = await client.post(
        f"/v1/sessions/{session_id}/input-admission",
        headers=_runner(session_id),
        json={
            "input_id": stable_id,
            "turn_id": "workflow-answer-turn",
            "workflow_answer_digest": sent["workflow_answer_digest"],
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["state"] == "accepted", accepted.text

    # The caller can lose the first acknowledgement and replay the same POST.
    replay = await client.post(events, json=body, headers=_runner(session_id))
    assert replay.status_code == 202, replay.text
    assert replay.json() == {"queued": True, "forwarded": True}
    amended = {
        **body,
        "data": {
            **body["data"],
            "content": [{"type": "input_text", "text": "The user chose the second option."}],
        },
    }
    different = await client.post(events, json=amended, headers=_runner(session_id))
    assert different.status_code == 409, different.text
    assert len(forwarded["posts"]) == 1
    assert SqlAlchemyConversationStore(db_uri).get_item(session_id, stable_id) is not None


async def test_late_workflow_answer_cannot_reuse_an_ordinary_admission(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    answer_id = workflow_elicitation_id(session_id, "tool:test")
    stable_id = workflow_answer_input_id(answer_id)
    headers = _runner(session_id)
    accepted = await client.post(
        f"/v1/sessions/{session_id}/input-admission",
        headers=headers,
        json={"input_id": stable_id, "turn_id": "ordinary-turn"},
    )
    assert accepted.status_code == 200 and accepted.json()["state"] == "accepted"
    collision = await client.post(
        f"/v1/sessions/{session_id}/events",
        headers=headers,
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "An answer."}],
                "workflow_answer": answer_id,
                "stable_id": stable_id,
            },
        },
    )
    assert collision.status_code == 409, collision.text


async def test_replayed_workflow_answer_does_not_confirm_an_in_flight_native_forward(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions.helpers import _NativeTerminalEnsureOutcome
    from omnigent.server.routes.sessions import routes_events

    session_id = _session(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(session_id, harness_override="codex-native")
    conversations.set_labels(
        session_id, {"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"}
    )
    entered, release = asyncio.Event(), asyncio.Event()
    answer_id = workflow_elicitation_id(session_id, "tool:test")
    body = {
        "type": "message",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": "An answer."}],
            "workflow_answer": answer_id,
            "stable_id": workflow_answer_input_id(answer_id),
        },
    }

    async def runner(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(503, json={"error": "not received"})

    monkeypatch.setattr(
        sessions_module,
        "_ensure_native_terminal_ready",
        AsyncMock(return_value=_NativeTerminalEnsureOutcome(error=None)),
    )
    monkeypatch.setattr(
        routes_events, "_ensure_runner_session_initialized", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", AsyncMock())
    events = f"/v1/sessions/{session_id}/events"
    headers = _runner(session_id)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner"
    ) as relay:
        monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=relay))
        monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=relay))
        monkeypatch.setattr(
            "omnigent.server.routes._sessions.orchestration._get_runner_client",
            AsyncMock(return_value=relay),
        )
        first = asyncio.create_task(client.post(events, json=body, headers=headers))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            replay = await asyncio.wait_for(client.post(events, json=body, headers=headers), 3)
            assert replay.status_code == 202, replay.text
            assert replay.json()["forwarded"] is False
        finally:
            release.set()
            refused = await asyncio.wait_for(first, timeout=5)
    assert refused.status_code == 502, refused.text
    assert not pending_inputs.has_pending(session_id)


@pytest.mark.parametrize("origin", ["interactive", "automation_source", "interactive_worker"])
async def test_a_workflow_question_marks_its_task_and_returns_the_answer(
    client: httpx.AsyncClient, db_uri: str, origin: str
) -> None:
    """``sys_workflow_request_input`` through the real route, up to the user's answer."""
    import asyncio
    import json

    from omnigent.runner import pending_approvals
    from omnigent.runner.journal_tools import execute_journal_tool
    from omnigent.runtime import pending_elicitations

    labels = {}
    if origin == "automation_source":
        labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] = uuid.uuid4().hex
    elif origin == "interactive_worker":
        labels[CREATED_BY_SESSION_LABEL_KEY] = _session(db_uri)
    session_id = _session(db_uri, labels=labels)
    client.headers.update(_runner(session_id))
    published: list[dict[str, object]] = []

    async def run(tool: str, args: dict[str, object], call_id: str | None = None) -> dict:
        output = await execute_journal_tool(
            tool,
            json.dumps(args),
            server_client=client,
            conversation_id=session_id,
            call_id=call_id,
            publish_event=lambda _session, event: published.append(event),
        )
        return json.loads(output)

    ask = {"step": "deploy", "questions": [_DEPLOY_QUESTION]}
    no_plan = await run("sys_workflow_request_input", ask)
    assert no_plan["error"] == "invalid_input: the session has no plan; write one first"
    await run("sys_journal_write_plan", _ONE_TASK_PLAN)
    elsewhere = await run("sys_workflow_request_input", {**ask, "step": "verify"})
    assert elsewhere["error"] == "invalid_input: step 'verify' isn't in the current plan"
    # A task that can't start yet takes no question, and none reaches the Inbox.
    build_first = [
        {"id": "build", "name": "Build", "depends_on": []},
        {"id": "deploy", "name": "Deploy to prod", "depends_on": ["build"]},
    ]
    await run("sys_journal_write_plan", {"name": "Ship it", "steps": build_first})
    early = await run("sys_workflow_request_input", ask)
    assert early["error"].startswith("step_not_ready: deploy waits on build, not done yet")
    assert not pending_elicitations.snapshot_for(session_id)
    await run("sys_journal_write_plan", _ONE_TASK_PLAN)

    asking = asyncio.create_task(run("sys_workflow_request_input", ask, call_id="call_ask"))
    # The server raises the question before it answers the runner, which then
    # publishes the task's status; wait for both.
    while (
        not (pending := pending_elicitations.snapshot_for(session_id))
        or published[-1]["entry"]["kind"] != "status"  # type: ignore[index]
    ):
        await asyncio.sleep(0.01)
    # The question is in the Inbox's pending index, with the shared question form.
    [event] = pending
    params = event["params"]
    assert params["message"] == "Waiting for you on Deploy to prod"
    assert (params["phase"], params["journal_step"]) == ("workflow_request_input", "deploy")
    assert params.get("policy_name") is None
    [form] = params["ask_user_question"]["questions"]
    assert [option["label"] for option in form["options"]] == ["Hold (recommended)", "Approve"]
    # The task waits for the user, its status the question.
    entry = published[-1]["entry"]
    assert entry["step"] == "deploy"
    assert params["journal_entry_id"] == entry["id"]
    plan = session_journal_store.SessionJournalStore(db_uri).current_plan(session_id)
    assert plan is not None
    assert entry["content"] == {
        "status": "needs_input",
        "text": "Approve the deploy to prod?",
        "graph_revision": plan.content["graph_revision"],
    }

    while not pending_approvals.resolve(
        event["elicitation_id"], True, {"Approve the deploy to prod?": "Approve"}
    ):
        await asyncio.sleep(0.01)
    assert await asking == {
        "answered": True,
        "recheck_of": entry["id"],
        "answers": [{"question": "Approve the deploy to prod?", "answer": "Approve"}],
    }


@pytest.mark.parametrize("settled", [True, False])
async def test_a_human_turn_after_a_continued_automation_restores_interactive_attribution(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, settled: bool
) -> None:
    from omnigent.server.routes._sessions.helpers import _publish_status
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = _session(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        uuid.uuid4().hex,
        "Reminder",
        "Review the report",
        "FREQ=HOURLY",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=session_id,
    )
    run = tasks.create_run(
        uuid.uuid4().hex,
        task.id,
        "succeeded",
        1,
        conversation_id=session_id,
        fired_at=1,
    )
    conversations.update_scheduled_run_label(session_id, run.id, action="begin")
    if settled:
        conversations.update_scheduled_run_label(session_id, run.id, action="commit")
    journal = f"/v1/sessions/{session_id}/journal"
    automated = await client.post(
        journal,
        json=_write("plan", _ONE_TASK_PLAN, "automated-plan"),
        headers=_runner(session_id),
    )
    assert automated.json()["scheduled_task_run_id"] == run.id
    question = {"step": "deploy", "questions": [_DEPLOY_QUESTION], "idempotency_key": "question"}
    # Continued runs succeed on delivery, before their agent has finished working.
    refused = await client.post(
        f"{journal}/input-requests", json=question, headers=_runner(session_id)
    )
    assert refused.status_code == 409 and "unattended_input_not_allowed" in refused.text
    # Queued is allowed in unattended automation runs (for a slot, time or session hold).
    queued_ok = await client.post(
        journal,
        json=_write(
            "status", {"status": "queued", "text": "Waiting for worker slot"}, "queued-ok"
        ),
        headers=_runner(session_id),
    )
    assert queued_ok.status_code == 200, queued_ok.text
    assert queued_ok.json()["content"]["status"] == "queued"
    assert queued_ok.json()["content"]["text"] == "Waiting for worker slot"

    workers = []
    for ancestry in (
        {"parent_conversation_id": session_id},
        {"labels": {CREATED_BY_SESSION_LABEL_KEY: session_id}},
    ):
        worker = conversations.create_conversation(
            **ancestry,
            runner_id=token_bound_runner_id(_RUNNER_TOKEN),
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, worker.id, 4)
        workers.append(worker.id)
    finished = await client.post(
        journal,
        json=_write("status", {"status": "done", "text": "Reported"}, "done"),
        headers=_runner(session_id),
    )
    assert finished.status_code == 200, finished.text
    _publish_status(session_id, "idle")
    _stub_late_runner_bind(monkeypatch)
    sender = _session(db_uri)
    peer = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "session_message", "data": {"message": "Background worker finished"}},
        headers=_runner(sender),
    )
    assert peer.status_code == 202, peer.text
    assert (
        conversations.get_conversation(session_id).labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run.id
    )
    human = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "text", "text": "Let's review the result"}],
            },
        },
        headers=_headers(ALICE),
    )
    assert human.status_code == 202, human.text
    followup = await client.post(
        journal,
        json=_write("plan", _ONE_TASK_PLAN, "interactive-plan"),
        headers=_runner(session_id),
    )
    assert followup.json()["scheduled_task_run_id"] is None
    asked = await client.post(
        f"{journal}/input-requests", json=question, headers=_runner(session_id)
    )
    assert asked.status_code == 200, asked.text
    assert asked.json()["entry"]["scheduled_task_run_id"] is None
    note = await client.post(
        journal,
        json=_write("note", {"body": "Interactive follow-up"}, "human-note"),
        headers=_runner(session_id),
    )
    assert note.json()["scheduled_task_run_id"] is None
    history = (
        await client.get(f"/v1/scheduled-tasks/{task.id}/run-steps", headers=_headers(ALICE))
    ).json()
    assert [entry["content"]["status"] for entry in history["runs"][0]["statuses"]] == ["done"]
    for worker_id in workers:
        waiting = await client.post(
            f"/v1/sessions/{worker_id}/journal",
            json=_write("status", {"status": "needs_input", "text": "Approve?"}, "worker-wait"),
            headers=_runner(worker_id),
        )
        assert waiting.status_code == 409 and "unattended_input_not_allowed" in waiting.text


@pytest.mark.parametrize(
    "automation_label", [SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_RUN_LABEL_KEY]
)
@pytest.mark.parametrize(
    "lineage",
    [(), ("parent",), ("creator",), ("creator", "creator"), ("parent", "creator", "parent")],
    ids=["automation", "subagent", "worker", "nested-worker", "mixed-descendant"],
)
async def test_automation_workflows_cannot_wait_for_user_input(
    client: httpx.AsyncClient, db_uri: str, automation_label: str, lineage: tuple[str, ...]
) -> None:
    """Both tools fail before writing a waiting status or putting a question in the Inbox."""
    import asyncio
    import json

    from omnigent.runner.journal_tools import execute_journal_tool
    from omnigent.runtime import pending_elicitations

    session_id = _session(db_uri, labels={automation_label: uuid.uuid4().hex})
    for edge in lineage:
        session_id = _session(
            db_uri,
            parent_conversation_id=session_id if edge == "parent" else None,
            labels={CREATED_BY_SESSION_LABEL_KEY: session_id} if edge == "creator" else None,
        )
    client.headers.update(_runner(session_id))

    async def run(tool: str, args: dict[str, object]) -> dict:
        output = await asyncio.wait_for(
            execute_journal_tool(
                tool, json.dumps(args), server_client=client, conversation_id=session_id
            ),
            timeout=5,
        )
        return json.loads(output)

    plan = {
        **_ONE_TASK_PLAN,
        "steps": [
            *_ONE_TASK_PLAN["steps"],
            {"id": "report", "name": "Report the outcome", "depends_on": []},
        ],
    }
    assert (await run("sys_journal_write_plan", plan))["version"] == 1
    journal = f"/v1/sessions/{session_id}/journal"
    initial_entries = (await client.get(journal)).json()["data"]
    for tool, args in (
        (
            "sys_journal_write_status",
            {"step": "deploy", "status": "needs_input", "text": "Approve the deploy?"},
        ),
        ("sys_workflow_request_input", {"step": "deploy", "questions": [_DEPLOY_QUESTION]}),
    ):
        result = await run(tool, args)
        assert result["error"].startswith("unattended_input_not_allowed:"), result
        assert "failed" in result["error"] and "authorization" in result["error"]
        assert pending_elicitations.snapshot_for(session_id) == []
    entries = (await client.get(journal)).json()["data"]
    assert entries == initial_entries

    # The agent can record the blocker and finish independent work after the rejection.
    for step, status, text in (
        ("deploy", "failed", "Sign-in requires a person"),
        ("report", "done", "Reported the blocker"),
    ):
        assert "error" not in await run(
            "sys_journal_write_status", {"step": step, "status": status, "text": text}
        )
    entries = (await client.get(journal, params={"kind": "status"})).json()["data"]
    assert [(entry["step"], entry["content"]["status"]) for entry in entries] == [
        ("deploy", "failed"),
        ("report", "done"),
    ]


async def test_a_retried_workflow_question_reuses_its_status_and_question(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    journal = f"/v1/sessions/{session_id}/journal"
    plan = await client.post(
        journal, json=_write("plan", _ONE_TASK_PLAN, "tool:plan"), headers=_runner(session_id)
    )
    assert plan.status_code == 200, plan.text
    body = {"step": "deploy", "questions": [_DEPLOY_QUESTION], "idempotency_key": "tool:ask"}
    url = f"{journal}/input-requests"
    first = await client.post(url, json=body, headers=_runner(session_id))
    again = await client.post(url, json=body, headers=_runner(session_id))
    assert first.status_code == 200, first.text
    assert again.json() == first.json()
    assert first.json()["elicitation_id"].startswith("elicit_journal_")
    # Only the session's own runner asks.
    refused = await client.post(url, json=body, headers=_headers())
    assert refused.status_code == 403, refused.text


async def test_a_manual_wait_and_its_recheck_round_trip(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    plan = await client.post(
        url, json=_write("plan", _ONE_TASK_PLAN, "plan"), headers=_runner(session_id)
    )
    assert plan.status_code == 200, plan.text
    conversations = SqlAlchemyConversationStore(db_uri)
    instruction = NewConversationItem(
        type="message",
        response_id="preview-response",
        data=MessageData(
            role="assistant",
            agent="agent",
            content=[{"type": "text", "text": "Check the preview"}],
        ),
    )
    [foreign] = conversations.append(_session(db_uri), [instruction])
    invalid = await client.post(
        url,
        json=_write(
            "status",
            {
                "status": "needs_input",
                "text": "Check the preview",
                "user_action": "manual_receipt",
                "message_id": foreign.id,
            },
            "other",
            step="deploy",
        ),
        headers=_runner(session_id),
    )
    assert invalid.status_code == 400 and "visible message" in invalid.text
    [message] = conversations.append(session_id, [instruction])
    wait = await client.post(
        url,
        json=_write(
            "status",
            {
                "status": "needs_input",
                "text": "Release the deploy in VPS",
                "user_action": "manual_receipt",
                "message_id": message.id,
            },
            "wait",
            step="deploy",
        ),
        headers=_runner(session_id),
    )
    assert wait.status_code == 200, wait.text
    wait_entry = wait.json()
    assert wait_entry["content"]["user_action"] == "manual_receipt"
    assert wait_entry["content"]["message_id"] == message.id

    # A recheck records the result on the current wait and is retry-safe.
    recheck = _write(
        "status",
        {"status": "done", "text": "Released", "recheck_of": wait_entry["id"]},
        "recheck",
        step="deploy",
    )
    result = await client.post(url, json=recheck, headers=_runner(session_id))
    assert result.status_code == 200, result.text
    assert result.json()["content"]["recheck_of"] == wait_entry["id"]
    retry = await client.post(url, json=recheck, headers=_runner(session_id))
    assert retry.status_code == 200 and retry.json() == result.json()

    # A settled wait cannot take a different result.
    stale = await client.post(
        url,
        json=_write(
            "status",
            {"status": "started", "recheck_of": wait_entry["id"]},
            "recheck-again",
            step="deploy",
        ),
        headers=_runner(session_id),
    )
    assert stale.status_code == 400, stale.text
    assert "no longer current" in stale.text


async def test_the_workflow_tools_save_and_load_through_the_real_routes(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The workflow tools reach ``/v1/workflows`` as the owner: save, load and list."""
    import json

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.runner.journal_tools import execute_journal_tool

    session_id = _session(db_uri, runner_token=None)
    # The runner's own credentials: its tunnel token, bound to the calling session.
    token = "workflow-tools-runner"
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.set_runner_id(session_id, token_bound_runner_id(token)) is True
    client.headers.update({**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: token})

    async def run(tool: str, args: dict[str, object]) -> dict:
        output = await execute_journal_tool(
            tool, json.dumps(args), server_client=client, conversation_id=session_id
        )
        return json.loads(output)

    workflow = {
        "name": "Triage flaky tests",
        "description": "Finds and fixes flaky tests. Give it: the test suite.",
        "steps": [
            {"id": "explore", "name": "Explore the failing tests", "depends_on": []},
            {"id": "fix", "name": "Fix the failing tests", "depends_on": ["explore"]},
        ],
    }
    saved = await run("sys_workflow_save", workflow)
    assert set(saved) == {"id", "name"}, saved
    assert saved["name"] == "Triage flaky tests"
    assert (await run("sys_workflow_save", workflow))["error"] == "name_taken"

    by_name = await run("sys_workflow_load", {"workflow": "triage flaky tests"})
    assert by_name["id"] == saved["id"]
    assert [step["id"] for step in by_name["steps"]] == ["explore", "fix"]
    assert await run("sys_workflow_load", {"workflow": saved["id"]}) == by_name
    listed = (await client.get("/v1/workflows")).json()["data"]
    assert [item["name"] for item in listed] == ["Triage flaky tests"]

    missing = await run("sys_workflow_load", {"workflow": "Triage flaky test runs"})
    assert missing["error"] == "workflow_not_found"
    assert missing["similar"] == ["Triage flaky tests"]

    notes = {**workflow, "name": "Release notes", "description": "Drafts the notes. " * 100}
    assert (await run("sys_workflow_save", notes))["name"] == "Release notes"
    page = await run("sys_workflow_list", {"limit": 1})
    assert [item["name"] for item in page["workflows"]] == ["Release notes"]
    assert page["workflows"][0]["description"].endswith("…")
    rest = await run("sys_workflow_list", {"cursor": page["next_cursor"]})
    assert rest == {
        "workflows": [
            {
                "id": saved["id"],
                "name": "Triage flaky tests",
                "description": workflow["description"],
            }
        ],
        "next_cursor": None,
    }

    # Running it: the plan names the workflow, and the workflow's page lists the run.
    plan = {"name": by_name["name"], "steps": by_name["steps"], "workflow_id": saved["id"]}
    assert (await run("sys_journal_write_plan", plan))["version"] == 1
    runs = (await client.get(f"/v1/workflows/{saved['id']}/runs")).json()
    assert [run["session_id"] for run in runs["data"]] == [session_id]


async def test_saving_a_workflow_names_the_sessions_plan_after_it(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The plan a session saves is then the workflow: it names it, with no new chat line."""
    import json

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.runner.journal_tools import execute_journal_tool

    session_id = _session(db_uri, runner_token=None)
    token = "save-names-plan-runner"
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.set_runner_id(session_id, token_bound_runner_id(token)) is True
    client.headers.update({**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: token})

    async def run(tool: str, args: dict[str, object]) -> dict:
        output = await execute_journal_tool(
            tool, json.dumps(args), server_client=client, conversation_id=session_id
        )
        return json.loads(output)

    steps = [
        {"id": "explore", "name": "Explore the failing tests", "depends_on": []},
        {"id": "fix", "name": "Fix the failing tests", "depends_on": ["explore"]},
    ]
    plan = {"name": "Fix the upload flakes", "steps": steps}
    assert (await run("sys_journal_write_plan", plan))["version"] == 1
    assert "error" not in await run(
        "sys_journal_write_status",
        {"step": "explore", "status": "done", "text": "Found the failure."},
    )
    workflow = {
        "name": "Triage flaky tests",
        "description": "Finds and fixes them.",
        "steps": steps,
    }
    saved = await run("sys_workflow_save", workflow)
    assert "error" not in await run(
        "sys_journal_write_status", {"step": "fix", "status": "started"}
    )
    runs_url = f"/v1/workflows/{saved['id']}/runs"
    progress = (await client.get(runs_url)).json()["data"][0]["progress"]
    assert progress == {
        "total": 2,
        "started": 1,
        "queued": 0,
        "done": 1,
        "needs_input": 0,
        "failed": 0,
    }

    url = f"/v1/sessions/{session_id}/journal"
    plans = (await client.get(url, params={"kind": "plan"})).json()["data"]
    assert [(entry["content"]["version"], entry["workflow_id"]) for entry in plans] == [
        (1, None),
        (2, saved["id"]),
    ]
    assert plans[1]["content"]["name"] == "Fix the upload flakes"
    assert [step["id"] for step in plans[1]["content"]["steps"]] == ["explore", "fix"]
    items = conversations.list_items(session_id, limit=50).data
    markers = [
        item.data.resource
        for item in items
        if item.type == "resource_event" and item.data.event_type == "session.journal.plan"
    ]
    assert [marker.get("change") for marker in markers] == ["made"]
    assert (await run("sys_journal_write_plan", {**plan, "workflow_id": saved["id"]}))[
        "version"
    ] == 3
    blocked = await run("sys_journal_write_status", {"step": "fix", "status": "started"})
    assert "step_not_ready" in blocked["error"]
    runs = (await client.get(runs_url)).json()["data"]
    assert [run["progress"]["done"] for run in runs] == [0, 1]


async def test_a_workflows_runs_list_the_sessions_that_ran_it(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import session_live_state
    from omnigent.server.routes._sessions.helpers import _publish_status
    from omnigent.stores.session_journal_store import SessionJournalStore
    from tests._helpers.polling import poll_until_async

    steps = [
        {"id": "explore", "name": "Explore", "depends_on": []},
        {"id": "fix", "name": "Fix", "depends_on": ["explore"]},
    ]
    saved = await client.post(
        "/v1/workflows",
        json={"name": "Triage", "description": "Triage a flaky test.", "steps": steps},
        headers=_headers(ALICE),
    )
    workflow_id = saved.json()["id"]
    plan = {"name": "Triage", "steps": steps}
    first = _session(db_uri, title="Fix the upload test")
    second = _session(db_uri, title="Fix the retry test")
    for session_id, status in ((first, "done"), (second, "needs_input")):
        url = f"/v1/sessions/{session_id}/journal"
        started = await client.post(
            url,
            json=_write("plan", plan, "tool:plan", workflow_id=workflow_id),
            headers=_runner(session_id),
        )
        assert started.status_code == 200, started.text
        assert started.json()["workflow_id"] == workflow_id
        explored = await client.post(
            url,
            json=_write("status", {"status": status, "text": "x"}, "tool:s", step="explore"),
            headers=_runner(session_id),
        )
        assert explored.json()["workflow_id"] == workflow_id

    # Only a plan names a workflow, and only one of the caller's own.
    note = _write("note", {"body": "x"}, "tool:note", workflow_id=workflow_id)
    refused = await client.post(f"/v1/sessions/{first}/journal", json=note, headers=_runner(first))
    assert refused.status_code == 400 and "only a plan names a workflow" in refused.text
    bobs = _session(db_uri, title="Bob's session", owner=BOB)
    foreign = await client.post(
        f"/v1/sessions/{bobs}/journal",
        json=_write("plan", plan, "tool:plan", workflow_id=workflow_id),
        headers=_runner(bobs, BOB),
    )
    assert foreign.status_code == 400 and "workflow_not_found" in foreign.text
    # A run in a session alice can't read stays off her list.
    SessionJournalStore(db_uri).append(
        bobs, "plan", plan, idempotency_key="direct", workflow_id=workflow_id
    )

    url = f"/v1/workflows/{workflow_id}/runs"
    runs = (await client.get(url, headers=_headers(ALICE))).json()
    by_session = {run["session_id"]: run for run in runs["data"]}
    assert set(by_session) == {first, second} and runs["next_cursor"] is None
    assert by_session[first]["title"] == "Fix the upload test"
    first_plan = SessionJournalStore(db_uri).current_plan(first)
    assert by_session[first]["id"] == first_plan.id
    assert by_session[first]["session_status"] == "idle"
    assert all(run["is_current"] for run in by_session.values())
    assert by_session[first]["progress"] == {
        "total": 2,
        "started": 0,
        "queued": 0,
        "done": 1,
        "needs_input": 0,
        "failed": 0,
    }
    assert by_session[second]["progress"]["needs_input"] == 1
    # The steps and their newest statuses, for the run's timeline and graph.
    assert [step["id"] for step in by_session[first]["steps"]] == ["explore", "fix"]
    assert [(s["step"], s["content"]["status"]) for s in by_session[first]["statuses"]] == [
        ("explore", "done")
    ]

    # Old journals have no revision metadata, but still have plan chronology.
    legacy_content = {
        key: value for key, value in first_plan.content.items() if key != "graph_revision"
    }
    with sa.create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlSessionJournalEntry)
            .where(SqlSessionJournalEntry.id == first_plan.id)
            .values(content=SessionJournalStore(db_uri)._stored_contents([legacy_content])[0])
        )
    legacy_runs = (await client.get(url, headers=_headers(ALICE))).json()["data"]
    legacy_run = next(run for run in legacy_runs if run["id"] == first_plan.id)
    assert legacy_run["plan_graph_revision"] == first_plan.position
    SessionJournalStore(db_uri).append(
        first,
        "plan",
        {**plan, "name": "Renamed triage"},
        idempotency_key="legacy-save",
        start_run=False,
    )
    legacy_runs = (await client.get(url, headers=_headers(ALICE))).json()["data"]
    legacy_run = next(run for run in legacy_runs if run["id"] == first_plan.id)
    assert legacy_run["plan_graph_revision"] == first_plan.position

    journal_url = f"/v1/sessions/{first}/journal"
    latest = await client.get(
        journal_url, params={"kind": "plan", "order": "desc", "limit": 1}, headers=_headers(ALICE)
    )
    assert latest.json()["data"][0]["content"]["graph_revision"] == first_plan.position
    unchanged = await client.post(
        journal_url,
        json=_write("plan", plan, "legacy-post-save"),
        headers=_runner(first),
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["content"]["graph_revision"] == first_plan.position
    assert SessionJournalStore(db_uri).current_plan(first).content["graph_revision"] is None

    conversations = SqlAlchemyConversationStore(db_uri)
    child = _session(db_uri, parent_conversation_id=first)
    for _ in range(60):
        _session(db_uri, parent_conversation_id=first)

    def refuse_child_scan(*args, **kwargs):
        pytest.fail("A workflow run page must not enumerate historical children")

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "list_child_conversation_ids_by_parent", refuse_child_scan
    )
    # A parent's turn can be idle while its child or background work continues.
    for child_status in ("running", "waiting", "idle"):
        _publish_status(child, child_status)
        await poll_until_async(
            lambda expected=child_status != "idle": (
                session_live_state.has_active_child(first) == expected
            )
        )
        page = (await client.get(url, headers=_headers(ALICE))).json()
        parent_run = next(run for run in page["data"] if run["session_id"] == first)
        assert parent_run["session_status"] == ("idle" if child_status == "idle" else "running")
        assert parent_run["background_work_running"] is False
    for background_running in (True, False):
        conversations.set_background_work_running(first, background_running)
        page = (await client.get(url, headers=_headers(ALICE))).json()
        parent_run = next(run for run in page["data"] if run["session_id"] == first)
        assert parent_run["session_status"] == "idle"
        assert parent_run["background_work_running"] is background_running

    # One run a page: three pages, one of them empty where bob's run was left out.
    pages, cursor = [], ""
    while cursor is not None:
        page = (
            await client.get(
                f"{url}?limit=1&before={cursor}" if cursor else f"{url}?limit=1",
                headers=_headers(ALICE),
            )
        ).json()
        pages.append([run["session_id"] for run in page["data"]])
        cursor = page["next_cursor"]
    assert len(pages) == 3
    assert sorted(run for page in pages for run in page) == sorted([first, second])

    assert (await client.get(url, headers=_headers(BOB))).status_code == 404
    bad = await client.get(f"{url}?before=nope", headers=_headers(ALICE))
    assert bad.status_code == 400

    journal = SessionJournalStore(db_uri)
    # A replan can add work after the original final step is done.
    journal.append(
        first, "status", {"status": "done", "text": "Fixed"}, idempotency_key="fixed", step="fix"
    )
    expanded_steps = [*steps, {"id": "publish", "name": "Publish", "depends_on": ["fix"]}]
    journal.append(first, "plan", {**plan, "steps": expanded_steps}, idempotency_key="replan")
    journal.append(
        first, "status", {"status": "started"}, idempotency_key="publishing", step="publish"
    )
    page = (await client.get(url, headers=_headers(ALICE))).json()
    original = next(run for run in page["data"] if run["id"] == first_plan.id)
    assert original["is_current"]
    assert original["plan_graph_revision"] == journal.current_plan(first).content["graph_revision"]
    assert [step["id"] for step in original["steps"]] == ["explore", "fix", "publish"]
    assert original["progress"] == {
        "total": 3,
        "started": 1,
        "queued": 0,
        "done": 2,
        "needs_input": 0,
        "failed": 0,
    }
    assert [(s["step"], s["content"]["status"]) for s in original["statuses"]] == [
        ("explore", "done"),
        ("fix", "done"),
        ("publish", "started"),
    ]
    journal.append(first, "plan", plan, idempotency_key="another-run", workflow_id=workflow_id)
    page = (await client.get(url, headers=_headers(ALICE))).json()
    first_runs = [run for run in page["data"] if run["session_id"] == first]
    assert [run["is_current"] for run in first_runs] == [True, False]
    assert [step["id"] for step in first_runs[0]["steps"]] == ["explore", "fix"]
    assert first_runs[0]["statuses"] == []
    assert first_runs[1]["steps"] == original["steps"]
    assert first_runs[1]["statuses"] == original["statuses"]
    journal.append(
        first, "plan", plan, idempotency_key="another-workflow", workflow_id=uuid.uuid4().hex
    )
    _publish_status(first, "running")
    conversations.set_background_work_running(first, True)
    page = (await client.get(url, headers=_headers(ALICE))).json()
    for historical in (run for run in page["data"] if run["session_id"] == first):
        assert historical["is_current"] is False
        assert historical["session_status"] == "idle"
        assert historical["background_work_running"] is False


@pytest.mark.parametrize(
    "supersede_at", ["before_dispatch", "runner_lookup", "sdk_routing", "native_dispatch"]
)
async def test_an_automations_runs_list_the_steps_of_their_latest_plans(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    supersede_at: str,
) -> None:
    from omnigent.server.routes import sessions as sessions_mod
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        uuid.uuid4().hex,
        "triage",
        '/workflow Run the saved workflow "Triage" (ID ' + "9" * 32 + ").",
        "FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
    )
    steps = [
        {"id": "explore", "name": "Explore", "depends_on": []},
        {"id": "fix", "name": "Fix", "depends_on": ["explore"]},
    ]
    planned, idle = _session(db_uri), _session(db_uri)
    run_ids = []
    for index, session_id in enumerate((planned, idle)):
        run = tasks.create_run(
            uuid.uuid4().hex,
            task.id,
            "running",
            1_762_498_800 + index,
            conversation_id=session_id,
            fired_at=1_762_498_801 + index,
        )
        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run.id}
        )
        run_ids.append(run.id)
    url = f"/v1/sessions/{planned}/journal"
    for body in (
        _write("plan", {"name": "Triage", "steps": steps}, "tool:1"),
        _write("status", {"status": "done", "text": "Found it"}, "tool:2", step="explore"),
    ):
        assert (await client.post(url, json=body, headers=_runner(planned))).status_code == 200

    page = (
        await client.get(f"/v1/scheduled-tasks/{task.id}/run-steps", headers=_headers(ALICE))
    ).json()
    # The run whose session wrote no plan has no steps to show.
    assert [run["run_id"] for run in page["runs"]] == [run_ids[0]]
    (shown,) = page["runs"]
    assert shown["is_current"] is True
    plan_id = shown["plan_id"]
    assert shown["plan_name"] == "Triage"
    assert [step["id"] for step in shown["steps"]] == ["explore", "fix"]
    assert [(s["step"], s["content"]["status"]) for s in shown["statuses"]] == [
        ("explore", "done")
    ]
    assert page["next_cursor"] is None
    other = await client.get(f"/v1/scheduled-tasks/{task.id}/run-steps", headers=_headers(BOB))
    assert other.status_code == 404

    # Exercise dispatch through the real route while capturing the runner transport.
    forwarded = _stub_late_runner_bind(monkeypatch)
    if supersede_at == "native_dispatch":
        from unittest.mock import AsyncMock

        from omnigent.server.routes.sessions import routes_events

        SqlAlchemyConversationStore(db_uri).update_conversation(
            planned, harness_override="claude-native"
        )
        monkeypatch.setattr(
            routes_events, "_ensure_runner_session_initialized", AsyncMock(return_value=True)
        )
    action = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Stop the plan"}]},
        "workflow_run_id": plan_id,
    }
    events_url = f"/v1/sessions/{planned}/events"
    current = await client.post(events_url, json=action, headers=_headers(ALICE))
    assert current.status_code == 202, current.text
    [(runner_path, runner_body)] = forwarded["posts"]
    assert runner_path == f"/v1/sessions/{planned}/workflow-control"
    assert runner_body["workflow_run_id"] == plan_id
    if supersede_at == "before_dispatch":
        # An older runner must never receive an unchecked fallback on /events.
        forwarded.clear()
        forwarded["response_status"] = 404
        rejected = await client.post(events_url, json=action, headers=_headers(ALICE))
        assert rejected.status_code >= 400
        assert [path for path, _ in forwarded["posts"]] == [runner_path]
        forwarded.clear()
    run_check = f"{url}/current-run/{plan_id}"
    assert (await client.get(run_check, headers=_headers(ALICE))).status_code == 204
    assert (await client.get(run_check, headers=_headers(BOB))).status_code == 404
    assert (
        SqlAlchemyConversationStore(db_uri)
        .get_conversation(planned)
        .labels[SCHEDULED_TASK_RUN_LABEL_KEY]
        == run_ids[0]
    )

    expanded_steps = [*steps, {"id": "publish", "name": "Publish", "depends_on": ["fix"]}]
    for body in (
        _write("status", {"status": "done", "text": "Fixed"}, "tool:fixed", step="fix"),
        _write("plan", {"name": "Triage", "steps": expanded_steps}, "tool:replan"),
        _write("status", {"status": "started"}, "tool:publishing", step="publish"),
    ):
        response = await client.post(url, json=body, headers=_runner(planned))
        assert response.status_code == 200, response.text
    runs_url = f"/v1/scheduled-tasks/{task.id}/run-steps"
    shown = (await client.get(runs_url, headers=_headers(ALICE))).json()["runs"][0]
    assert shown["is_current"]
    assert shown["plan_id"] == plan_id
    latest_plan = session_journal_store.SessionJournalStore(db_uri).current_plan(planned)
    assert latest_plan is not None
    assert shown["plan_graph_revision"] == latest_plan.content["graph_revision"]
    assert [step["id"] for step in shown["steps"]] == ["explore", "fix", "publish"]
    assert [(s["step"], s["content"]["status"]) for s in shown["statuses"]] == [
        ("explore", "done"),
        ("fix", "done"),
        ("publish", "started"),
    ]
    current = await client.post(events_url, json=action, headers=_headers(ALICE))
    assert current.status_code == 202, current.text

    # A newer continuation supersedes the old run even before it writes a plan.
    latest = tasks.create_run(
        uuid.uuid4().hex,
        task.id,
        "running",
        1_762_498_803,
        conversation_id=planned,
        fired_at=1_762_498_804,
    )

    def supersede() -> None:
        SqlAlchemyConversationStore(db_uri).set_labels(
            planned, {SCHEDULED_TASK_RUN_LABEL_KEY: latest.id}
        )

    conversations = SqlAlchemyConversationStore(db_uri)
    if supersede_at == "runner_lookup":
        get_runner_client = sessions_mod._get_runner_client

        async def advance_before_runner(*args, **kwargs):
            supersede()
            return await get_runner_client(*args, **kwargs)

        monkeypatch.setattr(sessions_mod, "_get_runner_client", advance_before_runner)
    elif supersede_at == "sdk_routing":
        from omnigent.server import smart_routing

        conversations.update_conversation(planned, cost_control_mode_override="on")

        async def advance_during_routing(*args, **kwargs):
            supersede()
            return None, None, None

        monkeypatch.setattr(smart_routing, "route_turn_or_decline", advance_during_routing)
    else:
        supersede()
    forwarded.clear()
    before = conversations.list_items(planned, limit=100).data
    stale = await client.post(events_url, json=action, headers=_headers(ALICE))
    assert stale.status_code == 409 and "no longer current" in stale.text
    assert (await client.get(run_check, headers=_headers(ALICE))).status_code == 409
    assert not forwarded.get("posts")
    assert conversations.list_items(planned, limit=100).data == before
    assert (
        SqlAlchemyConversationStore(db_uri)
        .get_conversation(planned)
        .labels[SCHEDULED_TASK_RUN_LABEL_KEY]
        == latest.id
    )
    assert not (await client.get(runs_url, headers=_headers(ALICE))).json()["runs"][0][
        "is_current"
    ]
    # The continued run reuses its plan without an explicit plan write.
    blocked = _write("status", {"status": "started"}, "tool:next-fix", step="fix")
    response = await client.post(url, json=blocked, headers=_runner(planned))
    assert response.status_code == 409 and "step_not_ready" in response.text
    body = _write("status", {"status": "started"}, "tool:next-run", step="explore")
    assert (await client.post(url, json=body, headers=_runner(planned))).status_code == 200
    runs = (await client.get(runs_url, headers=_headers(ALICE))).json()["runs"]
    assert [(run["run_id"], run["is_current"]) for run in runs] == [
        (latest.id, True),
        (run_ids[0], False),
    ]
    assert [(s["step"], s["content"]["status"]) for s in runs[0]["statuses"]] == [
        ("explore", "started")
    ]
    assert runs[1]["plan_id"] == plan_id
    assert runs[1]["steps"] == shown["steps"]
    assert runs[1]["statuses"] == shown["statuses"]


async def test_explicit_plan_clear_route_and_markers(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _session(db_uri)
    url = f"/v1/sessions/{session_id}/journal"
    plan_body = _write(
        "plan",
        {
            "name": "Nightly batch",
            "steps": [
                {"id": "a", "name": "Step A", "depends_on": []},
                {"id": "b", "name": "Step B", "depends_on": ["a"]},
            ],
        },
        "tool:p1",
    )
    assert (await client.post(url, json=plan_body, headers=_runner(session_id))).status_code == 200
    assert (
        await client.post(
            url,
            json=_write("status", {"status": "done", "text": "ok"}, "tool:s1", step="a"),
            headers=_runner(session_id),
        )
    ).status_code == 200

    # Ordinary empty plan is still rejected.
    bad_empty = _write("plan", {"name": "Empty", "steps": []}, "tool:empty")
    assert (await client.post(url, json=bad_empty, headers=_runner(session_id))).status_code == 400
    bad_mixed = _write("plan", {"clear": True, "name": "Nope"}, "tool:mixed")
    assert (await client.post(url, json=bad_mixed, headers=_runner(session_id))).status_code == 400

    # Seed pre-clear native todos to prove clear wipes stale ones and allows fresh post-clear ones.
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_session_todos(
        session_id,
        [{"content": "Old native todo", "status": "in_progress", "activeForm": "Working"}],
    )

    cleared = await client.post(
        url, json=_write("plan", {"clear": True}, "tool:clear"), headers=_runner(session_id)
    )
    assert cleared.status_code == 200, cleared.text
    cleared_json = cleared.json()
    assert cleared_json["content"]["cleared"] is True
    assert cleared_json["content"]["steps"] == []
    assert conversations.get_conversation(session_id).session_todos == []

    # Fresh native todos written after clear persist and survive an idempotent clear retry.
    conversations.set_session_todos(
        session_id,
        [{"content": "Fresh native todo", "status": "pending", "activeForm": "Starting"}],
    )
    clear_retry = await client.post(
        url, json=_write("plan", {"clear": True}, "tool:clear"), headers=_runner(session_id)
    )
    assert clear_retry.status_code == 200
    assert [t["content"] for t in conversations.get_conversation(session_id).session_todos] == [
        "Fresh native todo"
    ]

    # Input request against a cleared plan reports no active plan.
    ask = await client.post(
        f"{url}/input-requests",
        json={
            "step": "a",
            "idempotency_key": "tool:ask",
            "questions": [
                {
                    "question": "Proceed?",
                    "header": "Proceed",
                    "options": [{"label": "Yes"}, {"label": "No"}],
                }
            ],
        },
        headers=_runner(session_id),
    )
    assert ask.status_code == 400 and "the session has no plan" in ask.text

    # Chat transcript recorded a "cleared" plan marker.
    items = conversations.list_items(session_id, limit=20).data
    plan_markers = [
        item.data.resource
        for item in items
        if item.type == "resource_event" and item.data.event_type == "session.journal.plan"
    ]
    assert plan_markers[-1]["change"] == "cleared"
    assert plan_markers[-1]["removed"] == ["Step A", "Step B"]

    # Reusing step ID "a" in a later plan does not inherit pre-clear done state.
    replan = await client.post(
        url,
        json=_write(
            "plan",
            {
                "name": "Next round",
                "steps": [
                    {"id": "a", "name": "New A", "depends_on": []},
                    {"id": "b", "name": "New B", "depends_on": ["a"]},
                ],
            },
            "tool:p2",
        ),
        headers=_runner(session_id),
    )
    assert replan.status_code == 200
    blocked = await client.post(
        url,
        json=_write("status", {"status": "started"}, "tool:s2", step="b"),
        headers=_runner(session_id),
    )
    assert blocked.status_code == 409 and "step_not_ready" in blocked.text

    # Clearing an active plan while an input request is in flight blocks the stale wait atomically.
    from omnigent.stores.session_journal_store import SessionJournalStore

    orig_append = SessionJournalStore.append
    raced = False

    def racing_append(self, *args, **kwargs):
        nonlocal raced
        if not raced and kwargs.get("require_plan_id"):
            raced = True
            orig_append(
                self, session_id, "plan", {"clear": True}, idempotency_key="tool:race-clear"
            )
        return orig_append(self, *args, **kwargs)

    monkeypatch.setattr(SessionJournalStore, "append", racing_append)
    raced_ask = await client.post(
        f"{url}/input-requests",
        json={
            "step": "a",
            "idempotency_key": "tool:race-ask",
            "questions": [
                {
                    "question": "Still valid?",
                    "header": "Valid",
                    "options": [{"label": "Yes"}, {"label": "No"}],
                }
            ],
        },
        headers=_runner(session_id),
    )
    assert raced is True
    assert raced_ask.status_code == 400 and "the session has no plan" in raced_ask.text

    # Reverse race: a clear right after status append blocks publishing a stale prompt.
    replan2 = await client.post(
        url,
        json=_write(
            "plan",
            {"name": "Third round", "steps": [{"id": "a", "name": "Round 3 A", "depends_on": []}]},
            "tool:p3",
        ),
        headers=_runner(session_id),
    )
    assert replan2.status_code == 200
    post_append_cleared = False
    published_events: list[dict] = []

    def clear_after_append(self, *args, **kwargs):
        nonlocal post_append_cleared
        result = orig_append(self, *args, **kwargs)
        if not post_append_cleared and kwargs.get("require_plan_id"):
            post_append_cleared = True
            orig_append(
                self, session_id, "plan", {"clear": True}, idempotency_key="tool:post-append-clear"
            )
        return result

    from omnigent.runtime import session_stream as runtime_session_stream

    orig_publish = runtime_session_stream.publish
    monkeypatch.setattr(SessionJournalStore, "append", clear_after_append)
    monkeypatch.setattr(
        runtime_session_stream,
        "publish",
        lambda sid, ev: (published_events.append(ev), orig_publish(sid, ev))[1],
    )
    post_ask = await client.post(
        f"{url}/input-requests",
        json={
            "step": "a",
            "idempotency_key": "tool:post-race-ask",
            "questions": [
                {
                    "question": "Orphaned?",
                    "header": "Orphaned",
                    "options": [{"label": "Yes"}, {"label": "No"}],
                }
            ],
        },
        headers=_runner(session_id),
    )
    assert post_append_cleared is True
    assert post_ask.status_code == 400 and "the session has no plan" in post_ask.text
    assert not any(ev.get("type") == "response.elicitation_request" for ev in published_events)


async def test_queued_status_contract_and_workflow_run_counts(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    steps = [
        {"id": "explore", "name": "Explore", "depends_on": []},
        {"id": "deploy", "name": "Deploy", "depends_on": ["explore"]},
    ]
    saved = await client.post(
        "/v1/workflows",
        json={"name": "Queued workflow", "description": "Tests queued count.", "steps": steps},
        headers=_headers(ALICE),
    )
    workflow_id = saved.json()["id"]
    session_id = _session(db_uri, title="Queued run")
    url = f"/v1/sessions/{session_id}/journal"
    assert (
        await client.post(
            url,
            json=_write(
                "plan", {"name": "Queued plan", "steps": steps}, "plan-1", workflow_id=workflow_id
            ),
            headers=_runner(session_id),
        )
    ).status_code == 200

    # Refused without text.
    missing_text = await client.post(
        url,
        json=_write("status", {"status": "queued"}, "q-no-text", step="explore"),
        headers=_runner(session_id),
    )
    assert missing_text.status_code == 400
    assert "text is required for a queued status" in missing_text.text

    # Refused with unfinished prerequisite.
    not_ready = await client.post(
        url,
        json=_write(
            "status",
            {"status": "queued", "text": "Waiting for slot"},
            "q-not-ready",
            step="deploy",
        ),
        headers=_runner(session_id),
    )
    assert not_ready.status_code == 409
    assert "step_not_ready" in not_ready.text and "explore" in not_ready.text

    # Accepted with text once prerequisites are done, writes marker, and counts in workflow runs.
    queued = await client.post(
        url,
        json=_write(
            "status",
            {"status": "queued", "text": "Waiting for deploy window"},
            "q-ok",
            step="explore",
        ),
        headers=_runner(session_id),
    )
    assert queued.status_code == 200, queued.text
    assert queued.json()["content"]["status"] == "queued"
    assert queued.json()["content"]["text"] == "Waiting for deploy window"

    runs = (await client.get(f"/v1/workflows/{workflow_id}/runs", headers=_headers(ALICE))).json()[
        "data"
    ]
    assert runs[0]["progress"] == {
        "total": 2,
        "started": 0,
        "queued": 1,
        "done": 0,
        "needs_input": 0,
        "failed": 0,
    }

    items = SqlAlchemyConversationStore(db_uri).list_items(session_id, limit=50).data
    task_markers = [
        item.data.resource
        for item in items
        if item.type == "resource_event" and item.data.event_type == "session.journal.task"
    ]
    assert [(m.get("status"), m.get("text")) for m in task_markers] == [
        ("queued", "Waiting for deploy window")
    ]

    # Dependent step stays blocked while its prerequisite is queued, then unlocks on done.
    still_blocked = await client.post(
        url,
        json=_write("status", {"status": "started"}, "s-still-blocked", step="deploy"),
        headers=_runner(session_id),
    )
    assert still_blocked.status_code == 409
    assert "step_not_ready" in still_blocked.text and "explore" in still_blocked.text

    finished = await client.post(
        url,
        json=_write(
            "status",
            {"status": "done", "text": "Explore complete"},
            "done-explore",
            step="explore",
        ),
        headers=_runner(session_id),
    )
    assert finished.status_code == 200

    unlocked = await client.post(
        url,
        json=_write(
            "status",
            {"status": "queued", "text": "Waiting for deploy approval"},
            "q-deploy",
            step="deploy",
        ),
        headers=_runner(session_id),
    )
    assert unlocked.status_code == 200, unlocked.text
    assert unlocked.json()["content"]["status"] == "queued"

    runs_after = (
        await client.get(f"/v1/workflows/{workflow_id}/runs", headers=_headers(ALICE))
    ).json()["data"]
    assert runs_after[0]["progress"] == {
        "total": 2,
        "started": 0,
        "queued": 1,
        "done": 1,
        "needs_input": 0,
        "failed": 0,
    }


async def test_journal_dispatches_links_hydration_permissions_and_triage_window(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.runtime import pending_elicitations
    from omnigent.server.routes._sessions.common import _session_status_cache

    parent_id = _session(db_uri, title="Mother coordinator")
    running_child = _session(
        db_uri,
        title="researcher:auth",
        parent_conversation_id=parent_id,
    )
    waiting_child = _session(
        db_uri,
        title="reviewer:api",
        parent_conversation_id=parent_id,
    )
    archived_child = _session(
        db_uri,
        title="coder:old-pass",
        parent_conversation_id=parent_id,
    )
    peer_session = _session(db_uri, title="Peer investigator")
    bobs_session = _session(db_uri, title="Bob secret session", owner=BOB)

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(archived_child, archived=True)
    _session_status_cache[running_child] = "running"

    try:
        # Offer an approval to mother first (30-min triage window): display_count stays 0!
        pending_elicitations.record_publish(
            waiting_child,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "elicit_triage_1",
                "params": {
                    "mode": "form",
                    "message": "Approve command",
                    "triage": {
                        "offerId": "offer_1",
                        "rootSessionId": parent_id,
                        "mode": "answer",
                        "state": "offered",
                    },
                },
            },
        )

        # POST /journal refuses agent-written dispatch kind.
        forbid_kind = await client.post(
            f"/v1/sessions/{parent_id}/journal",
            json={
                "kind": "dispatch",
                "step": "inspect",
                "content": {"session_id": running_child},
                "idempotency_key": "bad-kind",
            },
            headers=_runner(parent_id),
        )
        assert forbid_kind.status_code == 422

        # POST /journal/dispatches checks runner auth, self-link, and unreadable target.
        non_runner = await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={
                "step": "inspect",
                "session_id": running_child,
                "idempotency_key": "d-non-runner",
            },
            headers=_headers(ALICE),
        )
        assert non_runner.status_code == 403

        self_link = await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={"step": "inspect", "session_id": parent_id, "idempotency_key": "d-self"},
            headers=_runner(parent_id),
        )
        assert self_link.status_code == 400
        assert "cannot reference the current session" in self_link.text

        unreadable_dispatch = await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={"step": "inspect", "session_id": bobs_session, "idempotency_key": "d-bob"},
            headers=_runner(parent_id),
        )
        assert unreadable_dispatch.status_code in (403, 404)

        status_self_link = await client.post(
            f"/v1/sessions/{parent_id}/journal",
            json=_write(
                "status",
                {"status": "started", "linked_sessions": [parent_id]},
                "s-self",
                step="inspect",
            ),
            headers=_runner(parent_id),
        )
        assert status_self_link.status_code == 400

        # Valid dispatch entries record omnigent author and replay idempotently.
        d1 = await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={"step": "inspect", "session_id": running_child, "idempotency_key": "d-run"},
            headers=_runner(parent_id),
        )
        assert d1.status_code == 200, d1.text
        assert d1.json()["author"] == {"type": "omnigent"}
        assert d1.json()["kind"] == "dispatch"
        d1_replay = await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={"step": "inspect", "session_id": running_child, "idempotency_key": "d-run"},
            headers=_runner(parent_id),
        )
        assert d1_replay.status_code == 200 and d1_replay.json()["id"] == d1.json()["id"]

        for key, step, sid in (
            ("d-wait", "review", waiting_child),
            ("d-arch", "cleanup", archived_child),
            ("d-peer", "sync", peer_session),
        ):
            r = await client.post(
                f"/v1/sessions/{parent_id}/journal/dispatches",
                json={"step": step, "session_id": sid, "idempotency_key": key},
                headers=_runner(parent_id),
            )
            assert r.status_code == 200, r.text

        # Dashed/bare self-link and malformed linked_sessions IDs are rejected with 400.
        import uuid

        dashed_parent = str(uuid.UUID(parent_id))
        assert (
            await client.post(
                f"/v1/sessions/{parent_id}/journal",
                json={
                    "kind": "status",
                    "step": "inspect",
                    "content": {"status": "started", "linked_sessions": [dashed_parent]},
                    "idempotency_key": "self-dashed-status",
                },
                headers=_runner(parent_id),
            )
        ).status_code == 400
        assert (
            await client.post(
                f"/v1/sessions/{parent_id}/journal",
                json={
                    "kind": "status",
                    "step": "inspect",
                    "content": {"status": "started", "linked_sessions": ["not-a-uuid"]},
                    "idempotency_key": "bad-uuid-status",
                },
                headers=_runner(parent_id),
            )
        ).status_code == 400

        # Explicit empty relink clear preserves empty list without redaction markers.
        assert (
            await client.post(
                f"/v1/sessions/{parent_id}/journal",
                json={
                    "kind": "status",
                    "step": "arch",
                    "content": {"status": "queued", "text": "Cleared", "linked_sessions": []},
                    "idempotency_key": "clear-arch",
                },
                headers=_runner(parent_id),
            )
        ).status_code == 200

        # Legacy malformed ID in stored journal entries never aborts GET /journal with 404.
        from types import SimpleNamespace
        from typing import cast

        from fastapi import Request
        from sqlalchemy import func, select

        from omnigent.db.db_models import SqlSessionJournalEntry, current_workspace_id
        from omnigent.db.enum_codecs import encode_journal_entry_kind
        from omnigent.server.routes._sessions.helpers import _redact_stream_journal_event
        from omnigent.server.session_journal import open_store as open_journal_store

        jstore = open_journal_store(conversations)
        assert jstore is not None
        with jstore._session("inject_malformed_link") as db_sess:
            max_pos = db_sess.execute(
                select(func.max(SqlSessionJournalEntry.position)).where(
                    SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                    SqlSessionJournalEntry.conversation_id == parent_id,
                )
            ).scalar()
            next_pos = (max_pos if max_pos is not None else -1) + 1
            raw_bytes = jstore._encode_contents(['{"session_id":"legacy-bad-id"}'])[0]
            db_sess.add(
                SqlSessionJournalEntry(
                    workspace_id=current_workspace_id(),
                    conversation_id=parent_id,
                    position=next_pos,
                    created_at=0,
                    id="f" * 32,
                    kind=encode_journal_entry_kind("dispatch"),
                    step="legacy",
                    idempotency_key="legacy-bad-1",
                    content=raw_bytes,
                )
            )
            session_journal_store._set_next_position(db_sess, parent_id, next_pos + 1)

        # Grant BOB read access to parent ONLY (not peer_session or Alice's other sessions).
        # Parent child sessions inherit read from parent, while peer_session does NOT.
        SqlAlchemyPermissionStore(db_uri).grant(BOB, parent_id, LEVEL_READ)

        alice_page = (
            await client.get(f"/v1/sessions/{parent_id}/journal", headers=_headers(ALICE))
        ).json()
        linked = alice_page["linked_sessions"]
        assert set(linked) == {running_child, waiting_child, archived_child, peer_session}
        assert linked[running_child]["busy"] is True
        assert linked[archived_child]["archived"] is True
        # While triage.state == "offered", pending_elicitations_count stays 0!
        assert linked[waiting_child]["pending_elicitations_count"] == 0

        # Bob cannot see peer_session in parent_id's hydrated linked_sessions OR entry payloads,
        # while empty clear [] remains intact without redaction markers.
        bob_resp = await client.get(f"/v1/sessions/{parent_id}/journal", headers=_headers(BOB))
        assert bob_resp.status_code == 200, bob_resp.text
        bob_page = bob_resp.json()
        assert peer_session not in bob_page["linked_sessions"]
        assert running_child in bob_page["linked_sessions"]
        assert peer_session not in json.dumps(bob_page["data"])
        peer_entries = [e for e in bob_page["data"] if e["step"] == "sync"]
        assert any(
            e["kind"] == "dispatch" and e["content"] == {"redacted": True} for e in peer_entries
        )
        arch_clear = next(
            e
            for e in bob_page["data"]
            if e["step"] == "arch"
            and e["kind"] == "status"
            and e["content"].get("text") == "Cleared"
        )
        assert arch_clear["content"]["linked_sessions"] == []
        assert "redacted_links" not in arch_clear["content"]

        # Stream delivery redacts unreadable target IDs without mutating the shared event dict.
        fake_req = cast(
            Request,
            SimpleNamespace(headers={}, app=SimpleNamespace(state=SimpleNamespace())),
        )
        perm_store = SqlAlchemyPermissionStore(db_uri)
        stream_dispatch = {
            "type": "session.journal.appended",
            "conversation_id": parent_id,
            "entry": {
                "id": "e1" + "0" * 30,
                "position": 1,
                "kind": "dispatch",
                "step": "peer",
                "content": {"session_id": peer_session},
            },
        }
        stream_status = {
            "type": "session.journal.appended",
            "conversation_id": parent_id,
            "entry": {
                "id": "e2" + "0" * 30,
                "position": 2,
                "kind": "status",
                "step": "peer",
                "content": {
                    "status": "started",
                    "linked_sessions": [running_child, peer_session],
                },
            },
        }
        bob_evt_dispatch = await _redact_stream_journal_event(
            fake_req,
            stream_dispatch,
            user_id=BOB,
            permission_store=perm_store,
            conversation_store=conversations,
        )
        assert bob_evt_dispatch["entry"]["content"] == {"redacted": True}
        assert stream_dispatch["entry"]["content"] == {"session_id": peer_session}
        bob_evt_status = await _redact_stream_journal_event(
            fake_req,
            stream_status,
            user_id=BOB,
            permission_store=perm_store,
            conversation_store=conversations,
        )
        assert bob_evt_status["entry"]["content"]["linked_sessions"] == [running_child]
        assert bob_evt_status["entry"]["content"]["redacted_links"] == 1
        assert stream_status["entry"]["content"]["linked_sessions"] == [
            running_child,
            peer_session,
        ]

        # Once triage passes to the user (or another user-visible card parks), count > 0!
        pending_elicitations.record_publish(
            waiting_child,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "elicit_triage_1",
                "params": {
                    "mode": "form",
                    "message": "Approve command",
                    "triage": {
                        "offerId": "offer_1",
                        "rootSessionId": parent_id,
                        "mode": "answer",
                        "state": "passed",
                    },
                },
            },
        )
        after_pass = (
            await client.get(f"/v1/sessions/{parent_id}/journal", headers=_headers(ALICE))
        ).json()["linked_sessions"]
        assert after_pass[waiting_child]["pending_elicitations_count"] == 1
    finally:
        _session_status_cache.pop(running_child, None)
        pending_elicitations.resolve(waiting_child, "elicit_triage_1")


async def test_journal_linked_sessions_enforce_agent_session_scope(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """Scoped agent requests never write or read linked sessions outside their project scope."""
    from omnigent.runtime import session_stream
    from omnigent.server.feature_flags import resolve_feature_flags
    from tests.server.integration.test_sessions_permissions import _end_stream_via_close

    proj_a = (
        await client.post("/v1/projects", json={"name": "Scope A"}, headers=_headers(ALICE))
    ).json()["id"]
    proj_b = (
        await client.post("/v1/projects", json={"name": "Scope B"}, headers=_headers(ALICE))
    ).json()["id"]
    parent_a = _session(db_uri, owner=ALICE, title="parent-a")
    peer_a = _session(db_uri, owner=ALICE, title="peer-a")
    peer_b = _session(db_uri, owner=ALICE, title="peer-b")
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(parent_a, proj_a)
    conversations.set_conversation_project(peer_a, proj_a)
    conversations.set_conversation_project(peer_b, proj_b)

    assert (
        await client.post(
            f"/v1/sessions/{parent_a}/journal",
            json=_write(
                "plan",
                {
                    "name": "Scoped mother",
                    "steps": [
                        {"id": "same", "name": "Same project", "depends_on": []},
                        {"id": "other", "name": "Other project", "depends_on": []},
                    ],
                },
                "p-scope",
            ),
            headers=_runner(parent_a, ALICE),
        )
    ).status_code == 200
    # Seed links before turning on Factory scope so GET/SSE redaction can be verified on both.
    seed_a = await client.post(
        f"/v1/sessions/{parent_a}/journal/dispatches",
        json={"step": "same", "session_id": peer_a, "idempotency_key": "seed-a"},
        headers=_runner(parent_a, ALICE),
    )
    assert seed_a.status_code == 200, seed_a.text
    seed_b = await client.post(
        f"/v1/sessions/{parent_a}/journal/dispatches",
        json={"step": "other", "session_id": peer_b, "idempotency_key": "seed-b"},
        headers=_runner(parent_a, ALICE),
    )
    assert seed_b.status_code == 200, seed_b.text

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "workflows,factory"})

    # Out-of-scope POST dispatch and POST manual linked_sessions are rejected with 404.
    denied_dispatch = await client.post(
        f"/v1/sessions/{parent_a}/journal/dispatches",
        json={"step": "other", "session_id": peer_b, "idempotency_key": "deny-b"},
        headers=_runner(parent_a, ALICE),
    )
    assert denied_dispatch.status_code == 404
    denied_relink = await client.post(
        f"/v1/sessions/{parent_a}/journal",
        json=_write(
            "status",
            {"status": "started", "linked_sessions": [peer_b]},
            "deny-relink",
            step="other",
        ),
        headers=_runner(parent_a, ALICE),
    )
    assert denied_relink.status_code == 404

    # In-project dispatch still succeeds under Factory scope.
    ok_dispatch = await client.post(
        f"/v1/sessions/{parent_a}/journal/dispatches",
        json={"step": "same", "session_id": peer_a, "idempotency_key": "ok-a"},
        headers=_runner(parent_a, ALICE),
    )
    assert ok_dispatch.status_code == 200, ok_dispatch.text

    # GET /journal redacts peer_b even though ALICE owns both projects.
    scoped_get = await client.get(
        f"/v1/sessions/{parent_a}/journal", headers=_runner(parent_a, ALICE)
    )
    assert scoped_get.status_code == 200, scoped_get.text
    scoped_page = scoped_get.json()
    assert peer_a in scoped_page["linked_sessions"]
    assert peer_b not in scoped_page["linked_sessions"]
    assert peer_b not in json.dumps(scoped_page["data"])
    other_entries = [e for e in scoped_page["data"] if e["step"] == "other"]
    assert other_entries and all(
        e["kind"] == "dispatch" and e["content"] == {"redacted": True} for e in other_entries
    )

    # Real HTTP /stream SSE delivery also redacts peer_b while keeping peer_a intact.
    stream_task = asyncio.create_task(
        client.get(f"/v1/sessions/{parent_a}/stream", headers=_runner(parent_a, ALICE))
    )
    try:
        deadline = time.monotonic() + 5.0
        while not session_stream.has_subscribers(parent_a) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert session_stream.has_subscribers(parent_a), "stream route never subscribed"
        base_entry = ok_dispatch.json()
        session_stream.publish(
            parent_a,
            {"type": "session.journal.appended", "conversation_id": parent_a, "entry": base_entry},
        )
        session_stream.publish(
            parent_a,
            {
                "type": "session.journal.appended",
                "conversation_id": parent_a,
                "entry": {
                    **base_entry,
                    "id": "b" + "0" * 31,
                    "position": base_entry["position"] + 1,
                    "step": "other",
                    "content": {"session_id": peer_b},
                },
            },
        )
        stream_resp = await _end_stream_via_close(parent_a, stream_task)
    finally:
        stream_task.cancel()
        await asyncio.gather(stream_task, return_exceptions=True)

    assert stream_resp.status_code == 200, stream_resp.text
    assert peer_a in stream_resp.text
    assert peer_b not in stream_resp.text
    assert '{"redacted":true}' in stream_resp.text.replace(" ", "")


async def test_step_waits_routes_async_questions_pagination_and_redaction(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from fastapi import Request

    from omnigent.entities import SessionPeerMessage
    from omnigent.server.routes._sessions.helpers import _redact_stream_journal_event
    from omnigent.server.session_journal import project_current_run_step_waits
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from omnigent.stores.session_journal_store import SessionJournalStore

    parent_id = _session(db_uri, owner=ALICE, title="parent-waits")
    peer_id = _session(db_uri, owner=ALICE, title="peer-core")
    other_owner_id = _session(db_uri, owner=BOB, title="bob-session")
    conversations = SqlAlchemyConversationStore(db_uri)
    peer_store = SqlAlchemyPeerMessageStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    journal_store = SessionJournalStore(db_uri)
    app.state.peer_message_store = peer_store
    app.state.scheduled_task_store = task_store

    # Seed plan before testing async-questions pre-create validation.
    assert (
        await client.post(
            f"/v1/sessions/{parent_id}/journal",
            json=_write(
                "plan",
                {
                    "name": "Wait attachments",
                    "steps": [
                        {"id": "confirm", "name": "Confirm", "depends_on": []},
                        {"id": "wait-dur", "name": "Durable timer", "depends_on": []},
                        {"id": "wait-short", "name": "Short timer", "depends_on": []},
                        {"id": "ask-peer", "name": "Ask peer", "depends_on": []},
                        {"id": "peer-dead", "name": "Expired peer", "depends_on": []},
                    ],
                },
                "p-waits",
            ),
            headers=_runner(parent_id, ALICE),
        )
    ).status_code == 200

    # Invalid plan_step returns 400 before creating any detached card.
    bad_step = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Go?"}], "plan_step": "Bad!"},
        headers=_headers(ALICE),
    )
    assert bad_step.status_code == 400
    unknown_step = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Go?"}], "plan_step": "missing"},
        headers=_headers(ALICE),
    )
    assert unknown_step.status_code == 400
    assert conversations.list_detached_cards_for_session(parent_id) == []

    # First attempt with Idempotency-Key fails append after opening card; retry repairs link.
    from omnigent.server.routes.sessions import routes_hooks as hooks_module

    real_append = hooks_module.append_user_card_dispatch
    fail_once = {"flag": True}

    async def flaky_append(*args: Any, **kwargs: Any) -> Any:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient journal error")
        return await real_append(*args, **kwargs)

    monkeypatch.setattr(hooks_module, "append_user_card_dispatch", flaky_append)
    first_card = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Deploy?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-card-1"},
    )
    assert first_card.status_code == 200, first_card.text
    first_body = first_card.json()
    assert first_body["plan_step_linked"] is False
    assert "transient journal error" in first_body["plan_step_link_warning"]

    retried_card = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Deploy?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-card-1"},
    )
    assert retried_card.status_code == 200, retried_card.text
    retry_body = retried_card.json()
    assert retry_body["elicitation_id"] == first_body["elicitation_id"]
    assert retry_body["qid"] == first_body["qid"]
    assert retry_body["plan_step_linked"] is True
    assert len(conversations.list_detached_cards_for_session(parent_id)) == 1
    card_row = conversations.get_detached_card(first_body["elicitation_id"])
    assert card_row is not None and card_row.params["journal_step"] == "confirm"

    # Durable timer (live next_run_at) and non-durable timer (settled + expiry boundary).
    now_s = int(time.time())
    task_id = uuid.uuid4().hex
    task = task_store.create(
        task_id,
        "timer",
        "check",
        "FREQ=MINUTELY;INTERVAL=10",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=parent_id,
        kind="timer",
        first_run_at=now_s + 900,
    )
    dur_dispatch = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-dur",
            "wait_kind": "timer",
            "timer_id": task.id,
            "fire_at": now_s + 300,
            "repeat": True,
            "durable": True,
            "idempotency_key": "disp-dur",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert dur_dispatch.status_code == 200, dur_dispatch.text

    short_dispatch = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_short_1",
            "fire_at": now_s + 60,
            "repeat": False,
            "durable": False,
            "idempotency_key": "disp-short",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert short_dispatch.status_code == 200, short_dispatch.text
    short_result = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatch-results",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_short_1",
            "outcome": "fired",
            "idempotency_key": "res-short",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert short_result.status_code == 200, short_result.text

    # Peer messages: active, expired, and ownership rejection.
    msg_active_id = uuid.uuid4().hex
    msg_dead_id = uuid.uuid4().hex
    msg_foreign_id = uuid.uuid4().hex
    peer_store.create(
        SessionPeerMessage(
            id=msg_active_id,
            sender_session_id=parent_id,
            receiver_session_id=peer_id,
            ref="ref-active",
            text="hi",
            state="queued",
            created_at=now_s,
            updated_at=now_s,
            expires_at=now_s + 3600,
        )
    )
    peer_store.create(
        SessionPeerMessage(
            id=msg_dead_id,
            sender_session_id=parent_id,
            receiver_session_id=peer_id,
            ref="ref-dead",
            text="old",
            state="expired",
            created_at=now_s,
            updated_at=now_s,
            expires_at=now_s - 10,
        )
    )
    peer_store.create(
        SessionPeerMessage(
            id=msg_foreign_id,
            sender_session_id=other_owner_id,
            receiver_session_id=peer_id,
            ref="ref-foreign",
            text="no",
            state="queued",
            created_at=now_s,
            updated_at=now_s,
            expires_at=now_s + 3600,
        )
    )
    bad_owner = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "ask-peer",
            "wait_kind": "peer_message",
            "peer_id": msg_foreign_id,
            "receiver_session_id": peer_id,
            "idempotency_key": "disp-foreign",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert bad_owner.status_code == 400
    assert (
        await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={
                "step": "ask-peer",
                "wait_kind": "peer_message",
                "peer_id": msg_active_id,
                "receiver_session_id": peer_id,
                "idempotency_key": "disp-peer-ok",
            },
            headers=_runner(parent_id, ALICE),
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/v1/sessions/{parent_id}/journal/dispatches",
            json={
                "step": "peer-dead",
                "wait_kind": "peer_message",
                "peer_id": msg_dead_id,
                "receiver_session_id": peer_id,
                "idempotency_key": "disp-peer-dead",
            },
            headers=_runner(parent_id, ALICE),
        )
    ).status_code == 200

    # Push >100 note entries so all waits fall off page 1 (cursor independence).
    for idx in range(105):
        journal_store.append(
            parent_id,
            "note",
            {"body": f"filler {idx}"},
            idempotency_key=f"filler-{idx}",
        )

    page = (
        await client.get(
            f"/v1/sessions/{parent_id}/journal?order=desc&limit=20",
            headers=_headers(ALICE),
        )
    ).json()
    waits = page["step_waits"]
    assert waits["confirm"][0]["active"] is True
    assert waits["confirm"][0]["elicitation_id"] == first_body["elicitation_id"]
    assert waits["wait-dur"][0]["active"] is True
    assert waits["wait-dur"][0]["fire_at"] == task.next_run_at
    assert waits["wait-short"][0]["active"] is False
    assert waits["ask-peer"][0]["active"] is True
    assert waits["ask-peer"][0]["peer_session_id"] == peer_id
    assert waits["peer-dead"][0]["active"] is False
    assert waits["peer-dead"][0]["terminal_state"] == "expired"
    assert peer_id in page["linked_sessions"]

    # After the projection check, delete the card (as answer delivery does) and seed >64
    # sibling idempotency labels: completed identity persists without eviction or reopening.
    import hashlib

    conversations.delete_detached_card(first_body["elicitation_id"])
    conversations.set_labels(
        parent_id,
        {
            f"omnigent.aq_idem.{idx:016x}": json.dumps(
                {
                    "e": f"elicit_{idx:032x}",
                    "q": f"q{idx:06x}",
                    "h": "0" * 32,
                    "s": "confirm",
                    "ok": 1,
                    "at": now_s + idx,
                },
                separators=(",", ":"),
            )
            for idx in range(65)
        },
    )
    after_answer_retry = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Deploy?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-card-1"},
    )
    assert after_answer_retry.status_code == 200, after_answer_retry.text
    assert after_answer_retry.json()["elicitation_id"] == first_body["elicitation_id"]
    assert conversations.get_detached_card(first_body["elicitation_id"]) is None
    mismatch_card = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Different?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-card-1"},
    )
    assert mismatch_card.status_code == 409
    mismatch_step = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Deploy?"}], "plan_step": "wait-dur"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-card-1"},
    )
    assert mismatch_step.status_code == 409

    # Fresh unconfirmed reservation (ok=0, no card) returns 409 without creating a card;
    # stale abandoned reservation recovers via CAS takeover and links the step.
    pending_digest = hashlib.sha256(f"{parent_id}:idem-pending".encode()).hexdigest()
    pending_hash = hashlib.sha256(
        json.dumps(
            {
                "questions": [
                    {"question": "Slow?", "header": "", "options": [], "multiSelect": False}
                ],
                "context": None,
                "plan_step": "confirm",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:32]
    conversations.set_labels(
        parent_id,
        {
            f"omnigent.aq_idem.{pending_digest[:16]}": json.dumps(
                {
                    "e": f"elicit_{pending_digest[:32]}",
                    "q": f"q{pending_digest[:6]}",
                    "h": pending_hash,
                    "s": "confirm",
                    "ok": 0,
                    "at": int(time.time()),
                },
                separators=(",", ":"),
            )
        },
    )
    in_progress = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Slow?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-pending"},
    )
    assert in_progress.status_code == 409
    assert "still in progress" in in_progress.text
    assert conversations.get_detached_card(f"elicit_{pending_digest[:32]}") is None

    stale_digest = hashlib.sha256(f"{parent_id}:idem-stale".encode()).hexdigest()
    stale_hash = hashlib.sha256(
        json.dumps(
            {
                "questions": [
                    {"question": "Recovered?", "header": "", "options": [], "multiSelect": False}
                ],
                "context": None,
                "plan_step": "confirm",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:32]
    conversations.set_labels(
        parent_id,
        {
            f"omnigent.aq_idem.{stale_digest[:16]}": json.dumps(
                {
                    "e": f"elicit_{stale_digest[:32]}",
                    "q": f"q{stale_digest[:6]}",
                    "h": stale_hash,
                    "s": "confirm",
                    "ok": 0,
                    "at": int(time.time()) - 60,
                },
                separators=(",", ":"),
            )
        },
    )
    recovered = await client.post(
        f"/v1/sessions/{parent_id}/async-questions",
        json={"questions": [{"question": "Recovered?"}], "plan_step": "confirm"},
        headers={**_headers(ALICE), "Idempotency-Key": "idem-stale"},
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["plan_step_linked"] is True
    assert conversations.get_detached_card(f"elicit_{stale_digest[:32]}") is not None

    # Direct projection checks non-durable timer grace boundary (fire_at + 30).
    journal_store.append(
        parent_id,
        "dispatch",
        {
            "wait_kind": "timer",
            "timer_id": "timer_unsettled",
            "fire_at": now_s,
            "repeat": False,
            "durable": False,
        },
        idempotency_key="disp-unsettled",
        step="wait-short",
    )
    at_grace = project_current_run_step_waits(
        journal_store, conversations, peer_store, task_store, parent_id, now_s + 30
    )
    past_grace = project_current_run_step_waits(
        journal_store, conversations, peer_store, task_store, parent_id, now_s + 31
    )
    assert any(w.id == "timer_unsettled" and w.active for w in at_grace["wait-short"])
    assert any(w.id == "timer_unsettled" and not w.active for w in past_grace["wait-short"])

    # Repeating non-durable timer refresh updates fire_at label in place without new journal rows.
    rep_first = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_rep_1",
            "fire_at": now_s + 20,
            "repeat": True,
            "durable": False,
            "idempotency_key": "disp-rep-init",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert rep_first.status_code == 200, rep_first.text
    count_before = len(journal_store.current_run_wait_entries(parent_id))
    rep_tick = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_rep_1",
            "fire_at": now_s + 80,
            "repeat": True,
            "durable": False,
            "idempotency_key": "disp-rep-init:tick:1",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert rep_tick.status_code == 200, rep_tick.text
    assert len(journal_store.current_run_wait_entries(parent_id)) == count_before
    rep_proj = project_current_run_step_waits(
        journal_store, conversations, peer_store, task_store, parent_id, now_s + 30
    )
    assert any(
        w.id == "timer_rep_1" and w.active and w.fire_at == now_s + 80
        for w in rep_proj["wait-short"]
    )
    # Out-of-order older deadline never regresses the stored deadline; exact retry is 200;
    # reusing the refresh idempotency_key with a different fire_at returns 400.
    rep_older = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_rep_1",
            "fire_at": now_s + 40,
            "repeat": True,
            "durable": False,
            "idempotency_key": "disp-rep-init:tick:0",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert rep_older.status_code == 200, rep_older.text
    rep_replay = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_rep_1",
            "fire_at": now_s + 80,
            "repeat": True,
            "durable": False,
            "idempotency_key": "disp-rep-init:tick:1",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert rep_replay.status_code == 200, rep_replay.text
    rep_mismatch = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "wait-short",
            "wait_kind": "timer",
            "timer_id": "timer_rep_1",
            "fire_at": now_s + 95,
            "repeat": True,
            "durable": False,
            "idempotency_key": "disp-rep-init:tick:1",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert rep_mismatch.status_code == 400
    rep_after = project_current_run_step_waits(
        journal_store, conversations, peer_store, task_store, parent_id, now_s + 30
    )
    assert any(
        w.id == "timer_rep_1" and w.active and w.fire_at == now_s + 80
        for w in rep_after["wait-short"]
    )

    # Reusing the original dispatch idempotency_key with a different valid step returns 400.
    bad_retry = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json={
            "step": "confirm",
            "wait_kind": "peer_message",
            "peer_id": msg_active_id,
            "receiver_session_id": peer_id,
            "idempotency_key": "disp-peer-ok",
        },
        headers=_runner(parent_id, ALICE),
    )
    assert bad_retry.status_code == 400
    assert "different dispatch entry" in bad_retry.text

    # Bob granted READ on parent only: peer_session_id is redacted in step_waits and SSE stream.
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.grant(BOB, parent_id, LEVEL_READ)
    bob_page = (
        await client.get(
            f"/v1/sessions/{parent_id}/journal?order=desc&limit=20",
            headers=_headers(BOB),
        )
    ).json()
    assert bob_page["step_waits"]["ask-peer"][0]["peer_session_id"] is None
    assert peer_id not in bob_page["linked_sessions"]
    fake_req = cast(
        Request,
        SimpleNamespace(headers={}, app=SimpleNamespace(state=SimpleNamespace())),
    )
    bob_sse = await _redact_stream_journal_event(
        fake_req,
        {
            "type": "session.journal.appended",
            "conversation_id": parent_id,
            "entry": {
                "id": "p" + "0" * 31,
                "position": 999,
                "kind": "dispatch",
                "step": "ask-peer",
                "content": {
                    "wait_kind": "peer_message",
                    "peer_id": msg_active_id,
                    "receiver_session_id": peer_id,
                },
            },
        },
        user_id=BOB,
        permission_store=perm_store,
        conversation_store=conversations,
    )
    assert bob_sse["entry"]["content"] == {"wait_kind": "peer_message", "redacted": True}

    # An old runner tick cannot attach its timer to a replacement step with the same id.
    snapshot = journal_store.current_run_plan_snapshot(parent_id)
    assert snapshot is not None
    steps = snapshot.plan.content["steps"]
    next(item for item in steps if item["id"] == "wait-short")["goal"] = "New goal"
    journal_store.append(
        parent_id,
        "plan",
        {"name": "Wait attachments", "steps": steps},
        idempotency_key="change-goal",
    )
    tick = {
        **json.loads(rep_tick.request.content),
        "idempotency_key": "dispatch:timer:timer_rep_1:tick:2",
    }
    stale_tick = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json=tick,
        headers=_runner(parent_id, ALICE),
    )
    assert stale_tick.status_code == 400
    assert all(
        item.step != "wait-short" for item in journal_store.current_run_wait_entries(parent_id)
    )
    restarted = await client.post(
        f"/v1/sessions/{parent_id}/journal",
        json=_write("plan", {"clear": True}, "clear-waits"),
        headers=_runner(parent_id, ALICE),
    )
    assert restarted.status_code == 200
    journal_store.append(
        parent_id,
        "plan",
        {"name": "New work", "steps": [{"id": "wait-short", "name": "Replacement"}]},
        idempotency_key="new-work",
    )
    stale_tick = await client.post(
        f"/v1/sessions/{parent_id}/journal/dispatches",
        json=tick,
        headers=_runner(parent_id, ALICE),
    )
    assert stale_tick.status_code == 400
    assert journal_store.current_run_wait_entries(parent_id) == []


async def test_durable_timer_cancel_settles_plan_step_wait(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime import session_stream
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    app = _build_app(db_uri, tmp_path, workflows=True, timers=True)
    for user in (ALICE, BOB):
        _make_user(db_uri, user)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    app.state.scheduled_task_store = task_store
    app.state.peer_message_store = SqlAlchemyPeerMessageStore(db_uri)
    session_id = _session(db_uri, owner=ALICE, title="timer-cancel-parent")
    now_s = int(time.time())
    task = task_store.create(
        uuid.uuid4().hex,
        "timer",
        "check",
        "FREQ=MINUTELY;INTERVAL=10",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=session_id,
        kind="timer",
        first_run_at=now_s + 600,
    )
    events: list[dict[str, object]] = []
    real_publish = session_stream.publish

    def capture_publish(cid: str, evt: dict[str, object]) -> None:
        if cid == session_id:
            events.append(evt)
        real_publish(cid, evt)

    monkeypatch.setattr(session_stream, "publish", capture_publish)
    max_step = "s" * 64
    async with _serve(app, mock_llm, tmp_path) as client:
        assert (
            await client.post(
                f"/v1/sessions/{session_id}/journal",
                json=_write(
                    "plan",
                    {
                        "name": "Cancel test",
                        "steps": [{"id": max_step, "name": "Wait", "depends_on": []}],
                    },
                    "p-cancel",
                ),
                headers=_runner(session_id, ALICE),
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/v1/sessions/{session_id}/journal/dispatches",
                json={
                    "step": max_step,
                    "wait_kind": "timer",
                    "timer_id": task.id,
                    "fire_at": now_s + 600,
                    "repeat": False,
                    "durable": True,
                    "idempotency_key": "disp-dur-cancel",
                },
                headers=_runner(session_id, ALICE),
            )
        ).status_code == 200
        deleted = await client.delete(
            f"/v1/sessions/{session_id}/timers/{task.id}",
            headers=_headers(ALICE),
        )
        assert deleted.status_code == 200, deleted.text
        page = (
            await client.get(
                f"/v1/sessions/{session_id}/journal?order=desc&limit=10",
                headers=_headers(ALICE),
            )
        ).json()
        assert page["step_waits"][max_step][0]["active"] is False
        assert page["step_waits"][max_step][0]["durable"] is True
        assert any(
            evt.get("type") == "session.journal.appended"
            and isinstance(evt.get("entry"), dict)
            and evt["entry"].get("kind") == "dispatch_result"
            for evt in events
        )
