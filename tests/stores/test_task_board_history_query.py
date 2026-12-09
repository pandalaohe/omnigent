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


def test_search_options_list_hosts_agents_and_series_from_writes(store: TaskBoardStore) -> None:
    _seed_filters(store)
    store.native_create(OWNER, "session:nat-1", {"title": "Native work"}, label="pi", host="gamma")
    options = store.read_search_options(OWNER)
    assert options == {
        "hosts": ["alpha", "beta", "gamma"],
        "agents": ["claude", "codex", "pi"],
        "series": ["series-1", "series-2"],
    }
    assert store.read_search_options("other@example.test") == {
        "hosts": [],
        "agents": [],
        "series": [],
    }


def test_work_labels_exact_membership_no_truncation_and_case_sensitive(
    store: TaskBoardStore,
) -> None:
    """Four 128-char hosts stay searchable, and host/agent filters are case-sensitive."""
    long_hosts = [f"h{i}-" + ("x" * 125) for i in range(4)]
    spans = [
        {"session": f"s-{i}", "agent": "BuildAgent", "host": host, "from": STAMP}
        for i, host in enumerate(long_hosts)
    ] + [{"session": "s-case", "agent": "CaseAgent", "host": "BuildHost", "from": STAMP}]
    store.write(
        OWNER,
        "feed-a",
        _parse(_group(_closed("many-hosts", 10, **{"omnigent.ai:workedBy": spans}))),
        NOW,
    )
    options = store.read_search_options(OWNER)
    for host in long_hosts:
        assert host in options["hosts"]
        page, _ = store.search_items(OWNER, SearchQuery(host=host))
        assert _uids(page) == ["many-hosts"]
    assert _uids(store.search_items(OWNER, SearchQuery(host="BuildHost"))[0]) == ["many-hosts"]
    assert store.search_items(OWNER, SearchQuery(host="buildhost"))[0] == []
    assert _uids(store.search_items(OWNER, SearchQuery(agent="CaseAgent"))[0]) == ["many-hosts"]
    assert store.search_items(OWNER, SearchQuery(agent="caseagent"))[0] == []


