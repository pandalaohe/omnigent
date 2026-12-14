"""Documents index: file rows, series / host rollups, task list window, reads and cost."""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlHost,
    SqlProjectHostBinding,
    SqlProjectHostEntry,
    SqlProjectRepository,
    SqlTaskBoardFile,
    SqlTaskBoardFileCount,
    SqlTaskBoardFileSeriesCount,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.routes.task_board_files import create_task_board_files_router
from omnigent.server.task_board.files import (
    FILE_WINDOW,
    FileListQuery,
    FileTaskQuery,
    item_file_rows,
    read_docs_today,
    read_file_tasks,
    read_files_tree,
    read_task_files,
)
from omnigent.server.task_board.models import (
    ReportError,
    TaskBoardLimits,
    parse_report,
    utc_text,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_snapshots import digest
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "owner@example.test"
STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)


def _display(*paths: str, host: str | None = "host-a", **file_meta: Any) -> dict[str, Any]:
    rows = []
    for index, path in enumerate(paths):
        meta: dict[str, Any] = {**file_meta}
        if host is not None:
            meta["host"] = host
        rows.append({"id": f"path-{index}", "label": "file", "value": path, "file": meta})
    return {"version": 1, "rows": rows}


def _task(uid: str, *paths: str, group: str = "g1", **changes: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-08T05:15:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        "omnigent.ai:key": f"K-{uid}",
    }
    if group:
        task["omnigent.ai:group"] = {"id": group, "name": f"Series {group}"}
    if paths:
        task["omnigent.ai:sourceDisplay"] = _display(*paths)
    task.update(changes)
    return task


def _group(*tasks: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {"@type": "Group", "uid": "feed-1", "updated": STAMP, "entries": list(tasks), **changes}


def _parse(payload: dict[str, Any]):
    return parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )


def _write(store: TaskBoardStore, source: str, *tasks: dict[str, Any], **group: Any) -> Any:
    return store.write(OWNER, source, _parse(_group(*tasks, **group)), NOW)


def _later(seconds: int) -> str:
    return utc_text(datetime(2026, 12, 8, 6, 30, tzinfo=UTC).timestamp() + seconds)


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
def project_store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


def _counters(db_uri: str) -> tuple[dict[Any, int], dict[Any, tuple[int, int]]]:
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        hosts = {
            (row.project_key, row.host): row.files_n
            for row in session.scalars(
                select(SqlTaskBoardFileCount).where(SqlTaskBoardFileCount.owner_id == OWNER)
            )
        }
        series = {
            (row.project_key, row.group_id): (row.files_n, row.tasks_n)
            for row in session.scalars(
                select(SqlTaskBoardFileSeriesCount).where(
                    SqlTaskBoardFileSeriesCount.owner_id == OWNER
                )
            )
        }
    return hosts, series


def _rebuild(db_uri: str) -> tuple[dict[Any, int], dict[Any, tuple[int, int]]]:
    """Counters recomputed from the rows; the rollup must always equal this."""
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        hosts = {
            (pk, host): int(n)
            for pk, host, n in session.execute(
                select(SqlTaskBoardFile.project_key, SqlTaskBoardFile.host, func.count())
                .where(SqlTaskBoardFile.owner_id == OWNER)
                .group_by(SqlTaskBoardFile.project_key, SqlTaskBoardFile.host)
            )
        }
        series = {
            (pk, gid): (int(n), int(t))
            for pk, gid, n, t in session.execute(
                select(
                    SqlTaskBoardFile.project_key,
                    SqlTaskBoardFile.group_id,
                    func.count(),
                    func.count(
                        func.distinct(SqlTaskBoardFile.source_id + ":" + SqlTaskBoardFile.uid)
                    ),
                )
                .where(SqlTaskBoardFile.owner_id == OWNER)
                .group_by(SqlTaskBoardFile.project_key, SqlTaskBoardFile.group_id)
            )
        }
    return hosts, series


def _assert_rollup(db_uri: str) -> tuple[dict[Any, int], dict[Any, tuple[int, int]]]:
    stored = _counters(db_uri)
    assert stored == _rebuild(db_uri)
    return stored


def _rows(db_uri: str) -> list[SqlTaskBoardFile]:
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        rows = list(
            session.scalars(
                select(SqlTaskBoardFile)
                .where(SqlTaskBoardFile.owner_id == OWNER)
                .order_by(SqlTaskBoardFile.uid, SqlTaskBoardFile.ord)
            )
        )
        session.expunge_all()
    return rows


# ------------------------------------------------------------------ derivation


