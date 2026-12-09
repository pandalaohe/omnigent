"""End-to-end write-seam, project-move, and route tests for per-project usage rollup."""

from __future__ import annotations

import threading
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
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore

_OWNER = "alice@example.test"


def _make_conv_store(
    db_uri: str, rollup_store: UsageProjectRollupStore | None = None
) -> tuple[SqlAlchemyConversationStore, UsageProjectRollupStore]:
    store = SqlAlchemyConversationStore(db_uri)
    rollup = rollup_store if rollup_store is not None else UsageProjectRollupStore(db_uri)
    store.project_usage_store = rollup
    return store, rollup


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
    """Sum persisted ``session_usage`` counters (Claude native uses ``native_tokens_by_model``)."""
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
        native_by_model = usage.get("native_tokens_by_model")
        if isinstance(native_by_model, dict) and native_by_model:
            for counts in native_by_model.values():
                if not isinstance(counts, dict):
                    continue
                totals["input_tokens"] += int(counts.get("input_tokens", 0) or 0)
                totals["cached_tokens"] += int(counts.get("cached_tokens", 0) or 0)
                totals["cache_write_tokens"] += int(counts.get("cache_write_tokens", 0) or 0)
                totals["output_tokens"] += int(counts.get("output_tokens", 0) or 0)
                totals["total_tokens"] += int(counts.get("total_tokens", 0) or 0)
        else:
            totals["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
            totals["cached_tokens"] += int(usage.get("cache_read_input_tokens", 0) or 0)
            totals["cache_write_tokens"] += int(usage.get("cache_creation_input_tokens", 0) or 0)
            totals["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
            totals["total_tokens"] += int(usage.get("total_tokens", 0) or 0)
    return totals


def test_relay_usage_write_matches_session_usage_sums(
    db_uri: str,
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
    conv_store, project_rollup = _make_conv_store(db_uri)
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

    assert by_proj[proj_a].session_days == 2
    assert by_proj[proj_a].models["claude-sonnet-4-5"].session_days == 1
    assert by_proj[proj_a].models["claude-haiku-4-5"].session_days == 1


def test_native_usage_write_matches_session_usage_sums(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=5.0 / 1_000_000),
    )
    conv_store, project_rollup = _make_conv_store(db_uri)
    proj_a = _create_project(db_uri, name="native-proj")
    sess_flat = _create_session(db_uri, project_id=proj_a)
    sess_by_model = _create_session(db_uri, project_id=proj_a)

    # Flat cumulative native report (Codex/Pi shape) + lower replay must not double-count.
    _persist_native_cumulative_usage(
        sess_flat,
        {
            "model": "gpt-5",
            "cumulative_input_tokens": 1000,
            "cumulative_cache_read_input_tokens": 200,
            "cumulative_output_tokens": 300,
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
            "cumulative_output_tokens": 200,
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
            "cumulative_output_tokens": 500,
            "cumulative_cost_usd": 0.70,
        },
        conv_store,
    )

    # Actual Claude native forwarder payload: per-model cumulative tokens, no flat counters.
    _persist_native_cumulative_usage(
        sess_by_model,
        {
            "model": "claude-sonnet-4-5",
            "cumulative_cost_usd": 0.55,
            "cumulative_tokens_by_model": {
                "claude-sonnet-4-5": {
                    "input_tokens": 700,
                    "cached_tokens": 120,
                    "cache_write_tokens": 30,
                    "output_tokens": 150,
                    "total_tokens": 1000,
                },
                "claude-haiku-4-5": {
                    "input_tokens": 200,
                    "cached_tokens": 40,
                    "cache_write_tokens": 10,
                    "output_tokens": 50,
                    "total_tokens": 300,
                },
            },
        },
        conv_store,
    )
    claude_conv = conv_store.get_conversation(sess_by_model)
    assert claude_conv is not None
    assert "input_tokens" not in (claude_conv.session_usage or {})

    [summary], truncated = project_rollup.summarize_by_project(_OWNER, project_id=proj_a)
    assert truncated is False
    expected = _sum_session_usage(conv_store, [sess_flat, sess_by_model])
    assert summary.cost_usd == pytest.approx(expected["cost_usd"])
    assert summary.input_tokens == expected["input_tokens"]
    assert summary.cached_tokens == expected["cached_tokens"]
    assert summary.cache_write_tokens == expected["cache_write_tokens"]
    assert summary.output_tokens == expected["output_tokens"]
    assert summary.total_tokens == expected["total_tokens"]
    # Two distinct sessions on one UTC day, even though sess_by_model used two models.
    assert summary.session_days == 2
    assert set(summary.models) == {"gpt-5", "claude-sonnet-4-5", "claude-haiku-4-5"}
    assert summary.models["gpt-5"].session_days == 1
    assert summary.models["claude-sonnet-4-5"].session_days == 1
    assert summary.models["claude-haiku-4-5"].session_days == 1


def test_project_move_keeps_prior_project_rollup_and_attributes_new_turns(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=2.0 / 1_000_000),
    )
    conv_store, project_rollup = _make_conv_store(db_uri)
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
    assert by_proj[proj_a].session_days == 1
    assert by_proj[proj_b].total_tokens == 3000
    assert by_proj[proj_b].session_days == 1

    expected = _sum_session_usage(conv_store, [sess])
    combined_cost = by_proj[proj_a].cost_usd + by_proj[proj_b].cost_usd
    assert combined_cost == pytest.approx(expected["cost_usd"])
    assert by_proj[proj_a].total_tokens + by_proj[proj_b].total_tokens == expected["total_tokens"]


def test_shared_child_attributes_to_root_owner_only_not_grantee(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read/edit share on a child without its own owner grant must not steal attribution."""
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )
    conv_store, project_rollup = _make_conv_store(db_uri)
    proj_secret = _create_project(db_uri, owner=_OWNER, name="secret-proj")
    root = _create_session(db_uri, owner=_OWNER, project_id=proj_secret)
    child = _create_session(db_uri, owner=None, project_id=None, parent_id=root, root_id=root)
    # Grant a non-owner collaborator (EDIT = level 2) directly on the child session.
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session, session.begin():
        session.add(
            SqlSessionPermission(user_id="bob@example.test", conversation_id=child, level=2)
        )

    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 600,
                "output_tokens": 400,
                "total_tokens": 1000,
            }
        },
        child,
        conv_store,
    )

    alice_summaries, _ = project_rollup.summarize_by_project(_OWNER)
    assert len(alice_summaries) == 1
    assert alice_summaries[0].project_id == proj_secret
    assert alice_summaries[0].total_tokens == 1000
    bob_summaries, _ = project_rollup.summarize_by_project("bob@example.test")
    assert bob_summaries == []


def test_concurrent_native_reports_and_mid_write_project_move(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent native reports serialize under the row lock and use committed project_id."""
    conv_store, project_rollup = _make_conv_store(db_uri)
    proj_a = _create_project(db_uri, name="before-move")
    proj_b = _create_project(db_uri, name="after-move")
    sess = _create_session(db_uri, project_id=proj_a)

    # Race two identical native cumulative reports across threads.
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            barrier.wait()
            _persist_native_cumulative_usage(
                sess,
                {
                    "model": "claude-sonnet-4-5",
                    "cumulative_cost_usd": 1.0,
                    "cumulative_tokens_by_model": {
                        "claude-sonnet-4-5": {
                            "input_tokens": 1000,
                            "cached_tokens": 0,
                            "cache_write_tokens": 0,
                            "output_tokens": 200,
                            "total_tokens": 1200,
                        }
                    },
                },
                conv_store,
            )
        except Exception as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []

    [summary], _ = project_rollup.summarize_by_project(_OWNER, project_id=proj_a)
    assert summary.cost_usd == pytest.approx(1.0)
    assert summary.total_tokens == 1200

    # Simulate a project move committed after initial get_conversation and before the lock.
    orig_get = conv_store.get_conversation
    moved = {"done": False}

    def _get_then_move(cid: str):
        conv = orig_get(cid)
        if cid == sess and not moved["done"]:
            moved["done"] = True
            conv_store.set_conversation_project(sess, proj_b)
        return conv

    monkeypatch.setattr(conv_store, "get_conversation", _get_then_move)
    _persist_native_cumulative_usage(
        sess,
        {
            "model": "claude-sonnet-4-5",
            "cumulative_cost_usd": 1.5,
            "cumulative_tokens_by_model": {
                "claude-sonnet-4-5": {
                    "input_tokens": 1500,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 300,
                    "total_tokens": 1800,
                }
            },
        },
        conv_store,
    )
    summaries, _ = project_rollup.summarize_by_project(_OWNER)
    by_proj = {item.project_id: item for item in summaries}
    assert by_proj[proj_a].cost_usd == pytest.approx(1.0)
    assert by_proj[proj_a].total_tokens == 1200
    assert by_proj[proj_b].cost_usd == pytest.approx(0.5)
    assert by_proj[proj_b].total_tokens == 600


def test_project_rollup_records_when_usage_hours_disabled(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )
    configure_usage_hours(UsageHoursRecorder(UsageHoursStore(db_uri), enabled=False))
    try:
        conv_store, project_rollup = _make_conv_store(db_uri)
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

    conv_store, _ = _make_conv_store(db_uri, _BoomStore(db_uri))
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


def test_child_succession_and_lookup_failure_preserve_usage(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Succession reparents child attribution to the new root; lookup errors never roll back."""
    from sqlalchemy import update

    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )
    conv_store, project_rollup = _make_conv_store(db_uri)
    proj_old = _create_project(db_uri, name="old-root-proj")
    proj_new = _create_project(db_uri, name="new-root-proj")
    old_root = _create_session(db_uri, owner=_OWNER, project_id=proj_old)
    new_root = _create_session(db_uri, owner=_OWNER, project_id=proj_new)
    child = _create_session(
        db_uri, owner=None, project_id=None, parent_id=old_root, root_id=old_root
    )

    # Commit succession after the initial get_conversation() read and before rollup attribution.
    orig_get = conv_store.get_conversation
    succeeded = {"done": False}
    engine = get_or_create_engine(db_uri)

    def _get_then_succeed(cid: str):
        conv = orig_get(cid)
        if cid == child and not succeeded["done"]:
            succeeded["done"] = True
            with Session(engine) as session, session.begin():
                session.execute(
                    update(SqlConversation)
                    .where(SqlConversation.id == child)
                    .values(parent_conversation_id=new_root, root_conversation_id=new_root)
                )
        return conv

    monkeypatch.setattr(conv_store, "get_conversation", _get_then_succeed)
    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 500,
                "output_tokens": 250,
                "total_tokens": 750,
            }
        },
        child,
        conv_store,
    )

    summaries, _ = project_rollup.summarize_by_project(_OWNER)
    assert len(summaries) == 1
    assert summaries[0].project_id == proj_new
    assert summaries[0].total_tokens == 750

    # Inject a lookup failure during rollup attribution; primary session_usage must still commit.
    calls = {"count": 0}

    def _fail_on_rollup_lookup(cid: str):
        calls["count"] += 1
        if calls["count"] > 1:
            raise RuntimeError("root lookup unavailable")
        return orig_get(cid)

    monkeypatch.setattr(conv_store, "get_conversation", _fail_on_rollup_lookup)
    cost = _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 200,
                "output_tokens": 50,
                "total_tokens": 250,
            }
        },
        child,
        conv_store,
    )
    assert cost == pytest.approx(0.001)
    monkeypatch.setattr(conv_store, "get_conversation", orig_get)
    updated_child = conv_store.get_conversation(child)
    assert updated_child is not None
    assert (updated_child.session_usage or {}).get("total_tokens") == 1000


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
    assert entry["session_days"] == 1
    assert entry["models"]["claude-sonnet-4-5"]["cost_usd"] == pytest.approx(0.18)
    assert entry["models"]["claude-sonnet-4-5"]["session_days"] == 1
    assert all("conversations" not in sql for sql in executed)

    bad = client.get("/v1/me/tasks/project-usage", params={"from": "not-a-date"})
    assert bad.status_code == 422


def test_project_usage_route_denies_unauthenticated_cross_owner_and_tasks_key(
    db_uri: str,
    tmp_path,
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server import app as server_app
    from omnigent.server.accounts_config import AccountsConfig
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.api_key_store import UserApiKeyStore
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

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

    # End-to-end HTTP check: a valid tasks-scoped API key works on /v1/me/tasks
    # and is denied (401) on /v1/me/tasks/project-usage, while a browser user session succeeds.
    from omnigent.server.oidc import mint_session_cookie

    uri_auth = f"sqlite:///{tmp_path / 'project-usage-auth.db'}"
    conv_store_auth = SqlAlchemyConversationStore(uri_auth)
    accounts = SqlAlchemyAccountStore(uri_auth)
    alice_acct = accounts.create_user_with_password("alice", "synthetic-hash")
    api_keys = UserApiKeyStore(uri_auth)
    _key, tasks_token = api_keys.create(
        "alice", name="tasks-only", scopes=("tasks",), expires_at=None, now=1_800_000_000
    )
    cookie_secret = b"a" * 32
    accounts_cfg = AccountsConfig(
        cookie_secret=cookie_secret,
        session_ttl_hours=8,
        base_url="http://127.0.0.1",
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=300,
    )
    auth = UnifiedAuthProvider(source="accounts", accounts_config=accounts_cfg)
    auth.set_api_key_store(api_keys.resolve, api_keys.touch)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts-auth"))
    accounts_app = server_app.create_app(
        agent_store=SqlAlchemyAgentStore(uri_auth),
        file_store=SqlAlchemyFileStore(uri_auth),
        conversation_store=conv_store_auth,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache-auth"),
        account_store=accounts,
        auth_provider=auth,
        server_config={"task_board": {"enabled": True}},
    )
    auth_client = TestClient(accounts_app)
    headers = {"Authorization": f"Bearer {tasks_token}"}
    assert auth_client.get("/v1/me/tasks", headers=headers).status_code == 200
    denied = auth_client.get("/v1/me/tasks/project-usage", headers=headers)
    assert denied.status_code == 401
    user_cookie = mint_session_cookie(
        "alice",
        cookie_secret,
        8,
        "accounts",
        account_generation=alice_acct.account_generation,
        browser_session=True,
    )
    allowed = auth_client.get(
        "/v1/me/tasks/project-usage",
        headers={"cookie": f"{auth.session_cookie_name}={user_cookie}"},
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("cache-control") == "no-store"
    assert allowed.json() == {"projects": [], "truncated": False}


def test_create_app_wires_isolated_per_app_project_usage_stores(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two create_app instances on separate DBs keep their rollup writers isolated."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server import app as server_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    _patch_price(
        monkeypatch,
        ModelPricing(input_per_token=1.0 / 1_000_000, output_per_token=1.0 / 1_000_000),
    )

    uri_a = f"sqlite:///{tmp_path / 'app-a.db'}"
    uri_b = f"sqlite:///{tmp_path / 'app-b.db'}"
    conv_a = SqlAlchemyConversationStore(uri_a)
    conv_b = SqlAlchemyConversationStore(uri_b)
    art_a = LocalArtifactStore(str(tmp_path / "art-a"))
    art_b = LocalArtifactStore(str(tmp_path / "art-b"))

    app_a = server_app.create_app(
        agent_store=SqlAlchemyAgentStore(uri_a),
        file_store=SqlAlchemyFileStore(uri_a),
        conversation_store=conv_a,
        artifact_store=art_a,
        agent_cache=AgentCache(artifact_store=art_a, cache_dir=tmp_path / "cache-a"),
        server_config={"task_board": {"enabled": True}},
    )
    app_b = server_app.create_app(
        agent_store=SqlAlchemyAgentStore(uri_b),
        file_store=SqlAlchemyFileStore(uri_b),
        conversation_store=conv_b,
        artifact_store=art_b,
        agent_cache=AgentCache(artifact_store=art_b, cache_dir=tmp_path / "cache-b"),
        server_config={"task_board": {"enabled": True}},
    )
    assert conv_a.project_usage_store is not None
    assert conv_b.project_usage_store is not None
    assert conv_a.project_usage_store is not conv_b.project_usage_store

    # Write usage through app A's store AFTER app B was constructed.
    proj_a = _create_project(uri_a, owner=RESERVED_USER_LOCAL, name="app-a-proj")
    sess_a = _create_session(uri_a, owner=RESERVED_USER_LOCAL, project_id=proj_a)
    _accumulate_session_usage(
        {
            "usage": {
                "model": "claude-sonnet-4-5",
                "input_tokens": 300,
                "output_tokens": 100,
                "total_tokens": 400,
            }
        },
        sess_a,
        conv_a,
    )

    resp_a = TestClient(app_a).get("/v1/me/tasks/project-usage")
    assert resp_a.status_code == 200
    assert len(resp_a.json()["projects"]) == 1
    assert resp_a.json()["projects"][0]["project_id"] == proj_a
    assert resp_a.json()["projects"][0]["total_tokens"] == 400

    resp_b = TestClient(app_b).get("/v1/me/tasks/project-usage")
    assert resp_b.status_code == 200
    assert resp_b.json() == {"projects": [], "truncated": False}


def test_turn_end_adds_running_time_to_the_root_project_day(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running→idle edge adds the turn's length to its (root) project's end day."""
    from omnigent.server import session_live_state
    from omnigent.server.routes._sessions import helpers

    conv_store, project_rollup = _make_conv_store(db_uri)
    project = _create_project(db_uri)
    root = _create_session(db_uri, project_id=project)
    child = _create_session(db_uri, project_id=None, parent_id=root, root_id=root)

    ended_at = datetime(2026, 12, 9, 10, 0, tzinfo=UTC).timestamp()
    helpers._record_project_active_time(root, 125, conv_store, ended_at=ended_at)
    helpers._record_project_active_time(child, 35, conv_store, ended_at=ended_at)
    helpers._record_project_active_time(root, 0, conv_store, ended_at=ended_at)
    helpers._record_project_active_time(uuid.uuid4().hex, 50, conv_store, ended_at=ended_at)
    rows, _ = project_rollup.list_days(_OWNER, project_id=project)
    assert [(row.day_utc, row.model, row.active_seconds) for row in rows] == [
        ("2026-12-09", "", 160)
    ]

    submitted: list[tuple[str, tuple[object, ...]]] = []

    def run_now(description: str, fn, *args):  # type: ignore[no-untyped-def]
        # The end time is captured at the edge, not when the queued write runs.
        assert isinstance(fn.keywords["ended_at"], float)
        submitted.append((description, args))
        fn(*args)

    monkeypatch.setattr(session_live_state, "conversation_store", lambda: conv_store)
    monkeypatch.setattr(session_live_state, "submit_bookkeeping", run_now)
    helpers._session_running_since_cache[root] = int(datetime.now(UTC).timestamp()) - 90
    helpers._note_running_edge(root, "running", "idle")
    assert root not in helpers._session_running_since_cache
    assert [description for description, _ in submitted] == ["project_active_time"]
    seconds = submitted[0][1][1]
    assert isinstance(seconds, int) and 90 <= seconds <= 95
    # An idle edge without a running period records nothing.
    helpers._note_running_edge(root, "idle", "idle")
    assert len(submitted) == 1
    summaries, _ = project_rollup.summarize_by_project(_OWNER, project_id=project)
    assert summaries[0].active_seconds == 160 + seconds
