"""End-to-end write-seam, project-move, and route tests for per-project usage rollup."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlProject,
    SqlSessionPermission,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.llms.context_window import ModelPricing
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes._sessions.orchestration import (
    _accumulate_session_usage,
    _persist_native_cumulative_usage,
)
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.stores.usage_hours_store import (
    UsageHoursRecorder,
    UsageHoursStore,
    configure_usage_hours,
)
from omnigent.stores.usage_project_rollup_store import (
    UsageProjectRollupRecorder,
    UsageProjectRollupStore,
    configure_usage_project_rollup,
)

_OWNER = "alice@example.test"


@pytest.fixture()
def project_rollup(db_uri: str):
    store = UsageProjectRollupStore(db_uri)
    configure_usage_project_rollup(UsageProjectRollupRecorder(store))
    yield store
    configure_usage_project_rollup(None)


def _create_project(db_uri: str, *, owner: str = _OWNER, name: str = "demo") -> str:
    proj_id = uuid.uuid4().hex
    engine = get_or_create_engine(db_uri)
    now = 1_800_000_000
    with Session(engine) as session, session.begin():
        session.add(
            SqlProject(
                id=proj_id,
                user_id=owner,
                name=name,
                created_at=now,
                updated_at=now,
            )
        )
    return proj_id


def _create_session(
    db_uri: str,
    *,
    owner: str | None = _OWNER,
    project_id: str | None = None,
    parent_id: str | None = None,
    root_id: str | None = None,
) -> str:
    conv_id = uuid.uuid4().hex
    engine = get_or_create_engine(db_uri)
    now = 1_800_000_000
    with Session(engine) as session, session.begin():
        session.add(
            SqlConversation(
                id=conv_id,
                parent_conversation_id=parent_id,
                root_conversation_id=root_id or conv_id,
                title="usage-test",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            SqlConversationMetadata(
                id=conv_id,
                kind=2 if parent_id is not None else 1,
                project_id=project_id,
            )
        )
        if owner is not None:
            session.add(SqlSessionPermission(user_id=owner, conversation_id=conv_id, level=4))
    return conv_id


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _patch_price(monkeypatch: pytest.MonkeyPatch, pricing: ModelPricing) -> None:
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda *args, **kwargs: pricing,
    )


def _sum_session_usage(
    store: SqlAlchemyConversationStore, conv_ids: list[str]
) -> dict[str, float]:
    totals = {
        "cost_usd": 0.0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }
    for conv_id in conv_ids:
        conv = store.get_conversation(conv_id)
        assert conv is not None
        usage = conv.session_usage or {}
        totals["cost_usd"] += float(usage.get("total_cost_usd", 0.0) or 0.0)
        totals["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
        totals["cached_tokens"] += int(usage.get("cache_read_input_tokens", 0) or 0)
        totals["cache_write_tokens"] += int(usage.get("cache_creation_input_tokens", 0) or 0)
        totals["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
        totals["total_tokens"] += int(usage.get("total_tokens", 0) or 0)
    return totals


def test_relay_usage_write_matches_session_usage_sums(
    db_uri: str,
    project_rollup: UsageProjectRollupStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(
            input_per_token=2.0 / 1_000_000,
            output_per_token=10.0 / 1_000_000,
            cache_read_per_token=0.2 / 1_000_000,
            cache_write_per_token=2.5 / 1_000_000,
        ),
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    proj_a = _create_project(db_uri, name="proj-a")
    proj_b = _create_project(db_uri, name="proj-b")

    sess_a1 = _create_session(db_uri, project_id=proj_a)
    # Sub-agent with project_id=None inherits root's project_id.
    sess_a_sub = _create_session(
        db_uri, owner=None, project_id=None, parent_id=sess_a1, root_id=sess_a1
    )
    sess_b1 = _create_session(db_uri, project_id=proj_b)
    sess_unfiled = _create_session(db_uri, project_id=None)

    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 1000,
                "output_tokens": 200,
                "total_tokens": 1500,
                "cache_read_input_tokens": 250,
                "cache_creation_input_tokens": 50,
            }
        },
        sess_a1,
        conv_store,
    )
    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 500,
                "output_tokens": 100,
                "total_tokens": 600,
            }
        },
        sess_a1,
        conv_store,
    )
    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-haiku-4-5",
                "input_tokens": 400,
                "output_tokens": 80,
                "total_tokens": 480,
            }
        },
        sess_a_sub,
        conv_store,
    )
    _accumulate_session_usage(
        {
            "usage": {
                "model": "gpt-5",
                "input_tokens": 2000,
                "output_tokens": 400,
                "total_tokens": 2400,
            }
        },
        sess_b1,
        conv_store,
    )
    _accumulate_session_usage(
        {
            "usage": {
                "model": "gpt-5",
                "input_tokens": 300,
                "output_tokens": 50,
                "total_tokens": 350,
            }
        },
        sess_unfiled,
        conv_store,
    )

    summaries, truncated = project_rollup.summarize_by_project(_OWNER)
    assert truncated is False
    by_proj = {item.project_id: item for item in summaries}
    assert set(by_proj) == {proj_a, proj_b, ""}

    expected_a = _sum_session_usage(conv_store, [sess_a1, sess_a_sub])
    expected_b = _sum_session_usage(conv_store, [sess_b1])
    expected_unfiled = _sum_session_usage(conv_store, [sess_unfiled])

    for project_id, expected in (
        (proj_a, expected_a),
        (proj_b, expected_b),
        ("", expected_unfiled),
    ):
        actual = by_proj[project_id]
        assert actual.cost_usd == pytest.approx(expected["cost_usd"])
        assert actual.input_tokens == expected["input_tokens"]
        assert actual.cached_tokens == expected["cached_tokens"]
        assert actual.cache_write_tokens == expected["cache_write_tokens"]
        assert actual.output_tokens == expected["output_tokens"]
        assert actual.total_tokens == expected["total_tokens"]

    assert by_proj[proj_a].models["claude-sonnet-4-5"].sessions == 1
    assert by_proj[proj_a].models["claude-haiku-4-5"].sessions == 1


def test_native_usage_write_matches_session_usage_sums(
    db_uri: str,
    project_rollup: UsageProjectRollupStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=5.0 / 1_000_000),
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    proj_a = _create_project(db_uri, name="native-proj")
    sess_flat = _create_session(db_uri, project_id=proj_a)
    sess_by_model = _create_session(db_uri, project_id=proj_a)

    # Flat cumulative native report + replay (lower report must not double-count).
    _persist_native_cumulative_usage(
        sess_flat,
        {
            "model": "gpt-5",
            "cumulative_input_tokens": 1000,
            "cumulative_cache_read_input_tokens": 200,
            "cumulative_cache_creation_input_tokens": 100,
            "cumulative_output_tokens": 300,
            "cumulative_total_tokens": 1600,
            "cumulative_cost_usd": 0.42,
        },
        conv_store,
    )
    _persist_native_cumulative_usage(
        sess_flat,
        {
            "model": "gpt-5",
            "cumulative_input_tokens": 800,
            "cumulative_cache_read_input_tokens": 100,
            "cumulative_cache_creation_input_tokens": 50,
            "cumulative_output_tokens": 200,
            "cumulative_total_tokens": 1150,
            "cumulative_cost_usd": 0.30,
        },
        conv_store,
    )
    _persist_native_cumulative_usage(
        sess_flat,
        {
            "model": "gpt-5",
            "cumulative_input_tokens": 1500,
            "cumulative_cache_read_input_tokens": 300,
            "cumulative_cache_creation_input_tokens": 100,
            "cumulative_output_tokens": 500,
            "cumulative_total_tokens": 2400,
            "cumulative_cost_usd": 0.70,
        },
        conv_store,
    )

    # Claude-style per-model cumulative tokens.
    _persist_native_cumulative_usage(
        sess_by_model,
        {
            "model": "claude-sonnet-4-5",
            "cumulative_cost_usd": 0.55,
            "cumulative_input_tokens": 900,
            "cumulative_output_tokens": 200,
            "cumulative_total_tokens": 1100,
            "cumulative_tokens_by_model": {
                "claude-sonnet-4-5": {
                    "input_tokens": 700,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 150,
                    "total_tokens": 850,
                },
                "claude-haiku-4-5": {
                    "input_tokens": 200,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 50,
                    "total_tokens": 250,
                },
            },
        },
        conv_store,
    )

    [summary], truncated = project_rollup.summarize_by_project(_OWNER, project_id=proj_a)
    assert truncated is False
    expected = _sum_session_usage(conv_store, [sess_flat, sess_by_model])
    assert summary.cost_usd == pytest.approx(expected["cost_usd"])
    assert summary.input_tokens == expected["input_tokens"]
    assert summary.cached_tokens == expected["cached_tokens"]
    assert summary.cache_write_tokens == expected["cache_write_tokens"]
    assert summary.output_tokens == expected["output_tokens"]
    assert summary.total_tokens == expected["total_tokens"]
    assert set(summary.models) == {"gpt-5", "claude-sonnet-4-5", "claude-haiku-4-5"}
    assert summary.models["gpt-5"].sessions == 1
    assert summary.models["claude-sonnet-4-5"].sessions == 1
    assert summary.models["claude-haiku-4-5"].sessions == 1


def test_project_move_keeps_prior_project_rollup_and_attributes_new_turns(
    db_uri: str,
    project_rollup: UsageProjectRollupStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=2.0 / 1_000_000),
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    proj_a = _create_project(db_uri, name="origin-proj")
    proj_b = _create_project(db_uri, name="dest-proj")
    sess = _create_session(db_uri, project_id=proj_a)

    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 1000,
                "output_tokens": 500,
                "total_tokens": 1500,
            }
        },
        sess,
        conv_store,
    )
    conv_store.set_conversation_project(sess, proj_b)
    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 2000,
                "output_tokens": 1000,
                "total_tokens": 3000,
            }
        },
        sess,
        conv_store,
    )

    summaries, _ = project_rollup.summarize_by_project(_OWNER)
    by_proj = {item.project_id: item for item in summaries}
    assert set(by_proj) == {proj_a, proj_b}
    assert by_proj[proj_a].total_tokens == 1500
    assert by_proj[proj_a].sessions == 1
    assert by_proj[proj_b].total_tokens == 3000
    assert by_proj[proj_b].sessions == 1

    expected = _sum_session_usage(conv_store, [sess])
    combined_cost = by_proj[proj_a].cost_usd + by_proj[proj_b].cost_usd
    assert combined_cost == pytest.approx(expected["cost_usd"])
    assert by_proj[proj_a].total_tokens + by_proj[proj_b].total_tokens == expected["total_tokens"]


def test_project_rollup_records_when_usage_hours_disabled(
    db_uri: str,
    project_rollup: UsageProjectRollupStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )
    configure_usage_hours(UsageHoursRecorder(UsageHoursStore(db_uri), enabled=False))
    try:
        conv_store = SqlAlchemyConversationStore(db_uri)
        proj = _create_project(db_uri, name="enabled-check")
        sess = _create_session(db_uri, project_id=proj)
        _accumulate_session_usage(
            {
                "usage": {
                    "model": "claude-sonnet-4-5",
                    "input_tokens": 500,
                    "output_tokens": 500,
                    "total_tokens": 1000,
                }
            },
            sess,
            conv_store,
        )
        rows, _ = project_rollup.list_days(_OWNER, project_id=proj)
        assert len(rows) == 1
        assert rows[0].total_tokens == 1000
    finally:
        configure_usage_hours(None)


def test_project_rollup_store_failure_does_not_fail_turn(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )

    class _BoomStore(UsageProjectRollupStore):
        def add_turn(self, *args, **kwargs) -> None:
            raise RuntimeError("boom")

    configure_usage_project_rollup(UsageProjectRollupRecorder(_BoomStore(db_uri)))
    try:
        conv_store = SqlAlchemyConversationStore(db_uri)
        proj = _create_project(db_uri, name="boom-proj")
        sess = _create_session(db_uri, project_id=proj)
        cost = _accumulate_session_usage(
            {
                "usage": {
                    "model": "claude-sonnet-4-5",
                    "input_tokens": 100,
                    "output_tokens": 100,
                    "total_tokens": 200,
                }
            },
            sess,
            conv_store,
        )
        assert cost == pytest.approx(0.0002)
        conv = conv_store.get_conversation(sess)
        assert conv is not None
        assert (conv.session_usage or {}).get("total_tokens") == 200
    finally:
        configure_usage_project_rollup(None)


def test_project_usage_route_reads_rollup_without_scanning_conversations(db_uri: str) -> None:
    rollup_store = UsageProjectRollupStore(db_uri)
    task_store = TaskBoardStore(db_uri)
    proj = _create_project(db_uri, owner=RESERVED_USER_LOCAL, name="route-proj")
    rollup_store.add_turn(
        RESERVED_USER_LOCAL,
        proj,
        _today(),
        "claude-sonnet-4-5",
        "s1",
        input_tokens=400,
        cached_tokens=50,
        cache_write_tokens=10,
        output_tokens=140,
        total_tokens=600,
        cost_usd=0.18,
    )

    app = FastAPI()
    app.include_router(
        create_task_board_router(
            task_store,
            auth_provider=None,
            native_attention=False,
            project_usage_store=rollup_store,
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    engine = get_or_create_engine(db_uri)
    executed: list[str] = []

    def _on_sql(_conn, _cursor, statement, _params, _context, _many):
        executed.append(statement.lower())

    event.listen(engine, "before_cursor_execute", _on_sql)
    try:
        response = client.get(
            "/v1/me/tasks/project-usage",
            params={"project": proj, "from": _today(), "to": _today()},
        )
    finally:
        event.remove(engine, "before_cursor_execute", _on_sql)

    assert response.status_code == 200
    payload = response.json()
    assert payload["truncated"] is False
    assert len(payload["projects"]) == 1
    entry = payload["projects"][0]
    assert entry["project_id"] == proj
    assert entry["cost_usd"] == pytest.approx(0.18)
    assert entry["total_tokens"] == 600
    assert entry["sessions"] == 1
    assert entry["models"]["claude-sonnet-4-5"]["cost_usd"] == pytest.approx(0.18)
    assert all("conversations" not in sql for sql in executed)

    bad = client.get("/v1/me/tasks/project-usage", params={"from": "not-a-date"})
    assert bad.status_code == 422


def test_project_usage_route_denies_unauthenticated_cross_owner_and_tasks_key(
    db_uri: str,
) -> None:
    from omnigent.server.auth import UnifiedAuthProvider, scope_allows

    rollup_store = UsageProjectRollupStore(db_uri)
    task_store = TaskBoardStore(db_uri)
    proj = _create_project(db_uri, owner=_OWNER, name="private-proj")
    rollup_store.add_turn(
        _OWNER,
        proj,
        _today(),
        "claude-sonnet-4-5",
        "s1",
        input_tokens=100,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=50,
        total_tokens=150,
        cost_usd=0.05,
    )
    app = FastAPI()
    app.include_router(
        create_task_board_router(
            task_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            native_attention=False,
            project_usage_store=rollup_store,
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    # Unauthenticated caller is denied.
    from omnigent.errors import ErrorCode, OmnigentError

    with pytest.raises(OmnigentError, match="Authentication required") as exc_info:
        client.get("/v1/me/tasks/project-usage")
    assert exc_info.value.code == ErrorCode.UNAUTHORIZED
    # Different authenticated user never sees another owner's project rollup.
    other_resp = client.get(
        "/v1/me/tasks/project-usage", headers={"X-Forwarded-Email": "bob@example.test"}
    )
    assert other_resp.status_code == 200
    assert other_resp.json() == {"projects": [], "truncated": False}
    # Task-source API keys must not read LLM cost rollups.
    assert scope_allows("tasks", "GET", "/v1/me/tasks/project-usage") is False


def test_create_app_wires_project_usage_rollup_and_route(db_uri: str, tmp_path) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server import app as server_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.usage_project_rollup_store import usage_project_rollup_recorder

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = server_app.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        server_config={"task_board": {"enabled": True}},
    )
    try:
        assert usage_project_rollup_recorder() is not None
        client = TestClient(app)
        resp = client.get("/v1/me/tasks/project-usage")
        assert resp.status_code == 200
        assert resp.json() == {"projects": [], "truncated": False}
    finally:
        configure_usage_project_rollup(None)