def test_item_rows_from_display_full_list_host_fallback_and_kinds() -> None:
    body = _task(
        "t",
        "docs/a_design.html",
        "docs/a_design.html",
        "shots/b.PNG",
        "notes/c.md",
        "x/d.pdf",
        "y/e.txt",
    )
    body["omnigent.ai:sourceDisplay"]["rows"].append(
        {"id": "summary", "label": "summary", "value": "not a file"}
    )
    body["omnigent.ai:sourceDisplay"]["rows"].append(
        {"id": "path-old", "label": "old", "value": "z/old.md", "file": {"archived": True}}
    )
    body["omnigent.ai:workedBy"] = [
        {"session": "s1", "from": "2026-12-01T00:00:00Z", "host": "host-old"},
        {"session": "s2", "from": "2026-12-07T00:00:00Z", "host": "host-new"},
    ]
    rows = item_file_rows(
        source_id="src",
        uid="t",
        body=body,
        project_key="p",
        group_id="g1",
        progress="needs-action",
        gone=False,
        source_updated=100.0,
    )
    assert [(r.path, r.host, r.kind, r.ext) for r in rows] == [
        ("docs/a_design.html", "host-a", "html", "html"),
        ("shots/b.PNG", "host-a", "image", "png"),
        ("notes/c.md", "host-a", "md", "md"),
        ("x/d.pdf", "host-a", "pdf", "pdf"),
        ("y/e.txt", "host-a", "other", "txt"),
        ("z/old.md", "host-new", "md", "md"),
    ]
    assert rows[-1].old is True
    assert all(r.modified == 100.0 and r.is_open for r in rows)
    assert [r.ord for r in rows] == list(range(6))
    assert len({r.file_id for r in rows}) == 6

    body["omnigent.ai:files"] = [
        {"path": f"ev/f{i}.md", "modified": "2026-12-08T01:00:00Z", "size": i, "host": "HB"}
        for i in range(250)
    ]
    full = item_file_rows(
        source_id="src",
        uid="t",
        body=body,
        project_key="p",
        group_id="g1",
        progress="completed",
        gone=False,
        source_updated=100.0,
    )
    assert len(full) == 200
    assert full[0].modified == datetime(2026, 12, 8, 1, tzinfo=UTC).timestamp()
    assert full[3].size == 3 and full[0].host == "HB" and not full[0].is_open


def test_display_accepts_file_modified() -> None:
    task = _task("t", "a.md")
    task["omnigent.ai:sourceDisplay"]["rows"][0]["file"]["modified"] = "2026-12-08T02:00:00Z"
    report = _parse(_group(task))
    assert report.tasks[0]["omnigent.ai:sourceDisplay"]["rows"][0]["file"]["modified"]


# ------------------------------------------------------------------ write path


def test_rollup_moves_for_every_transition(
    db_uri: str, store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> None:
    # First file creates both buckets.
    _write(store, "src-a", _task("t1", "a.md"))
    hosts, series = _assert_rollup(db_uri)
    assert hosts == {("src:src-a", "host-a"): 1}
    assert series == {("src:src-a", "g1"): (1, 1)}

    # Group change with 3 files and no net change: debit g1, credit g2.
    _write(store, "src-a", _task("t1", "a.md", "b.md", "c.md", updated=_later(60)))
    _write(store, "src-a", _task("t2", "d.md", updated=_later(60)))
    assert _assert_rollup(db_uri)[1] == {("src:src-a", "g1"): (4, 2)}
    _write(store, "src-a", _task("t1", "a.md", "b.md", "c.md", group="g2", updated=_later(120)))
    assert _assert_rollup(db_uri)[1] == {
        ("src:src-a", "g1"): (1, 1),
        ("src:src-a", "g2"): (3, 1),
    }

    # Last file of a series removed: bucket deleted.
    _write(store, "src-a", _task("t2", updated=_later(180)))
    hosts, series = _assert_rollup(db_uri)
    assert series == {("src:src-a", "g2"): (3, 1)}
    assert hosts == {("src:src-a", "host-a"): 3}

    # Close keeps files; rows flip to closed.
    _write(
        store,
        "src-a",
        _task(
            "t1",
            "a.md",
            "b.md",
            "c.md",
            group="g2",
            updated=_later(240),
            progress="completed",
            progressUpdated=_later(240),
        ),
    )
    assert all(not row.is_open for row in _rows(db_uri))
    assert _assert_rollup(db_uri)[1] == {("src:src-a", "g2"): (3, 1)}

    # Project reassignment moves the whole source.
    project = project_store.create("a" * 32, "Alpha", OWNER)
    store.assign_source_project(OWNER, "src-a", project.id)
    hosts, series = _assert_rollup(db_uri)
    assert series == {(project.id, "g2"): (3, 1)}
    assert {row.project_key for row in _rows(db_uri)} == {project.id}

    # Gone (complete feed without it) keeps rows as archived and closed; return reopens.
    _write(
        store,
        "src-a",
        _task("t3", "z.md", updated=_later(300)),
        **{"omnigent.ai:complete": "all", "updated": _later(300)},
    )
    assert _assert_rollup(db_uri)[1] == {(project.id, "g2"): (3, 1), (project.id, "g1"): (1, 1)}
    t1_rows = [row for row in _rows(db_uri) if row.uid == "t1"]
    assert len(t1_rows) == 3 and not any(row.is_open for row in t1_rows)
    listed = read_file_tasks(
        store, OWNER, FileTaskQuery(scope="project", project=project.id, closed=True)
    )
    assert [(t["uid"], t["archived"]) for t in listed["tasks"]] == [("t1", True)]

    # Source deletion removes rows and counters.
    assert store.delete_source(OWNER, "src-a")
    assert _assert_rollup(db_uri) == ({}, {})
    assert _rows(db_uri) == []


def test_reassignment_and_report_in_one_transaction(
    db_uri: str, store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> None:
    _write(store, "src-b", _task("t1", "a.md", "b.md"))
    project = project_store.create("b" * 32, "Beta", OWNER)
    # The project hint reassigns the source inside the same write that changes t1's files.
    store.write(
        OWNER,
        "src-b",
        _parse(_group(_task("t1", "a.md", updated=_later(60)), **{"omnigent.ai:project": "Beta"})),
        NOW,
        project_owner=OWNER,
    )
    hosts, series = _assert_rollup(db_uri)
    assert series == {(project.id, "g1"): (1, 1)}
    assert hosts == {(project.id, "host-a"): 1}


async def test_snapshot_publication_indexes_and_staging_hides(
    db_uri: str, store: TaskBoardStore
) -> None:
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()
    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    t1 = _task("s-1", "a.md", "b.md", updated="2026-12-08T10:00:00Z")
    t2 = _task("s-2", "c.md", updated="2026-12-08T10:00:00Z")

    def op(
        snap: str,
        base: str | None,
        seq: int,
        name: str,
        entries: list,
        removed: tuple = (),
        **kw: Any,
    ) -> dict:
        updated = f"2026-12-08T1{seq}:00:00Z"
        meta = {
            "@type": "Group",
            "uid": "feed-1",
            "updated": updated,
            "sequence": seq,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": updated, "timeZone": "UTC"},
        }
        removed_uids = list(removed)
        doc = {
            "group": meta,
            "tasks": sorted([t1, t2], key=lambda t: t["uid"]),
            "removedUids": removed,
        }
        header = {
            "id": snap,
            "baseId": base,
            "chunkCount": 1,
            "expectedTaskCount": 2 - len(removed_uids),
            "contentHash": digest(doc),
            "coverageFrom": "2026-12-01",
            "coverageTo": "2026-12-09",
            **({"sourceGeneration": gen} if gen else {}),
        }
        body = json.loads(json.dumps(meta))
        body["entries"] = entries
        body["omnigent.ai:sourceDisplay"]["snapshot"] = {**header, "operation": name, **kw}
        return body

    gen = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER, "Content-Type": "application/jscalendar+json"},
    ) as client:

        async def put(body: dict) -> dict:
            response = await client.put("/v1/me/tasks/sources/snap", content=json.dumps(body))
            assert response.status_code == 200, response.text
            return response.json()

        gen = (await put(op("snap-1", None, 1, "begin", [])))["snapshot"]["sourceGeneration"]
        await put(op("snap-1", None, 1, "append", [t1, t2], chunkIndex=0))
        assert _rows(db_uri) == []
        await put(op("snap-1", None, 1, "publish", []))
        assert _assert_rollup(db_uri)[1] == {("src:snap", "g1"): (3, 2)}
        # A replacement snapshot stages: the source is hidden until it publishes.
        await put(op("snap-2", "snap-1", 2, "begin", [], ("s-2",)))
        assert _assert_rollup(db_uri) == ({}, {})
        await put(
            op("snap-2", "snap-1", 2, "append", [], ("s-2",), chunkIndex=0, removedUids=["s-2"])
        )
        await put(op("snap-2", "snap-1", 2, "publish", [], ("s-2",)))
    _hosts, series = _assert_rollup(db_uri)
    # The removed task is gone (archived) but still indexed, closed.
    assert series == {("src:snap", "g1"): (3, 2)}
    assert {(row.uid, row.is_open) for row in _rows(db_uri)} == {("s-1", True), ("s-2", False)}