async def test_max_unicode_cursor_round_trips_under_limit(
    api_client: httpx.AsyncClient, store: TaskBoardStore
) -> None:
    """A 255-char 4-byte Unicode UID + 64-char source stays under the 4096-char cursor limit."""
    long_source = "s" * 64
    uid_a = "🚀" * 254 + "a"
    uid_b = "🚀" * 254 + "b"
    # Widest key the 20-column rule admits: 64 code points, mostly zero-width combining marks.
    max_key = "K" + "\u0301" * 63
    store.write(
        OWNER,
        long_source,
        _parse(
            _group(
                _closed(uid_a, 10, title="First", **{"omnigent.ai:key": max_key}),
                _closed(uid_b, 20, title="Second", **{"omnigent.ai:key": max_key}),
            )
        ),
        NOW,
    )
    first = await api_client.get("/v1/me/tasks/search", params={"sort": "project", "limit": 1})
    assert first.status_code == 200
    body = first.json()
    assert body["more"] is True
    cursor = body["cursor"]
    assert len(cursor) <= 4096
    second = await api_client.get(
        "/v1/me/tasks/search", params={"sort": "project", "limit": 1, "cursor": cursor}
    )
    assert second.status_code == 200
    assert _uids(second.json()["entries"]) == [uid_a]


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
    assert options.json() == {
        "hosts": ["alpha", "beta"],
        "agents": ["claude", "codex"],
        "series": ["series-1", "series-2"],
    }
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
    """Search, options, summary, and writes do not grow with 2,000 unrelated rows or labels."""
    engine = get_or_create_engine(db_uri)
    target = [
        _closed(
            f"tgt-{index:02d}",
            index,
            title=f"Target board {index}",
            **{
                "omnigent.ai:group": {"id": "tgt-series"},
                "omnigent.ai:key": f"TG-{index:02d}",
                "omnigent.ai:workedBy": [
                    {"session": "s-t", "agent": "claude", "host": "alpha", "from": STAMP}
                ],
            },
        )
        for index in range(30)
    ] + [
        _task(
            f"tgt-open-{index:02d}",
            title=f"Target open {index}",
            **{
                "omnigent.ai:group": {"id": "tgt-series"},
                "omnigent.ai:key": f"TO-{index:02d}",
                "omnigent.ai:workedBy": [
                    {"session": "s-o", "agent": "claude", "host": "alpha", "from": STAMP}
                ],
            },
        )
        for index in range(25)
    ]
    store.write(OWNER, "target-src", _parse(_group(*target)), NOW)

    def noise(start: int, count: int) -> list[dict[str, Any]]:
        return [
            _closed(
                f"noise-{index:05d}",
                index % 400,
                title=f"Noise {index}",
                **{
                    "omnigent.ai:group": {"id": f"noise-s-{index % 5}"},
                    "omnigent.ai:key": f"NZ-{index:05d}",
                    "omnigent.ai:workedBy": [
                        {
                            "session": "s-n",
                            "agent": f"codex-{index % 50}",
                            "host": f"beta-{index}",
                            "from": STAMP,
                        }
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

    sqlite_ticks = 0

    def _on_sqlite_connect(dbapi_conn, _record):
        def _tick() -> int:
            nonlocal sqlite_ticks
            sqlite_ticks += 1
            return 0

        dbapi_conn.set_progress_handler(_tick, 100)

    is_sqlite = engine.dialect.name == "sqlite"
    if is_sqlite:
        event.listen(engine, "connect", _on_sqlite_connect)
        # Re-open pooled connection with progress handler attached.
        engine.dispose()

    queries: dict[str, SearchQuery | None] = {
        "end": SearchQuery(project="src:target-src"),
        "end_page2": None,
        "key": SearchQuery(project="src:target-src", sort="key"),
        "project": SearchQuery(project="src:target-src", sort="project"),
        "open_project": SearchQuery(project="src:target-src", state="open", sort="project"),
        "unfiltered_end": SearchQuery(),
        "text_project": SearchQuery(text="target board", project="src:target-src"),
        "text_host": SearchQuery(text="target board", host="alpha"),
        "host_end": SearchQuery(host="alpha", sort="end"),
        "host_key": SearchQuery(host="alpha", sort="key"),
        "host_project": SearchQuery(host="alpha", sort="project"),
        "host_relevance_from": SearchQuery(
            text="target board", host="alpha", after="2026-12-01T00:00:00Z", sort="relevance"
        ),
        "sparse_host_miss": SearchQuery(text="target board", host="missing-host"),
        "agent": SearchQuery(project="src:target-src", agent="claude"),
        "series": SearchQuery(series="tgt-series"),
    }

    def measure(round_index: int) -> tuple[dict[str, int], dict[str, int], dict[str, str]]:
        nonlocal sqlite_ticks
        counts: dict[str, int] = {}
        ticks: dict[str, int] = {}
        cursors: dict[str, str] = {}
        end_cursor: str | None = None
        for label, query in queries.items():
            captured.clear()
            sqlite_ticks = 0
            if label == "end_page2":
                assert end_cursor is not None
                page, _ = store.search_items(
                    OWNER, SearchQuery(project="src:target-src", cursor=end_cursor)
                )
            else:
                assert query is not None
                page, next_cursor = store.search_items(OWNER, query)
                if label == "end":
                    assert next_cursor is not None
                    end_cursor = next_cursor
                    cursors["end_page2"] = next_cursor
            if label == "sparse_host_miss":
                assert page == []
            else:
                assert page, label
            counts[label] = len(captured)
            ticks[label] = sqlite_ticks
        captured.clear()
        sqlite_ticks = 0
        store.read_search_options(OWNER)
        counts["options"] = len(captured)
        ticks["options"] = sqlite_ticks
        captured.clear()
        sqlite_ticks = 0
        store.read_project_summary(OWNER)
        counts["summary"] = len(captured)
        ticks["summary"] = sqlite_ticks
        captured.clear()
        sqlite_ticks = 0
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
                        **{
                            "omnigent.ai:workedBy": [
                                {
                                    "session": "s-t",
                                    "agent": "claude",
                                    "host": "alpha",
                                    "from": STAMP,
                                }
                            ]
                        },
                    )
                )
            ),
            NOW,
        )
        counts["write"] = len(captured)
        ticks["write"] = sqlite_ticks
        return counts, ticks, cursors

    event.listen(engine, "before_cursor_execute", record)
    try:
        # Settle tgt-00 into the retitled shape so both rounds measure the same transition.
        store.write(
            OWNER,
            "target-src",
            _parse(
                _group(
                    _closed(
                        "tgt-00",
                        0,
                        title="Retitled 0",
                        updated="2026-12-08T06:39:00Z",
                        **{
                            "omnigent.ai:workedBy": [
                                {
                                    "session": "s-t",
                                    "agent": "claude",
                                    "host": "alpha",
                                    "from": STAMP,
                                }
                            ]
                        },
                    )
                )
            ),
            NOW,
        )
        small, small_ticks, _ = measure(1)
        store.write(OWNER, "noise-src", _parse(_group(*noise(200, 2000))), NOW)
        store.write("other@example.test", "noise-src", _parse(_group(*noise(200, 2000))), NOW)
        large, large_ticks, cursors = measure(2)
        assert large == small, f"statement counts grew with unrelated rows: {small} -> {large}"
        assert large["options"] == 1
        assert large["summary"] <= 2
        if is_sqlite:
            for label in (
                "end",
                "end_page2",
                "key",
                "project",
                "open_project",
                "text_project",
                "text_host",
                "host_end",
                "host_key",
                "host_project",
                "host_relevance_from",
                "sparse_host_miss",
                "agent",
                "series",
                "write",
            ):
                # Allow slight b-tree depth delta (1 level) without linear scan growth.
                assert large_ticks[label] <= max(small_ticks[label] * 2 + 15, 25), (
                    f"SQLite scan work grew linearly on {label}: "
                    f"{small_ticks[label]} -> {large_ticks[label]}"
                )

        if engine.dialect.name != "postgresql":
            return
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_items")
            conn.exec_driver_sql("ANALYZE task_board_item_work_labels")
        pg_queries: list[tuple[str, SearchQuery]] = [
            (label, query) for label, query in queries.items() if query is not None
        ] + [
            ("end_page2", SearchQuery(project="src:target-src", cursor=cursors["end_page2"])),
        ]
        plans: list[tuple[str, str, Any]] = []
        for label, query in pg_queries:
            captured.clear()
            store.search_items(OWNER, query)
            matched_stmts = [
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT")
                and ("FROM task_board_items" in stmt or "JOIN task_board_items" in stmt)
            ]
            assert matched_stmts, label
            for idx, (statement, params) in enumerate(matched_stmts):
                plan_label = label if len(matched_stmts) == 1 else f"{label}[{idx}]"
                plans.append((plan_label, statement, params))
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
                if not label.startswith("unfiltered_end"):
                    for node, touched in work:
                        assert touched <= 120, f"{label} {node} touched {touched} rows"
    finally:
        event.remove(engine, "before_cursor_execute", record)
        if is_sqlite:
            event.remove(engine, "connect", _on_sqlite_connect)
            engine.dispose()


