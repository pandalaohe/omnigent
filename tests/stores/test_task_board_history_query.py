"""Store, API, and query-plan tests for the task board history search and summary."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.task_board_store import SearchQuery, TaskBoardStore

OWNER = "owner@example.test"
STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)
BASE = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)


def _task(uid: str, **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-01T00:00:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        **changes,
    }


def _closed(uid: str, minutes: int, progress: str = "completed", **changes: Any) -> dict[str, Any]:
    return _task(
        uid,
        progress=progress,
        progressUpdated=utc_text((BASE + timedelta(minutes=minutes)).timestamp()),
        **changes,
    )


def _group(*tasks: dict[str, Any]) -> dict[str, Any]:
    return {"@type": "Group", "uid": "feed", "updated": STAMP, "entries": list(tasks)}


def _parse(payload: dict[str, Any]):
    return parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )


def _uids(entries: list[dict[str, Any]]) -> list[str]:
    return [entry["uid"] for entry in entries]


def _all_pages(store: TaskBoardStore, query: SearchQuery) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(50):
        page, cursor = store.search_items(
            OWNER,
            SearchQuery(**{**query.__dict__, "cursor": cursor}),
        )
        entries.extend(page)
        if cursor is None:
            return entries
    raise AssertionError("search paging did not terminate")


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
async def api_client(store: TaskBoardStore):
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.http_status)

    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        yield client


def _seed_filters(store: TaskBoardStore) -> None:
    span_claude = {"session": "s-claude", "agent": "claude", "host": "alpha", "from": STAMP}
    span_codex = {"session": "s-codex", "agent": "codex", "host": "beta", "from": STAMP}
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _group(
                _closed(
                    "a-done",
                    60,
                    title="Ship the board",
                    **{
                        "omnigent.ai:group": {"id": "series-1"},
                        "omnigent.ai:key": "AB-1",
                        "omnigent.ai:workedBy": [span_claude],
                    },
                ),
                _closed(
                    "a-cancel",
                    120,
                    progress="cancelled",
                    title="Duplicate idea",
                    **{
                        "omnigent.ai:group": {"id": "series-2"},
                        "omnigent.ai:workedBy": [span_codex],
                    },
                ),
                _closed("a-failed", 180, progress="failed", title="Broken run"),
                _task(
                    "a-open",
                    title="Still open",
                    **{"omnigent.ai:workedBy": [span_claude, span_codex]},
                ),
            )
        ),
        NOW,
    )
    store.write(
        OWNER,
        "feed-b",
        _parse(_group(_closed("b-done", 240, title="Other project work"))),
        NOW,
    )


def test_search_filters_state_project_series_time_host_agent(store: TaskBoardStore) -> None:
    _seed_filters(store)

    closed = _uids(_all_pages(store, SearchQuery()))
    assert closed == ["b-done", "a-failed", "a-cancel", "a-done"]
    assert _uids(_all_pages(store, SearchQuery(state="done"))) == ["b-done", "a-done"]
    assert _uids(_all_pages(store, SearchQuery(state="cancelled"))) == ["a-failed", "a-cancel"]
    assert _uids(_all_pages(store, SearchQuery(state="open"))) == ["a-open"]

    assert _uids(_all_pages(store, SearchQuery(project="src:feed-b"))) == ["b-done"]
    assert _uids(_all_pages(store, SearchQuery(project="src:feed-a", series="series-2"))) == [
        "a-cancel"
    ]
    window = SearchQuery(
        after=utc_text((BASE + timedelta(minutes=100)).timestamp()),
        before=utc_text((BASE + timedelta(minutes=200)).timestamp()),
    )
    assert _uids(_all_pages(store, window)) == ["a-failed", "a-cancel"]

    assert _uids(_all_pages(store, SearchQuery(agent="claude"))) == ["a-done"]
    assert _uids(_all_pages(store, SearchQuery(host="beta"))) == ["a-cancel"]
    assert _uids(_all_pages(store, SearchQuery(state="open", agent="codex"))) == ["a-open"]
    # A value that only appears as a substring of another label does not match.
    assert _all_pages(store, SearchQuery(agent="clau")) == []


def test_search_sorts_flip_direction_and_page_without_overlap(store: TaskBoardStore) -> None:
    tasks = [
        _closed(
            f"t-{index:02d}",
            index if index % 5 else 7,  # ties on the end time
            **{"omnigent.ai:key": f"K-{(index * 7) % 25:02d}"},
        )
        for index in range(25)
    ]
    store.write(OWNER, "feed-a", _parse(_group(*tasks[:13])), NOW)
    store.write(OWNER, "feed-b", _parse(_group(*tasks[13:])), NOW)

    for sort, direction in (
        ("end", "desc"),
        ("end", "asc"),
        ("key", "asc"),
        ("key", "desc"),
        ("project", "desc"),
        ("project", "asc"),
    ):
        first, cursor = store.search_items(
            OWNER, SearchQuery(sort=sort, direction=direction, limit=20)
        )
        assert len(first) == 20 and cursor is not None, (sort, direction)
        rest, last_cursor = store.search_items(
            OWNER, SearchQuery(sort=sort, direction=direction, limit=20, cursor=cursor)
        )
        assert len(rest) == 5 and last_cursor is None, (sort, direction)
        entries = first + rest
        assert len({(e["omnigent.ai:source"], e["uid"]) for e in entries}) == 25
        if sort == "key":
            keys = [e["omnigent.ai:key"] for e in entries]
            assert keys == sorted(keys, reverse=direction == "desc")
        if sort == "end":
            ends = [e["progressUpdated"] for e in entries]
            assert ends == sorted(ends, reverse=direction == "desc")
        if sort == "project":
            projects = [e["omnigent.ai:project"] for e in entries]
            assert projects == sorted(projects, reverse=direction == "desc")

    with pytest.raises(ReportError):
        store.search_items(OWNER, SearchQuery(sort="key", cursor=cursor))


def test_search_relevance_orders_key_equal_prefix_title_then_next(store: TaskBoardStore) -> None:
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _group(
                _closed("next", 50, title="Unrelated", **{"omnigent.ai:next": "fix the BOARD"}),
                _closed("title", 40, title="Board cleanup"),
                _closed("prefix", 30, **{"omnigent.ai:key": "BOARD-7"}),
                _closed("equal", 20, **{"omnigent.ai:key": "board"}),
                _closed("miss", 10, title="Nothing here"),
                _closed("percent", 5, title="100% literal_match"),
            )
        ),
        NOW,
    )
    entries = _all_pages(store, SearchQuery(text="Board", project="src:feed-a"))
    assert _uids(entries) == ["equal", "prefix", "title", "next"]
    assert [e["omnigent.ai:relevance"] for e in entries] == [0, 1, 2, 3]
    # LIKE wildcards in the term match literally.
    assert _uids(_all_pages(store, SearchQuery(text="0% l", project="src:feed-a"))) == ["percent"]
    assert _all_pages(store, SearchQuery(text="0_ l", project="src:feed-a")) == []
    # Relevance pages with a cursor too.
    first, cursor = store.search_items(
        OWNER, SearchQuery(text="board", project="src:feed-a", limit=3)
    )
    rest, _ = store.search_items(
        OWNER, SearchQuery(text="board", project="src:feed-a", limit=3, cursor=cursor)
    )
    assert _uids(first + rest) == ["equal", "prefix", "title", "next"]


def test_search_includes_archived_rows_and_hides_shadow_sources(store: TaskBoardStore) -> None:
    store.write(OWNER, "feed-a", _parse(_group(_closed("kept", 10), _closed("gone", 20))), NOW)
    store.write(
        OWNER,
        "feed-a",
        _parse(
            {
                **_group(_closed("kept", 10)),
                "omnigent.ai:complete": "all",
                "updated": "2026-12-08T06:30:01Z",
            }
        ),
        NOW + timedelta(minutes=1),
    )
    entries = _all_pages(store, SearchQuery())
    assert _uids(entries) == ["gone", "kept"]
    assert "omnigent.ai:gone" in entries[0]
    assert "omnigent.ai:gone" not in entries[1]


def test_search_options_list_hosts_and_agents_from_writes(store: TaskBoardStore) -> None:
    _seed_filters(store)
    store.native_create(OWNER, "session:nat-1", {"title": "Native work"}, label="pi", host="gamma")
    options = store.read_search_options(OWNER)
    assert options == {
        "hosts": ["alpha", "beta", "gamma"],
        "agents": ["claude", "codex", "pi"],
    }
    assert store.read_search_options("other@example.test") == {"hosts": [], "agents": []}


def test_project_summary_from_counters(store: TaskBoardStore) -> None:
    _seed_filters(store)
    summary = store.read_project_summary(OWNER)
    by_project = {row["project"]: row for row in summary["projects"]}
    assert by_project["src:feed-a"]["opened"] == 4
    assert by_project["src:feed-a"]["closed"] == 3
    assert by_project["src:feed-a"]["open"] == 1
    assert by_project["src:feed-a"]["firstAt"] == "2026-12-01T00:00:00Z"
    assert by_project["src:feed-a"]["lastClosedAt"] == "2026-12-01T03:00:00Z"
    assert by_project["src:feed-b"]["closed"] == 1
    assert by_project["src:feed-b"]["open"] == 0


async def test_search_api_validation_paging_and_removed_closed_counts(
    api_client: httpx.AsyncClient, store: TaskBoardStore
) -> None:
    _seed_filters(store)
    unbounded = await api_client.get("/v1/me/tasks/search", params={"q": "board"})
    assert unbounded.status_code == 422
    assert unbounded.json()["code"] == "filter_required"

    bounded = await api_client.get(
        "/v1/me/tasks/search", params={"q": "board", "project": "src:feed-a"}
    )
    assert bounded.status_code == 200
    assert _uids(bounded.json()["entries"]) == ["a-done"]

    page = await api_client.get("/v1/me/tasks/search", params={"limit": 2})
    body = page.json()
    assert _uids(body["entries"]) == ["b-done", "a-failed"]
    assert body["more"] is True
    following = await api_client.get(
        "/v1/me/tasks/search", params={"limit": 2, "cursor": body["cursor"]}
    )
    assert _uids(following.json()["entries"]) == ["a-cancel", "a-done"]
    assert following.json()["more"] is False

    bad_sort = await api_client.get("/v1/me/tasks/search", params={"sort": "title"})
    assert bad_sort.status_code == 422

    options = await api_client.get("/v1/me/tasks/search/options")
    assert options.json() == {"hosts": ["alpha", "beta"], "agents": ["claude", "codex"]}
    summary = await api_client.get("/v1/me/tasks/summary")
    assert {row["project"] for row in summary.json()["projects"]} == {
        "src:feed-a",
        "src:feed-b",
    }

    removed = await api_client.get("/v1/me/tasks/closed-counts")
    assert removed.status_code in {404, 405}
    assert not hasattr(store, "closed_counts")


def _collect_plan(node: dict[str, Any], types: list[str], work: list[tuple[str, int]]) -> None:
    node_type = node.get("Node Type")
    if isinstance(node_type, str):
        types.append(node_type)
        if "Scan" in node_type:
            work.append(
                (
                    node_type,
                    int(node.get("Actual Rows", 0)) + int(node.get("Rows Removed by Filter", 0)),
                )
            )
    for child in node.get("Plans", []):
        if isinstance(child, dict):
            _collect_plan(child, types, work)


def test_search_cost_is_flat_and_pg_uses_indexes(db_uri: str, store: TaskBoardStore) -> None:
    """Search, options, and summary reads do not grow with 2,000 unrelated rows."""
    engine = get_or_create_engine(db_uri)
    target = [
        _closed(
            f"tgt-{index:02d}",
            index,
            title=f"Target board {index}",
            **{
                "omnigent.ai:key": f"TG-{index:02d}",
                "omnigent.ai:workedBy": [
                    {"session": "s-t", "agent": "claude", "host": "alpha", "from": STAMP}
                ],
            },
        )
        for index in range(30)
    ]
    store.write(OWNER, "target-src", _parse(_group(*target)), NOW)

    def noise(start: int, count: int) -> list[dict[str, Any]]:
        return [
            _closed(
                f"noise-{index:05d}",
                index % 400,
                title=f"Noise {index}",
                **{
                    "omnigent.ai:key": f"NZ-{index:05d}",
                    "omnigent.ai:workedBy": [
                        {"session": "s-n", "agent": "codex", "host": "beta", "from": STAMP}
                    ],
                },
            )
            for index in range(start, start + count)
        ]

    store.write(OWNER, "noise-src", _parse(_group(*noise(0, 200))), NOW)
    store.write("other@example.test", "noise-src", _parse(_group(*noise(0, 200))), NOW)

    captured: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            captured.append((statement, parameters))

    queries = {
        "end": SearchQuery(project="src:target-src"),
        "end_page2": None,
        "key": SearchQuery(project="src:target-src", sort="key"),
        "project": SearchQuery(project="src:target-src", sort="project"),
        "unfiltered_end": SearchQuery(),
        "text": SearchQuery(text="target board", project="src:target-src"),
        "agent": SearchQuery(project="src:target-src", agent="claude"),
    }

    def measure(round_index: int) -> dict[str, int]:
        counts: dict[str, int] = {}
        cursor = None
        for label, query in queries.items():
            captured.clear()
            if label == "end_page2":
                page, _ = store.search_items(
                    OWNER, SearchQuery(project="src:target-src", cursor=cursor)
                )
            else:
                assert query is not None
                page, next_cursor = store.search_items(OWNER, query)
                if label == "end":
                    cursor = next_cursor
            assert page, label
            counts[label] = len(captured)
        captured.clear()
        store.read_search_options(OWNER)
        counts["options"] = len(captured)
        captured.clear()
        store.read_project_summary(OWNER)
        counts["summary"] = len(captured)
        captured.clear()
        store.write(
            OWNER,
            "target-src",
            _parse(
                _group(
                    _closed(
                        "tgt-00",
                        0,
                        title=f"Retitled {round_index}",
                        updated=f"2026-12-08T06:4{round_index}:00Z",
                    )
                )
            ),
            NOW,
        )
        counts["write"] = len(captured)
        return counts

    event.listen(engine, "before_cursor_execute", record)
    try:
        # Settle tgt-00 into the retitled shape so both rounds measure the same transition.
        store.write(
            OWNER,
            "target-src",
            _parse(
                _group(_closed("tgt-00", 0, title="Retitled 0", updated="2026-12-08T06:39:00Z"))
            ),
            NOW,
        )
        small = measure(1)
        store.write(OWNER, "noise-src", _parse(_group(*noise(200, 2000))), NOW)
        store.write("other@example.test", "noise-src", _parse(_group(*noise(200, 2000))), NOW)
        large = measure(2)
        assert large == small, f"work grew with unrelated rows: {small} -> {large}"
        assert large["options"] == 1
        assert large["summary"] <= 2

        if engine.dialect.name != "postgresql":
            return
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_items")
        plans: list[tuple[str, str, Any]] = []
        for label, query in queries.items():
            if query is None:
                continue
            captured.clear()
            store.search_items(OWNER, query)
            statement, params = next(
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT") and "FROM task_board_items" in stmt
            )
            plans.append((label, statement, params))
        with engine.begin() as conn:
            conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
            for label, statement, params in plans:
                raw = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", params
                ).scalar_one()
                types: list[str] = []
                work: list[tuple[str, int]] = []
                _collect_plan(raw[0]["Plan"], types, work)
                assert "Seq Scan" not in types, f"{label} used Seq Scan: {types}"
                assert any("Index" in node for node in types), f"{label} lacked index: {types}"
                if label != "unfiltered_end":
                    for node, touched in work:
                        assert touched <= 120, f"{label} {node} touched {touched} rows"
    finally:
        event.remove(engine, "before_cursor_execute", record)