def test_native_items_without_files_index_nothing(db_uri: str, store: TaskBoardStore) -> None:
    created = store.native_create(OWNER, OWNER, {"title": "Native"})
    store.native_patch(OWNER, OWNER, created["uid"], {"title": "Native, renamed"})
    assert _rows(db_uri) == []
    assert _assert_rollup(db_uri) == ({}, {})


# ------------------------------------------------------------------ reads


def _seed_window(store: TaskBoardStore, count: int, *, source: str = "big") -> None:
    tasks = []
    for i in range(count):
        files = {"path": f"f/{i:05d}.md", "modified": _later(i), "host": "h"}
        tasks.append(
            {
                **_task(f"b{i:05d}", group="big"),
                "omnigent.ai:files": [files],
            }
        )
    for offset in range(0, len(tasks), 500):
        _write(store, source, *tasks[offset : offset + 500])


def test_task_list_window_cap_cursor_totals_and_focus(db_uri: str, store: TaskBoardStore) -> None:
    _seed_window(store, FILE_WINDOW + 5)
    query = FileTaskQuery(scope="series", project="src:big", group="big")
    first = read_file_tasks(store, OWNER, query)
    assert first["capped"] is True
    assert first["matched"] == {"tasks": FILE_WINDOW, "files": FILE_WINDOW}
    assert first["closed_matched"] == {"tasks": 0, "files": 0}
    assert first["scope_files"] == FILE_WINDOW + 5
    # Newest first; paging never repeats a task and covers the window exactly.
    seen: list[str] = [t["uid"] for t in first["tasks"]]
    assert seen[0] == f"b{FILE_WINDOW + 4:05d}"
    cursor = first["next_cursor"]
    while cursor:
        page = read_file_tasks(
            store,
            OWNER,
            FileTaskQuery(scope="series", project="src:big", group="big", cursor=cursor),
        )
        seen += [t["uid"] for t in page["tasks"]]
        cursor = page["next_cursor"]
    assert len(seen) == len(set(seen)) == FILE_WINDOW

    # Focus outside the window comes first, flagged, and is not repeated.
    focused = read_file_tasks(
        store,
        OWNER,
        FileTaskQuery(
            scope="series", project="src:big", group="big", focus_source="big", focus_uid="b00000"
        ),
    )
    assert focused["tasks"][0]["uid"] == "b00000"
    assert focused["tasks"][0]["outside_window"] is True
    assert focused["tasks"][0]["key"] == "K-b00000"
    assert len(focused["tasks"]) == 51
    # A cursor is bound to its query: another filter rejects it.
    with pytest.raises(ReportError):
        read_file_tasks(
            store,
            OWNER,
            FileTaskQuery(scope="all", text="x", cursor=first["next_cursor"]),
        )