def test_relevance_never_drops_exact_key_behind_newer_matches(db_uri: str) -> None:
    """Bucketed relevance ranks exact keys ahead of >2,000 newer title matches."""
    store = TaskBoardStore(db_uri)
    exact_old = _task(
        "exact-old",
        progress="completed",
        title="Unrelated heading",
        progressUpdated="2026-12-01T00:00:00Z",
        **{"omnigent.ai:key": "REL-77"},
    )
    prefix_mid = _task(
        "prefix-mid",
        progress="completed",
        title="Other heading",
        progressUpdated="2026-12-01T00:01:00Z",
        **{"omnigent.ai:key": "REL-770"},
    )
    next_mid = _task(
        "next-mid",
        progress="completed",
        title="Plain task",
        progressUpdated="2026-12-01T00:02:00Z",
        **{"omnigent.ai:key": "OTH-1", "omnigent.ai:next": "Follow up REL-77"},
    )
    newer_titles = [
        _task(
            f"title-{idx:04d}",
            progress="completed",
            title=f"Mentions REL-77 case {idx}",
            progressUpdated=(
                f"2026-12-08T{(idx // 3600) % 24:02d}:{(idx // 60) % 60:02d}:{idx % 60:02d}Z"
            ),
            **{"omnigent.ai:key": f"TIT-{idx}"},
        )
        for idx in range(2010)
    ]
    store.write(OWNER, "rel-src", _parse(_group(exact_old, prefix_mid, next_mid)), NOW)
    for start in range(0, len(newer_titles), 500):
        store.write(OWNER, "rel-src", _parse(_group(*newer_titles[start : start + 500])), NOW)

    page1, cursor1 = store.search_items(
        OWNER, SearchQuery(text="rel-77", project="src:rel-src", sort="relevance", limit=3)
    )
    assert [row["uid"] for row in page1] == ["exact-old", "prefix-mid", "title-2009"]
    assert [row["omnigent.ai:relevance"] for row in page1] == [0, 1, 2]
    assert cursor1 is not None

    page2, _ = store.search_items(
        OWNER,
        SearchQuery(
            text="rel-77", project="src:rel-src", sort="relevance", cursor=cursor1, limit=3
        ),
    )
    assert [row["uid"] for row in page2] == ["title-2008", "title-2007", "title-2006"]
    assert all(row["omnigent.ai:relevance"] == 2 for row in page2)

    desc_page, _ = store.search_items(
        OWNER,
        SearchQuery(
            text="rel-77", project="src:rel-src", sort="relevance", direction="desc", limit=2
        ),
    )
    assert [row["uid"] for row in desc_page] == ["next-mid", "title-0000"]
    assert [row["omnigent.ai:relevance"] for row in desc_page] == [3, 2]