def test_task_list_filters_grouping_and_closed_branch(db_uri: str, store: TaskBoardStore) -> None:
    _write(
        store,
        "src",
        _task("open1", "a/plan_design.md", "a/page.html", "a/shot.png", updated=_later(10)),
        _task("open2", "b/notes.md", updated=_later(20)),
        _task(
            "done1",
            "c/review_design.md",
            "c/report.pdf",
            updated=_later(30),
            progress="completed",
            progressUpdated=_later(30),
        ),
    )

    def tasks(**kw: Any) -> dict[str, Any]:
        return read_file_tasks(
            store, OWNER, FileTaskQuery(scope="project", project="src:src", **kw)
        )

    everything = tasks()
    assert [(t["uid"], t["n"]) for t in everything["tasks"]] == [("open2", 1), ("open1", 3)]
    assert everything["matched"] == {"tasks": 2, "files": 4}
    assert everything["closed_matched"] == {"tasks": 1, "files": 2}
    assert everything["capped"] is False
    closed = tasks(closed=True)
    assert [(t["uid"], t["closed"]) for t in closed["tasks"]] == [("done1", True)]
    # Suffix forms: name ending, extension, glob; several tokens OR together.
    assert tasks(suffix="_design.md")["matched"] == {"tasks": 1, "files": 1}
    assert tasks(suffix="_design.md", closed=True)["closed_matched"] == {"tasks": 1, "files": 1}
    assert tasks(suffix="html png")["matched"] == {"tasks": 1, "files": 2}
    assert tasks(suffix="*/page.*")["matched"] == {"tasks": 0, "files": 0}
    assert tasks(suffix="pa*")["matched"] == {"tasks": 1, "files": 1}
    assert tasks(kind="md")["matched"] == {"tasks": 2, "files": 2}
    assert tasks(text="NOTES")["matched"] == {"tasks": 1, "files": 1}
    # since uses each file's time (the card's update time without a file time).
    since = datetime.fromisoformat(_later(15).replace("Z", "+00:00")).timestamp()
    assert tasks(since=since)["matched"] == {"tasks": 1, "files": 1}

    # Expanded task: its files under the same filters, ordered by time or name.
    expanded = read_task_files(
        store, OWNER, FileListQuery(source_id="src", uid="open1", order="name")
    )
    assert [f["name"] for f in expanded["files"]] == ["page.html", "plan_design.md", "shot.png"]
    assert expanded["files"][0]["host"] == "host-a"
    only_md = read_task_files(store, OWNER, FileListQuery(source_id="src", uid="open1", kind="md"))
    assert [f["name"] for f in only_md["files"]] == ["plan_design.md"]


def test_expanded_task_stays_inside_the_window(db_uri: str, store: TaskBoardStore) -> None:
    _seed_window(store, FILE_WINDOW + 3)
    # An old task with one old file outside the window and a newer one inside.
    _write(
        store,
        "big",
        {
            **_task("mixed", group="big"),
            "omnigent.ai:files": [
                {"path": "old.md", "modified": "2026-12-01T00:00:00Z", "host": "h"},
                {"path": "new.md", "modified": "2026-12-09T00:00:00Z", "host": "h"},
            ],
        },
    )
    listed = read_file_tasks(
        store, OWNER, FileTaskQuery(scope="series", project="src:big", group="big")
    )
    row = next(t for t in listed["tasks"] if t["uid"] == "mixed")
    assert row["n"] == 1
    within = read_task_files(
        store,
        OWNER,
        FileListQuery(
            source_id="big", uid="mixed", within="series", project="src:big", group="big"
        ),
    )
    assert [f["name"] for f in within["files"]] == ["new.md"] and within["capped"] is True
    whole = read_task_files(store, OWNER, FileListQuery(source_id="big", uid="mixed"))
    assert len(whole["files"]) == 2
    # A task outside the named scope lists nothing there, window or not.
    elsewhere = read_task_files(
        store,
        OWNER,
        FileListQuery(source_id="big", uid="mixed", within="series", project="src:big", group="x"),
    )
    assert elsewhere["files"] == []
    outside = read_file_tasks(
        store,
        OWNER,
        FileTaskQuery(
            scope="series", project="src:big", group="x", focus_source="big", focus_uid="mixed"
        ),
    )
    assert outside["tasks"] == []

    # A page cursor belongs to the window it was cut from: a new file restarts paging.
    page = read_file_tasks(
        store, OWNER, FileTaskQuery(scope="series", project="src:big", group="big")
    )
    late_file = {"path": "late.md", "modified": "2026-12-10T00:00:00Z"}
    _write(store, "big", {**_task("late", group="big"), "omnigent.ai:files": [late_file]})
    with pytest.raises(ReportError) as stale:
        read_file_tasks(
            store,
            OWNER,
            FileTaskQuery(
                scope="series", project="src:big", group="big", cursor=page["next_cursor"]
            ),
        )
    assert stale.value.status == 409


def test_tree_projects_series_and_docs_today(
    db_uri: str, store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> None:
    project = project_store.create("c" * 32, "Gamma", OWNER)
    _write(store, "src", _task("a1", "x.md", "y.md", group="REL", updated=_later(10)))
    _write(
        store,
        "src",
        _task(
            "a2",
            "z.md",
            group="OLD",
            updated=_later(50),
            progress="completed",
            progressUpdated=_later(50),
        ),
        _task("a3", "w.html", group="", updated=_later(20)),
    )
    _write(store, "other", _task("b1", "q.md", updated=_later(5)))
    store.assign_source_project(OWNER, "src", project.id)

    tree = read_files_tree(store, OWNER, project_owner=OWNER)
    assert [(p["project"], p["name"], p["n"]) for p in tree["projects"]] == [
        (project.id, "Gamma", 4),
        ("src:other", "other", 1),
    ]
    assert tree["projects"][0]["hosts"] == [{"host": "host-a", "n": 4}]
    assert tree["total"] == 5

    series = read_files_tree(store, OWNER, project=project.id, project_owner=OWNER)
    assert series["name"] == "Gamma"
    assert [
        (s["group"], s["name"], s["tasks"], s["files"], s["active"]) for s in series["series"]
    ] == [
        ("", None, 1, 1, True),
        ("REL", "Series REL", 1, 2, True),
        ("OLD", "Series OLD", 1, 1, False),
    ]

    since = datetime.fromisoformat(_later(15).replace("Z", "+00:00")).timestamp()
    today = read_docs_today(store, OWNER, since, now=NOW.timestamp())
    assert today["n"] == 2
    assert today["by_kind"]["md"] == 1 and today["by_kind"]["html"] == 1
    assert [row["name"] for row in today["rows"]] == ["z.md", "w.html"]
    # A "since" older than two days counts only the last two days.
    later = datetime.fromisoformat(_later(45).replace("Z", "+00:00")).timestamp() + 2 * 86400
    assert read_docs_today(store, OWNER, 0.0, now=later)["n"] == 1


def test_row_changes_are_exact_and_sizes_bounded(db_uri: str, store: TaskBoardStore) -> None:
    files = [{"path": "a.md", "modified": "2026-12-08T06:30:00Z", "size": 2**63}]
    _write(store, "src", {**_task("t1"), "omnigent.ai:files": files})
    assert [row.size for row in _rows(db_uri)] == [None]
    files = [{"path": "a.md", "modified": "2026-12-08T06:30:00.000001Z", "size": 2**63}]
    _write(store, "src", {**_task("t1", updated=_later(1)), "omnigent.ai:files": files})
    (row,) = _rows(db_uri)
    assert row.size is None
    assert row.modified == datetime(2026, 12, 8, 6, 30, 0, 1, tzinfo=UTC).timestamp()


async def test_files_routes(db_uri: str, store: TaskBoardStore) -> None:
    recent = utc_text(time.time() - 60)
    _write(store, "src", _task("t1", "a.md", "b.html", updated=recent))
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_request, exc: OmnigentError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.http_status)

    app.include_router(create_task_board_files_router(store, auth_provider=auth), prefix="/v1")
    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        tree = (await client.get("/v1/me/tasks/files/tree")).json()
        assert tree["projects"][0]["project"] == "src:src"
        series = (
            await client.get("/v1/me/tasks/files/tree", params={"project": "src:src"})
        ).json()
        assert series["series"][0]["group"] == "g1"
        listed = (
            await client.get(
                "/v1/me/tasks/files/tasks",
                params={"scope": "series", "project": "src:src", "group": "g1", "suffix": "html"},
            )
        ).json()
        assert listed["matched"] == {"tasks": 1, "files": 1}
        files = (
            await client.get(
                "/v1/me/tasks/files",
                params={"source_id": "src", "uid": "t1", "order": "name"},
            )
        ).json()
        assert [f["name"] for f in files["files"]] == ["a.md", "b.html"]
        bad = await client.get("/v1/me/tasks/files/tasks", params={"scope": "series"})
        assert bad.status_code == 422
        overview = (
            await client.get(
                "/v1/me/tasks/overview", params={"since": utc_text(time.time() - 3600)}
            )
        ).json()
        assert overview["docs_today"]["n"] == 2
        other = await client.get(
            "/v1/me/tasks/files/tree", headers={"X-Forwarded-Email": "other@example.test"}
        )
        assert other.json() == {"projects": [], "total": 0}


# ------------------------------------------------------------------ cost