def test_compacted_work_labels_and_newline_values_remain_searchable(db_uri: str) -> None:
    """In-flight report compaction preserves folded work labels and supports newline values."""
    store = TaskBoardStore(db_uri)
    spans = [
        {
            "session": f"sess-{idx:03d}",
            "host": "folded-host" if idx == 10 else "kept-host",
            "agent": "folded-agent" if idx == 10 else "kept-agent",
            "from": f"2026-12-02T{(idx // 60):02d}:{idx % 60:02d}:00Z",
            "to": f"2026-12-02T{(idx // 60):02d}:{idx % 60:02d}:30Z",
        }
        for idx in range(205)
    ]
    compacted_task = _closed(
        "compacted-1",
        1,
        title="Heavy history task",
        **{"omnigent.ai:workedBy": spans},
    )
    newline_task = _closed(
        "newline-1",
        2,
        title="Newline host task",
        **{
            "omnigent.ai:workedBy": [
                {
                    "session": "sess-nl",
                    "host": "rack-1\nzone-a",
                    "agent": "agent\nv2",
                    "from": STAMP,
                }
            ]
        },
    )
    store.write(OWNER, "cmp-src", _parse(_group(compacted_task, newline_task)), NOW)

    folded_host_rows, _ = store.search_items(OWNER, SearchQuery(host="folded-host"))
    assert [row["uid"] for row in folded_host_rows] == ["compacted-1"]
    folded_agent_rows, _ = store.search_items(OWNER, SearchQuery(agent="folded-agent"))
    assert [row["uid"] for row in folded_agent_rows] == ["compacted-1"]
    nl_host_rows, _ = store.search_items(OWNER, SearchQuery(host="rack-1\nzone-a"))
    assert [row["uid"] for row in nl_host_rows] == ["newline-1"]
    nl_agent_rows, _ = store.search_items(OWNER, SearchQuery(agent="agent\nv2"))
    assert [row["uid"] for row in nl_agent_rows] == ["newline-1"]

    options = store.read_search_options(OWNER)
    assert "folded-host" in options["hosts"]
    assert "rack-1\nzone-a" in options["hosts"]
    assert "folded-agent" in options["agents"]
    assert "agent\nv2" in options["agents"]