def test_cost_flat_with_unrelated_rows(db_uri: str, store: TaskBoardStore) -> None:
    """Write and reads run the same statements with 2,000 unrelated file rows; PG uses indexes."""
    engine = get_or_create_engine(db_uri)
    statements: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many) -> None:
        statements.append((statement, parameters))

    def measure(round_no: int) -> Counter:
        counts: Counter = Counter()
        event.remove(engine, "before_cursor_execute", record)
        _write(store, "target", _task("t1", "a.md", updated=_later(1000 + 2 * round_no)))
        event.listen(engine, "before_cursor_execute", record)
        statements.clear()
        _write(store, "target", _task("t1", "a.md", "b.md", updated=_later(1001 + 2 * round_no)))
        counts["write"] = len(statements)
        for label, call in (
            ("tree", lambda: read_files_tree(store, OWNER, project="src:target")),
            (
                "tasks",
                lambda: read_file_tasks(
                    store, OWNER, FileTaskQuery(scope="series", project="src:target", group="g1")
                ),
            ),
            ("files", lambda: read_task_files(store, OWNER, FileListQuery("target", "t1"))),
            ("today", lambda: read_docs_today(store, OWNER, 0.0)),
        ):
            statements.clear()
            call()
            counts[label] = len(statements)
        return counts

    _write(store, "target", _task("t1", "a.md", updated=_later(900)))
    event.listen(engine, "before_cursor_execute", record)
    try:
        small = measure(1)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    noise = [
        {**_task(f"n{i:04d}", group=f"ng{i % 50}"), "omnigent.ai:files": [{"path": f"n/{i}.md"}]}
        for i in range(2000)
    ]
    for offset in range(0, 2000, 500):
        _write(store, "noise", *noise[offset : offset + 500])
    event.listen(engine, "before_cursor_execute", record)
    try:
        large = measure(2)
        if engine.dialect.name == "postgresql":
            statements.clear()
            read_file_tasks(
                store, OWNER, FileTaskQuery(scope="series", project="src:target", group="g1")
            )
            window_sql = next(
                (s, p) for s, p in statements if "FROM task_board_files" in s and "LIMIT" in s
            )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    # docs today reads today's rows; the noise is written "today" too, so only statements count.
    assert small == large
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_files")
        with engine.begin() as conn:
            plan = conn.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {window_sql[0]}", window_sql[1]
            ).scalar_one()
        text = json.dumps(plan)
        assert "ix_task_board_files_series_modified" in text
        assert "Seq Scan" not in text


def _plan_scans(node: dict[str, Any], out: list[tuple[str, str | None, int]]) -> None:
    if "Scan" in node.get("Node Type", ""):
        touched = int(node.get("Actual Rows", 0)) + int(node.get("Rows Removed by Filter", 0))
        out.append((node["Node Type"], node.get("Index Name"), touched))
    for child in node.get("Plans", []):
        _plan_scans(child, out)


def test_large_tied_series_with_sparse_matches_reads_one_window(
    db_uri: str, store: TaskBoardStore
) -> None:
    """3,000 files at one timestamp in the selected series: one bounded window, exact ties."""
    engine = get_or_create_engine(db_uri)
    tasks = [
        {
            **_task(f"s{i:05d}", group="wide"),
            "omnigent.ai:files": [
                {
                    "path": f"w/{'match' if i % 1000 == 7 else 'other'}-{i:05d}.md",
                    "modified": "2026-12-08T05:00:00Z",
                }
            ],
        }
        for i in range(3000)
    ]
    # Newer files in another series of the same project: a plan that walks the owner's
    # time index instead of the series index would read all of them first.
    tasks += [
        {
            **_task(f"z{i:05d}", group="noise"),
            "omnigent.ai:files": [{"path": f"z/{i:05d}.md", "modified": "2026-12-08T06:00:00Z"}],
        }
        for i in range(2500)
    ]
    for offset in range(0, len(tasks), 500):
        _write(store, "wide", *tasks[offset : offset + 500])
    statements: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many) -> None:
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        listed = read_file_tasks(
            store,
            OWNER,
            FileTaskQuery(scope="series", project="src:wide", group="wide", text="match"),
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert listed["capped"] is True and listed["scope_files"] == 3000
    # Ties break on file_id, so the window is the same 2,000 rows on every call.
    again = read_file_tasks(
        store, OWNER, FileTaskQuery(scope="series", project="src:wide", group="wide", text="match")
    )
    assert again["tasks"] == listed["tasks"]
    assert 0 < listed["matched"]["files"] <= 3
    window_reads = [
        (sql, params)
        for sql, params in statements
        if "FROM task_board_files" in sql and "LIMIT" in sql
    ]
    assert len(window_reads) == 1, window_reads
    window_sql = window_reads[0]
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_files")
        with engine.begin() as conn:
            plan = conn.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {window_sql[0]}", window_sql[1]
            ).scalar_one()
        scans: list[tuple[str, str | None, int]] = []
        _plan_scans(plan[0]["Plan"], scans)
        assert scans and all(kind != "Seq Scan" for kind, _name, _rows in scans), scans
        assert all(rows <= FILE_WINDOW + 1 for _k, _n, rows in scans), scans


def test_cursor_goes_stale_when_a_file_changes_kind(db_uri: str, store: TaskBoardStore) -> None:
    def files(uid: str, path: str, second: int) -> dict[str, Any]:
        entry = {"path": path, "name": "report", "modified": _later(second)}
        return {**_task(uid, group="k"), "omnigent.ai:files": [entry]}

    _write(store, "k", *(files(f"m{i:03d}", f"m/{i:03d}.md", i) for i in range(60)))
    _write(store, "k", files("flip", "f/report.pdf", 500))
    query = FileTaskQuery(scope="series", project="src:k", group="k", kind="md")
    first = read_file_tasks(store, OWNER, query)
    assert "flip" not in [t["uid"] for t in first["tasks"]] and first["next_cursor"]
    # Same name, time and status; only the type changes, so "flip" now belongs on page 1.
    _write(store, "k", {**files("flip", "f/report.md", 500), "updated": _later(1)})
    with pytest.raises(ReportError) as stale:
        read_file_tasks(
            store,
            OWNER,
            FileTaskQuery(
                scope="series", project="src:k", group="k", kind="md", cursor=first["next_cursor"]
            ),
        )
    assert stale.value.status == 409


def test_files_tree_omits_empty_host_entries_while_keeping_total(
    db_uri: str, store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> None:
    project = project_store.create("d" * 32, "Delta", OWNER)
    t_with_host = _task("h1", "with-host.md", updated=_later(10))
    t_without_host = {
        **_task("h2", updated=_later(20)),
        "omnigent.ai:sourceDisplay": _display("without-host.md", host=None),
    }
    _write(store, "src-h", t_with_host, t_without_host)
    store.assign_source_project(OWNER, "src-h", project.id)

    tree = read_files_tree(store, OWNER, project_owner=OWNER)
    assert len(tree["projects"]) == 1
    entry = tree["projects"][0]
    assert entry["n"] == 2
    assert entry["hosts"] == [{"host": "host-a", "n": 1}]
    assert all(h["host"].strip() for h in entry["hosts"])


def test_read_task_files_resolves_host_id_and_host_path(
    db_uri: str, store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> None:
    now = now_epoch()
    ws = current_workspace_id()
    project = project_store.create("e" * 32, "Epsilon", OWNER)
    other_project = project_store.create("f" * 32, "OtherProj", "other@example.test")
    host_posix = "11111111111111111111111111111111"
    host_win = "22222222222222222222222222222222"
    other_host = "33333333333333333333333333333333"
    sid_alias = "44444444444444444444444444444444"
    sid_other = "55555555555555555555555555555555"
    repo_id = "66666666666666666666666666666666"

    engine = get_or_create_engine(db_uri)
    with Session(engine) as db, db.begin():
        db.add_all(
            [
                SqlHost(
                    workspace_id=ws,
                    host_id=host_posix,
                    user_id=OWNER,
                    name="Workstation Alpha",
                    status=encode_host_status("online"),
                    created_at=int(now),
                    updated_at=int(now),
                ),
                SqlHost(
                    workspace_id=ws,
                    host_id=host_win,
                    user_id=OWNER,
                    name="WinBox",
                    status=encode_host_status("online"),
                    created_at=int(now),
                    updated_at=int(now),
                ),
                SqlHost(
                    workspace_id=ws,
                    host_id=other_host,
                    user_id="other@example.test",
                    name="AlienHost",
                    status=encode_host_status("online"),
                    created_at=int(now),
                    updated_at=int(now),
                ),
                SqlConversation(
                    workspace_id=ws,
                    id=sid_alias,
                    root_conversation_id=sid_alias,
                    title="Alias worker",
                    agent_id="77777777777777777777777777777777",
                    created_at=int(now) - 60,
                    updated_at=int(now),
                ),
                SqlConversationMetadata(
                    workspace_id=ws,
                    id=sid_alias,
                    host_id=host_posix,
                    workspace="/opt/work/project-a",
                ),
                SqlConversation(
                    workspace_id=ws,
                    id=sid_other,
                    root_conversation_id=sid_other,
                    title="Other user worker",
                    agent_id="77777777777777777777777777777777",
                    created_at=int(now) - 60,
                    updated_at=int(now),
                ),
                SqlConversationMetadata(
                    workspace_id=ws,
                    id=sid_other,
                    host_id=other_host,
                    workspace="/opt/work/secret",
                ),
                SqlProjectHostEntry(
                    workspace_id=ws,
                    project_id=project.id,
                    host_id=host_posix,
                    workspace="/opt/work/project-a/",
                    created_at=int(now),
                ),
                SqlProjectRepository(
                    workspace_id=ws,
                    id=repo_id,
                    project_id=project.id,
                    name="repo-win",
                    role="code",
                    remote_url="git@example.test:org/repo.git",
                    default_branch="main",
                    revision=1,
                    created_at=int(now),
                ),
                SqlProjectHostBinding(
                    workspace_id=ws,
                    id="88888888888888888888888888888888",
                    project_id=project.id,
                    host_id=host_win,
                    name="secondary",
                    is_primary=False,
                    repository_id=repo_id,
                    workspace=r"C:\work\wrong-binding",
                    enabled=True,
                    revision=1,
                    created_at=int(now),
                ),
                SqlProjectHostBinding(
                    workspace_id=ws,
                    id="99999999999999999999999999999999",
                    project_id=project.id,
                    host_id=host_win,
                    name="primary",
                    is_primary=True,
                    repository_id=repo_id,
                    workspace=r"C:\work\project-a",
                    enabled=True,
                    revision=1,
                    created_at=int(now) + 1,
                ),
                SqlProjectHostEntry(
                    workspace_id=ws,
                    project_id=other_project.id,
                    host_id=host_posix,
                    workspace="/opt/work/other-owner",
                    created_at=int(now),
                ),
            ]
        )

    # Task t-alias ran under short code "WS-A" on sid_alias (another task carries workedBy too).
    _write(
        store,
        "eps",
        {
            **_task("t-worked", updated=_later(5)),
            "omnigent.ai:workedBy": [{"session": sid_alias, "host": "WS-A", "from": _later(5)}],
        },
        {
            **_task("t-files", updated=_later(10)),
            "omnigent.ai:workedBy": [{"session": sid_other, "host": "ALIEN", "from": _later(10)}],
            "omnigent.ai:files": [
                {"path": "docs/report.md", "host": "WS-A", "modified": _later(10)},
                {"path": "docs/win_notes.md", "host": "winbox", "modified": _later(9)},
                {"path": "../escape.md", "host": "Workstation Alpha", "modified": _later(8)},
                {"path": "/opt/work/abs.md", "host": "Workstation Alpha", "modified": _later(7)},
                {"path": "C:drive_rel.md", "host": "winbox", "modified": _later(6)},
                {"path": r"\root_rel.md", "host": "winbox", "modified": _later(6)},
                {"path": "docs/bad\nname.md", "host": "Workstation Alpha", "modified": _later(5)},
                {"path": "docs/alt:stream.md", "host": "winbox", "modified": _later(4)},
                {"path": "docs/busy.md", "host": "BUSY-ALIAS", "modified": _later(3)},
                {"path": "docs/second.md", "host": "SECOND-ALIAS", "modified": _later(3)},
                {"path": "docs/mixed.md", "host": "wSmIxEd", "modified": _later(3)},
                {"path": "docs/stolen.md", "host": "ALIEN", "modified": _later(3)},
                {"path": "docs/other_owner.md", "host": "OTHER-ONLY", "modified": _later(2)},
            ],
        },
    )
    store.assign_source_project(OWNER, "eps", project.id)

    # 35 tasks on BUSY-ALIAS must not starve SECOND-ALIAS, and mixed case must still resolve.
    _write(
        store,
        "noise-src",
        *[
            {
                **_task(f"noise-{idx:02d}", updated=_later(20 + idx)),
                "omnigent.ai:workedBy": [
                    {"session": sid_other, "host": "NOISY-HOST", "from": _later(20 + idx)}
                ],
            }
            for idx in range(70)
        ],
        *[
            {
                **_task(f"busy-{idx:02d}", updated=_later(90 + idx)),
                "omnigent.ai:workedBy": [
                    {"session": sid_alias, "host": "BUSY-ALIAS", "from": _later(90 + idx)}
                ],
            }
            for idx in range(35)
        ],
        {
            **_task("second-alias", updated=_later(130)),
            "omnigent.ai:workedBy": [
                {"session": sid_alias, "host": "SECOND-ALIAS", "from": _later(130)}
            ],
        },
        {
            **_task("mixed-alias", updated=_later(131)),
            "omnigent.ai:workedBy": [
                {"session": sid_alias, "host": "WsMixed", "from": _later(131)}
            ],
        },
    )
    # Another owner's workedBy pointing at a caller-owned host must not leak across owners.
    store.write(
        "other@example.test",
        "foreign-worked",
        _parse(
            _group(
                {
                    **_task("foreign-1", updated=_later(140)),
                    "omnigent.ai:workedBy": [
                        {"session": sid_alias, "host": "OTHER-ONLY", "from": _later(140)}
                    ],
                }
            )
        ),
        NOW,
    )

    listed = read_task_files(
        store,
        OWNER,
        FileListQuery(source_id="eps", uid="t-files", order="name"),
        project_owner=OWNER,
    )["files"]
    by_name = {f["name"]: f for f in listed}

    assert by_name["report.md"]["host_id"] == host_posix
    assert by_name["report.md"]["host_path"] == "/opt/work/project-a/docs/report.md"
    assert by_name["win_notes.md"]["host_id"] == host_win
    assert by_name["win_notes.md"]["host_path"] == r"C:\work\project-a\docs\win_notes.md"
    assert by_name["escape.md"]["host_id"] == host_posix
    assert "host_path" not in by_name["escape.md"]
    assert by_name["abs.md"]["host_id"] == host_posix
    assert "host_path" not in by_name["abs.md"]
    assert "host_path" not in by_name["C:drive_rel.md"]
    assert "host_path" not in by_name["root_rel.md"]
    assert "host_path" not in by_name["bad\nname.md"]
    assert "host_path" not in by_name["alt:stream.md"]
    assert by_name["busy.md"]["host_id"] == host_posix
    assert by_name["second.md"]["host_id"] == host_posix
    assert by_name["mixed.md"]["host_id"] == host_posix
    assert "host_id" not in by_name["stolen.md"]
    assert "host_path" not in by_name["stolen.md"]
    assert "host_id" not in by_name["other_owner.md"]
    assert "host_path" not in by_name["other_owner.md"]

    # Another owner's project workspace must not resolve even if host_id matches.
    _write(
        store,
        "other-src",
        {
            **_task("t-other-proj", updated=_later(12)),
            "omnigent.ai:files": [
                {"path": "docs/item.md", "host": "Workstation Alpha", "modified": _later(12)}
            ],
        },
    )
    store.assign_source_project(OWNER, "other-src", other_project.id)
    other_listed = read_task_files(
        store,
        OWNER,
        FileListQuery(source_id="other-src", uid="t-other-proj"),
        project_owner=OWNER,
    )["files"]
    assert other_listed[0]["host_id"] == host_posix
    assert "host_path" not in other_listed[0]