def test_search_options_exclude_shadow_sources_and_keep_archived_items(db_uri: str) -> None:
    """Options hide shadow/staging sources until published while retaining archived items."""
    from omnigent.stores.task_board_snapshots import SnapshotOutcome, digest

    store = TaskBoardStore(db_uri)
    # Visible source with an item that later becomes archived (gone_at set).
    live_item = _closed(
        "vis-1",
        1,
        title="Visible then archived",
        **{
            "omnigent.ai:group": {"id": "vis-series", "name": "Visible Series"},
            "omnigent.ai:workedBy": [
                {"session": "s1", "host": "vis-host", "agent": "vis-agent", "from": STAMP}
            ],
        },
    )
    store.write(OWNER, "vis-src", _parse(_group(live_item)), NOW)
    # Mark vis-1 archived via a complete report omitting it.
    store.write(
        OWNER,
        "vis-src",
        _parse(
            {
                "@type": "Group",
                "uid": "g",
                "updated": "2026-12-08T07:00:00Z",
                "omnigent.ai:complete": "all",
                "entries": [],
            }
        ),
        NOW,
    )
    # Shadow source must not leak series/host/agent into /search/options.
    shadow_item = _closed(
        "sh-1",
        1,
        title="Shadow task",
        **{
            "omnigent.ai:group": {"id": "shadow-series", "name": "Shadow"},
            "omnigent.ai:workedBy": [
                {"session": "s2", "host": "shadow-host", "agent": "shadow-agent", "from": STAMP}
            ],
        },
    )
    store.write(
        OWNER,
        "shadow-src",
        _parse(
            {
                "@type": "Group",
                "uid": "g-sh",
                "updated": STAMP,
                "omnigent.ai:shadow": True,
                "entries": [shadow_item],
            }
        ),
        NOW,
    )
    # Staging snapshot must stay hidden until published.
    staged_item = _closed(
        "st-1",
        1,
        title="Staged task",
        **{
            "omnigent.ai:group": {"id": "staged-series", "name": "Staged"},
            "omnigent.ai:workedBy": [
                {"session": "s3", "host": "staged-host", "agent": "staged-agent", "from": STAMP}
            ],
        },
    )
    snap_meta: dict[str, Any] = {
        "@type": "Group",
        "uid": "g-st",
        "updated": STAMP,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": STAMP, "timeZone": "UTC"},
    }
    snap_doc = {"group": snap_meta, "tasks": [staged_item], "removedUids": []}
    snap_hdr = {
        "id": "st-snap",
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": digest(snap_doc),
        "coverageFrom": "2026-11-01",
        "coverageTo": "2026-12-09",
    }
    begin = store.write(
        OWNER,
        "stage-src",
        _parse(
            {
                **snap_meta,
                "entries": [],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {**snap_hdr, "operation": "begin"},
                },
            }
        ),
        NOW,
    )
    assert isinstance(begin, SnapshotOutcome)
    s_gen = begin.snapshot["sourceGeneration"]
    store.write(
        OWNER,
        "stage-src",
        _parse(
            {
                **snap_meta,
                "entries": [staged_item],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {
                        **snap_hdr,
                        "sourceGeneration": s_gen,
                        "operation": "append",
                        "chunkIndex": 0,
                    },
                },
            }
        ),
        NOW,
    )

    options_before = store.read_search_options(OWNER)
    assert "vis-series" in options_before["series"]
    assert "vis-host" in options_before["hosts"]
    assert "vis-agent" in options_before["agents"]
    assert "shadow-series" not in options_before["series"]
    assert "shadow-host" not in options_before["hosts"]
    assert "shadow-agent" not in options_before["agents"]
    assert "staged-series" not in options_before["series"]
    assert "staged-host" not in options_before["hosts"]
    assert "staged-agent" not in options_before["agents"]

    # Publishing the staging snapshot makes its labels visible in /search/options.
    store.write(
        OWNER,
        "stage-src",
        _parse(
            {
                **snap_meta,
                "entries": [],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {**snap_hdr, "sourceGeneration": s_gen, "operation": "publish"},
                },
            }
        ),
        NOW,
    )
    options_after = store.read_search_options(OWNER)
    assert "staged-series" in options_after["series"]
    assert "staged-host" in options_after["hosts"]
    assert "staged-agent" in options_after["agents"]


def test_search_attaches_source_generation_and_rejects_recreated_source(db_uri: str) -> None:
    """Search rows carry sourceGeneration so archived detail reads reject recreated sources."""
    store = TaskBoardStore(db_uri)
    store.write(
        OWNER,
        "rec-src",
        _parse(_group(_closed("same-uid", 1, title="Original archived task"))),
        NOW,
    )
    rows, _ = store.search_items(OWNER, SearchQuery(project="src:rec-src"))
    assert len(rows) == 1
    old_gen = rows[0].get("omnigent.ai:sourceGeneration")
    assert isinstance(old_gen, str) and old_gen
    # Same generation succeeds.
    detail = store.get_item(OWNER, "rec-src", "same-uid", source_generation=old_gen)
    assert detail is not None and detail["title"] == "Original archived task"
    # Delete and recreate the source with the same source_id and uid.
    store.delete_source(OWNER, "rec-src")
    store.write(
        OWNER,
        "rec-src",
        _parse(_group(_closed("same-uid", 2, title="Replacement task"))),
        NOW,
    )
    with pytest.raises(ReportError) as exc:
        store.get_item(OWNER, "rec-src", "same-uid", source_generation=old_gen)
    assert exc.value.code == "source_generation_changed"
    assert exc.value.status == 409
