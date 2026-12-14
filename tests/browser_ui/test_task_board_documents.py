"""Task Board Documents tab, Overview Documents Today, and card Documents contracts."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, Route, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.task_board_contract import empty_task_board_overview
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url

NOW_ISO = "2026-12-10T12:00:00Z"


def _doc_files() -> list[dict[str, Any]]:
    return [
        {
            "id": "file-md-1",
            "source_id": "feed",
            "uid": "u-open-1",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "workstation-a",
            "name": "design-r6.md",
            "path": "/opt/work/project/docs/design-r6.md",
            "ext": "md",
            "kind": "md",
            "size": 4200,
            "modified": "2026-12-10T10:30:00Z",
            "old": False,
            "version": None,
        },
        {
            "id": "file-html-1",
            "source_id": "feed",
            "uid": "u-open-1",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "workstation-a",
            "name": "prototype-r6.html",
            "path": "/opt/work/project/docs/prototype-r6.html",
            "ext": "html",
            "kind": "html",
            "size": 12400,
            "modified": "2026-12-10T11:00:00Z",
            "old": False,
            "version": None,
        },
        {
            "id": "file-big-1",
            "source_id": "feed",
            "uid": "u-open-2",
            "project_key": "proj-1",
            "group_id": "",
            "host": "workstation-none",
            "name": "huge-bundle.html",
            "path": "/opt/work/project/docs/huge-bundle.html",
            "ext": "html",
            "kind": "html",
            "size": 6 * 1024 * 1024,
            "modified": "2026-12-10T09:00:00Z",
            "old": False,
            "version": None,
        },
        {
            "id": "file-offline-1",
            "source_id": "feed",
            "uid": "u-open-2",
            "project_key": "proj-1",
            "group_id": "",
            "host": "workstation-none",
            "name": "offline-notes.md",
            "path": "/opt/work/project/docs/offline-notes.md",
            "ext": "md",
            "kind": "md",
            "size": 900,
            "modified": "2026-12-10T08:30:00Z",
            "old": False,
            "version": None,
        },
        {
            "id": "file-closed-1",
            "source_id": "feed",
            "uid": "u-closed-1",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "workstation-a",
            "name": "closed-report.md",
            "path": "/opt/work/project/docs/closed-report.md",
            "ext": "md",
            "kind": "md",
            "size": 1500,
            "modified": "2026-12-08T10:00:00Z",
            "old": False,
            "version": None,
        },
        {
            "id": "file-git-1",
            "source_id": "feed",
            "uid": "u-open-1",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "workstation-a",
            "name": "retired-report.html",
            "path": "/opt/work/project/docs/retired-report.html",
            "ext": "html",
            "kind": "html",
            "size": 64,
            "modified": "2026-12-08T12:00:00Z",
            "old": True,
            "version": None,
        },
    ]


def _setup_documents_contract(browser_contract: BrowserContract) -> dict[str, Any]:
    files = _doc_files()
    calls: dict[str, list[str]] = {
        "tasks": [],
        "files": [],
        "filesystem": [],
        "prefs": [],
    }
    stored_prefs: dict[str, Any] = {"defaultView": "overview"}

    overview = empty_task_board_overview(NOW_ISO)
    overview["docs_today"] = {
        "n": 2,
        "by_kind": {"html": 1, "md": 1, "image": 0, "pdf": 0, "other": 0},
        "rows": [files[1], files[0]],
    }
    overview["projects"] = [{"key": "proj-1", "name": "Omnigent"}]

    tasks_list = [
        {
            "uid": "u-open-1",
            "title": "Documents web",
            "omnigent.ai:source": "feed",
            "omnigent.ai:key": "DOCS-27",
            "omnigent.ai:project": "proj-1",
            "omnigent.ai:group": {"id": "TKB", "name": "Task board"},
            "omnigent.ai:groupId": "TKB",
            "progress": "in-process",
            "updated": NOW_ISO,
            "omnigent.ai:workedBy": [
                {"session": "sess-live-a", "host": "workstation-a", "from": NOW_ISO}
            ],
        },
        {
            "uid": "u-open-2",
            "title": "No series task",
            "omnigent.ai:source": "feed",
            "omnigent.ai:project": "proj-1",
            "progress": "needs-action",
            "updated": NOW_ISO,
        },
    ]

    browser_contract.json(
        "/v1/info",
        {
            "task_board_enabled": True,
            "task_board_native_attention_enabled": True,
            "single_user": True,
            "features": {},
        },
    )
    browser_contract.json("/v1/me/tasks/overview", overview)
    browser_contract.json("/v1/me/sessions", {"items": [], "next_cursor": None})
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks",
        {
            "entries": tasks_list,
            "updated": NOW_ISO,
        },
    )
    browser_contract.json("/v1/me/tasks/attention", {"items": [], "clearedSinceYesterday": 0})
    browser_contract.json("/v1/me/tasks/attention/item", {"checklist": [], "events": []})
    browser_contract.json(
        "/v1/me/attention/settings",
        {
            "personal": {
                "timezone": "UTC",
                "auto_watch": {"created": False, "dispatched": False, "replied": False},
                "window_minutes": 30,
                "wake_cap_hour": 2,
                "wake_cap_day": 20,
                "quiet_hours": {"enabled": False, "start": "22:00", "end": "08:00"},
                "digests": [],
            },
            "project": {"coordinator_session_id": None, "close_gate": "off"},
        },
    )
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    browser_contract.json(
        "/v1/me/tasks/item",
        tasks_list[0],
    )
    live_session = {
        "id": "sess-live-a",
        "title": "Docs implementer",
        "status": "running",
        "host_id": "host-a",
        "host_online": True,
        "runner_online": True,
        "updated_at": int(time.time()),
        "metadata": {"task": {"source": "feed", "uid": "u-open-1"}},
    }
    browser_contract.json(
        "/v1/sessions", {"data": [live_session], "has_more": False, "last_id": None}
    )
    browser_contract.json("/v1/sessions/sess-live-a", live_session)
    browser_contract.json(
        "/v1/system/status",
        {
            "hosts": [
                {"host_id": "host-a", "name": "workstation-a", "state": "online"},
                {"host_id": "host-none", "name": "workstation-none", "state": "offline"},
            ],
            "findings": [],
            "level": "ok",
        },
    )
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})

    def get_prefs(_request: Request) -> dict[str, Any]:
        return {"version": 1, "settings": {"task_board": dict(stored_prefs)}}

    def get_me(request: Request) -> dict[str, Any]:
        return {"user_id": "local", "is_admin": True, "preferences": get_prefs(request)}

    def patch_prefs(request: Request) -> dict[str, Any]:
        payload = json.loads(request.post_data or "{}")
        tb = payload["value"]
        stored_prefs.update(tb)
        calls["prefs"].append(json.dumps(tb))
        return {"version": 1, "settings": {"task_board": dict(stored_prefs)}}

    browser_contract.json("/v1/me", get_me)
    browser_contract.json("/v1/me/preferences", get_prefs)
    browser_contract.json("/v1/me/preferences/task_board", patch_prefs, method="PATCH")

    def tree_route(request: Request) -> dict[str, Any]:
        qs = parse_qs(urlparse(request.url).query)
        project = qs.get("project", [None])[0]
        if not project:
            return {
                "total": len(files),
                "projects": [
                    {
                        "project": "proj-1",
                        "name": "Omnigent",
                        "hosts": [{"host": "workstation-a", "n": 4}],
                        "n": len(files),
                        "last": NOW_ISO,
                    }
                ],
            }
        return {
            "project": "proj-1",
            "name": "Omnigent",
            "series": [
                {
                    "group": "TKB",
                    "name": "Task board",
                    "tasks": 2,
                    "files": 4,
                    "active": True,
                    "last": NOW_ISO,
                },
                {
                    "group": "OLD",
                    "name": "Finished series",
                    "tasks": 1,
                    "files": 1,
                    "active": False,
                    "last": "2026-12-08T10:00:00Z",
                },
                {
                    "group": "",
                    "name": None,
                    "tasks": 1,
                    "files": 2,
                    "active": True,
                    "last": NOW_ISO,
                },
            ],
        }

    def tasks_route(request: Request) -> dict[str, Any]:
        calls["tasks"].append(request.url)
        qs = parse_qs(urlparse(request.url).query)
        closed = qs.get("closed", ["false"])[0] == "true"
        group = qs.get("group", [None])[0]
        q = (qs.get("q", [""])[0] or "").lower()
        if closed:
            rows = [
                {
                    "source_id": "feed",
                    "uid": "u-closed-1",
                    "key": "DOCS-1",
                    "title": "Closed task",
                    "project_key": "proj-1",
                    "group_id": "TKB",
                    "closed": True,
                    "archived": True,
                    "n": 1,
                    "last": "2026-12-08T10:00:00Z",
                }
            ]
        else:
            all_open = [
                {
                    "source_id": "feed",
                    "uid": "u-open-1",
                    "key": "DOCS-27",
                    "title": "Documents web",
                    "project_key": "proj-1",
                    "group_id": "TKB",
                    "closed": False,
                    "archived": False,
                    "n": 3,
                    "last": NOW_ISO,
                },
                {
                    "source_id": "feed",
                    "uid": "u-open-2",
                    "key": None,
                    "title": "No series task",
                    "project_key": "proj-1",
                    "group_id": "",
                    "closed": False,
                    "archived": False,
                    "n": 2,
                    "last": "2026-12-10T09:00:00Z",
                },
            ]
            rows = [r for r in all_open if group is None or r["group_id"] == group]
        if q:
            rows = [
                r
                for r in rows
                if any(f["uid"] == r["uid"] and q in f["name"].lower() for f in files)
            ]
        return {
            "tasks": rows,
            "next_cursor": None,
            "capped": q == "capped",
            "matched": {"tasks": len(rows), "files": sum(r["n"] for r in rows)},
            "closed_matched": {"tasks": 1, "files": 1},
            "scope_files": len(files),
        }

    def files_route(request: Request) -> dict[str, Any]:
        calls["files"].append(request.url)
        qs = parse_qs(urlparse(request.url).query)
        uid = qs.get("uid", [None])[0]
        kind = qs.get("kind", ["all"])[0]
        order = qs.get("order", ["modified"])[0]
        matched = [f for f in files if f["uid"] == uid and (kind == "all" or f["kind"] == kind)]
        if order == "name":
            matched.sort(key=lambda item: item["name"])
        return {"files": matched, "capped": False}

    def fs_route(route: Route, request: Request) -> None:
        calls["filesystem"].append(request.url)
        parsed = urlparse(request.url)
        raw_path = parsed.path.split("/filesystem", 1)[-1]
        assert parse_qs(parsed.query).get("download") == ["true"]
        if raw_path.endswith(".md"):
            route.fulfill(
                content_type="text/markdown",
                body="# Design R6\n\nRendered via Documents viewer.",
            )
            return
        route.fulfill(
            content_type="text/html",
            body="<h1>Prototype preview</h1>",
        )

    browser_contract.json("/v1/me/tasks/files/tree", tree_route)
    browser_contract.json("/v1/me/tasks/files/tasks", tasks_route)
    browser_contract.json("/v1/me/tasks/files", files_route)
    browser_contract.json(
        "/v1/hosts/host-a/file-state",
        {
            "state": "removed",
            "version": {"commit": "abcdef0", "bytes": 64},
            "removed_by": None,
            "content": "<!doctype html><h1>Retired report from Git</h1>",
        },
    )
    artifact_path = "/v1/artifacts/documents-example/prototype-r6.html"
    browser_contract.json(
        "/v1/sessions/sess-live-a/artifacts",
        {"url": artifact_path, "nonce": "browser-contract", "kind": "file", "expires_at": None},
        method="POST",
    )
    browser_contract.route(
        browser_contract.base_url + artifact_path,
        lambda route: route.fulfill(content_type="text/html", body="<h1>Prototype preview</h1>"),
    )
    browser_contract.route(
        f"{browser_contract.base_url}/v1/sessions/sess-live-a/resources/environments/default/filesystem/**",
        fs_route,
    )
    return calls


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (1180, 860), (390, 844)])
def test_task_board_documents_clickthrough_and_jump_in(
    page: Page,
    browser_contract: BrowserContract,
    appearance_url: str,
    width: int,
    height: int,
    tmp_path: Path,
) -> None:
    calls = _setup_documents_contract(browser_contract)
    page.set_viewport_size({"width": width, "height": height})
    page.goto(appearance_url + "/frame/task-board")

    # 1) Overview Documents · Today block filters in place & jumps to Documents
    overview = page.get_by_role("region", name="Overview", exact=True)
    today_docs = overview.get_by_role("region", name="Documents · Today")
    expect(today_docs).to_be_visible()
    expect(today_docs.get_by_text("prototype-r6.html")).to_be_visible()
    today_docs.get_by_role("button", name=re.compile(r"^HTML\s+1$")).click()
    expect(today_docs.get_by_text("prototype-r6.html")).to_be_visible()
    expect(today_docs.get_by_text("design-r6.md")).to_be_hidden()

    # Clicking file row in Overview · Today jumps into Documents tab focused on that file
    today_docs.get_by_role("button", name=re.compile("prototype-r6.html")).click()
    docs_root = page.get_by_test_id("task-board-documents")
    expect(docs_root).to_be_visible()
    expect(docs_root.get_by_role("heading", name="prototype-r6.html")).to_be_visible()
    expect(
        docs_root.frame_locator('iframe[title="HTML preview"]').get_by_text("Prototype preview")
    ).to_be_visible()
    assert any("focus_uid=u-open-1" in url for url in calls["tasks"])

    # No horizontal overflow on the documents root across 1440 / 1180 / 390
    assert_layout(docs_root, f"task-board-documents-jump-{width}", tmp_path)

    # 2) Clear Overview file click path by navigating fresh for strict lazy-load check
    page.reload()
    calls["filesystem"].clear()
    docs_root = page.get_by_test_id("task-board-documents")
    expect(docs_root.get_by_role("button", name=re.compile("Documents web"))).to_be_visible()
    assert len(calls["filesystem"]) == 0, (
        "Viewer must not prefetch files before a file row is clicked"
    )

    # Left tree on compact viewports opens via toggle button; wide shows permanently
    if width < 1180:
        toggle = docs_root.get_by_role("button", name="Projects & series")
        expect(toggle).to_be_visible()
        toggle.click()
    tree_nav = docs_root.get_by_role("navigation", name="Documents")
    expect(tree_nav.get_by_role("button", name=re.compile("Omnigent"))).to_be_visible()
    tree_nav.get_by_role("button", name=re.compile("Omnigent")).click()
    expect(tree_nav.get_by_role("button", name="TKB Task board 2")).to_be_visible()
    expect(tree_nav.get_by_text("Series finished")).to_be_visible()
    expect(tree_nav.get_by_text("Tasks without a series")).to_be_visible()

    if width < 1180:
        tree_nav.get_by_role("button", name="Tasks without a series").click()
        expect(docs_root.get_by_text("No series task")).to_be_visible()
        docs_root.get_by_role("button", name="Projects & series").click()
        tree_nav.get_by_role("button", name=re.compile(r"^All documents")).click()

    # Open first task, inspect Markdown file -> loads viewer via /filesystem/
    docs_root.get_by_role("button", name=re.compile("Documents web")).click()
    md_btn = docs_root.get_by_role("button", name=re.compile("design-r6.md"))
    expect(md_btn).to_be_visible()
    md_btn.click()
    expect(docs_root.get_by_role("heading", name="design-r6.md")).to_be_visible()
    expect(docs_root.get_by_text("Rendered via Documents viewer.")).to_be_visible()
    assert len(calls["filesystem"]) >= 1

    if width < 720:
        docs_root.get_by_role("button", name="Task DOCS-27").click()
        panel = page.get_by_role("complementary", name="Selected item details")
        expect(panel.get_by_role("region", name="Details: Documents web")).to_be_visible()
        expect(docs_root.get_by_role("heading", name="design-r6.md")).to_be_hidden()
        panel.get_by_role("button", name="Back in details").click()
        expect(panel).to_be_hidden()
        expect(docs_root.get_by_role("heading", name="design-r6.md")).to_be_visible()
        back_btn = docs_root.get_by_role("button", name="Back")
        expect(back_btn).to_be_visible()
        back_btn.click()
        expect(docs_root.get_by_role("heading", name="design-r6.md")).to_be_hidden()

    if width == 1440:
        docs_root.get_by_role("button", name=re.compile(r"retired-report\.html")).click()
        frame = docs_root.frame_locator('iframe[title="HTML preview from Git"]')
        expect(frame.get_by_role("heading", name="Retired report from Git")).to_be_visible()
        expect(frame.locator("head > meta[http-equiv='Content-Security-Policy']")).to_have_count(1)
        expect(docs_root.locator('iframe[title="HTML preview from Git"]')).to_have_attribute(
            "sandbox", ""
        )

    # Switch to second task (oversized 5 MB & no-live-session checks)
    docs_root.get_by_role("button", name=re.compile("No series task")).click()
    expect(docs_root.get_by_role("button", name=re.compile(r"design-r6\.md"))).to_be_hidden()
    huge_btn = docs_root.get_by_role("button", name=re.compile("huge-bundle.html"))
    expect(huge_btn).to_be_visible()
    huge_btn.click()
    expect(docs_root.get_by_text("exceeds 5 MB viewer cap")).to_be_visible()

    if width < 720:
        docs_root.get_by_role("button", name="Back").click()

    offline_btn = docs_root.get_by_role("button", name=re.compile("offline-notes.md"))
    fs_before = len(calls["filesystem"])
    offline_btn.click()
    expect(docs_root.get_by_text("No live session on workstation-none")).to_be_visible()
    assert len(calls["filesystem"]) == fs_before

    if width < 720:
        docs_root.get_by_role("button", name="Back").click()

    # Save current filter modal writes to task_board preferences
    docs_root.get_by_role("button", name="Save…").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("textbox").fill("Recent HTML specs")
    with page.expect_response(
        lambda response: (
            response.request.method == "PATCH"
            and urlparse(response.url).path == "/v1/me/preferences/task_board"
        )
    ) as patch:
        dialog.get_by_role("button", name="Save", exact=True).click()
    assert patch.value.ok
    expect(dialog).to_have_count(0)
    assert any("Recent HTML specs" in entry for entry in calls["prefs"])


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_task_board_documents_rows_chips_overflow_and_alias_live(
    page: Page,
    browser_contract: BrowserContract,
    appearance_url: str,
    width: int,
    height: int,
) -> None:
    many_tasks = [
        {
            "source_id": "feed",
            "uid": f"u-bulk-{idx:02d}",
            "key": f"DOC-{100 + idx}",
            "title": f"Document list spacing item #{idx:02d}",
            "project_key": "proj-1",
            "group_id": "TKB",
            "closed": False,
            "archived": False,
            "n": 1,
            "last": NOW_ISO,
        }
        for idx in range(1, 27)
    ]
    long_rel_path = (
        "docs/reports/2026/12/item-01/very-long-verification-acceptance-document-path_report.md"
    )
    offline_long_path = (
        "/opt/work/archive/subproject-alpha/docs/reports/2026/12/"
        "item-01/offline-very-long-verification-path-summary_notes.md"
    )
    alias_files = [
        {
            "id": "file-alias-live",
            "source_id": "feed",
            "uid": "u-bulk-01",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "WS-SHORT",
            "host_id": "host-alpha",
            "name": "very-long-verification-acceptance-document-path_report.md",
            "path": long_rel_path,
            "host_path": f"/opt/work/project/{long_rel_path}",
            "ext": "md",
            "kind": "md",
            "size": 1024,
            "modified": NOW_ISO,
            "old": False,
            "version": None,
        },
        {
            "id": "file-offline-long",
            "source_id": "feed",
            "uid": "u-bulk-01",
            "project_key": "proj-1",
            "group_id": "TKB",
            "host": "workstation-off",
            "name": "offline-very-long-verification-path-summary_notes.md",
            "path": offline_long_path,
            "ext": "md",
            "kind": "md",
            "size": 1024,
            "modified": NOW_ISO,
            "old": False,
            "version": None,
        },
    ]

    overview = empty_task_board_overview(NOW_ISO)
    overview["docs_today"] = {
        "n": 2,
        "by_kind": {"html": 0, "md": 2, "image": 0, "pdf": 0, "other": 0},
        "rows": alias_files,
    }
    overview["projects"] = [{"key": "proj-1", "name": "Omnigent"}]
    task_detail = {
        "uid": "u-bulk-01",
        "title": "Document list spacing item #01",
        "omnigent.ai:source": "feed",
        "omnigent.ai:key": "DOC-101",
        "omnigent.ai:workedBy": [{"session": "sess-alias", "host": "WS-SHORT", "from": NOW_ISO}],
    }
    live_session = {
        "id": "sess-alias",
        "title": "Active host session",
        "status": "running",
        "host_id": "host-alpha",
        "host_online": True,
        "runner_online": True,
        "hostObservation": {"hostOnline": True, "runnerOnline": True},
        "updated_at": int(time.time()),
    }

    stored_prefs: dict[str, Any] = {"defaultView": "documents"}
    browser_contract.json(
        "/v1/info",
        {
            "task_board_enabled": True,
            "task_board_native_attention_enabled": True,
            "single_user": True,
            "features": {},
        },
    )
    browser_contract.json(
        "/v1/me",
        lambda _req: {
            "user_id": "local",
            "is_admin": True,
            "preferences": {"version": 1, "settings": {"task_board": dict(stored_prefs)}},
        },
    )
    browser_contract.json(
        "/v1/me/preferences",
        lambda _req: {"version": 1, "settings": {"task_board": dict(stored_prefs)}},
    )
    browser_contract.json(
        "/v1/me/preferences/task_board",
        lambda _req: {"version": 1, "settings": {"task_board": dict(stored_prefs)}},
        method="PATCH",
    )
    browser_contract.json("/v1/me/tasks/overview", overview)
    browser_contract.json("/v1/me/tasks", {"entries": [task_detail], "updated": NOW_ISO})
    browser_contract.json("/v1/me/tasks/item", task_detail)
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    browser_contract.json("/v1/me/tasks/attention", {"items": [], "clearedSinceYesterday": 0})
    browser_contract.json("/v1/me/tasks/attention/item", {"checklist": [], "events": []})
    browser_contract.json(
        "/v1/me/attention/settings",
        {
            "personal": {
                "timezone": "UTC",
                "auto_watch": {"created": False, "dispatched": False, "replied": False},
                "window_minutes": 30,
                "wake_cap_hour": 2,
                "wake_cap_day": 20,
                "quiet_hours": {"enabled": False, "start": "22:00", "end": "08:00"},
                "digests": [],
            },
            "project": {"coordinator_session_id": None, "close_gate": "off"},
        },
    )
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/me/sessions", {"items": [live_session], "next_cursor": None})
    browser_contract.json(
        "/v1/sessions", {"data": [live_session], "has_more": False, "last_id": None}
    )
    browser_contract.json("/v1/sessions/sess-alias", live_session)
    browser_contract.json(
        "/v1/system/status",
        {
            "hosts": [
                {"host_id": "host-alpha", "name": "Workstation Registered", "state": "online"},
                {"host_id": "host-off", "name": "workstation-off", "state": "offline"},
            ],
            "findings": [],
            "level": "ok",
        },
    )
    browser_contract.json(
        "/v1/me/tasks/files/tree",
        lambda req: (
            {
                "project": "proj-1",
                "name": "Omnigent",
                "series": [],
            }
            if parse_qs(urlparse(req.url).query).get("project")
            else {
                "total": 27,
                "projects": [
                    {
                        "project": "proj-1",
                        "name": "Omnigent",
                        "hosts": [{"host": "", "n": 5}, {"host": "WS-SHORT", "n": 22}],
                        "n": 27,
                        "last": NOW_ISO,
                    }
                ],
            }
        ),
    )
    browser_contract.json(
        "/v1/me/tasks/files/tasks",
        {
            "tasks": many_tasks,
            "next_cursor": None,
            "capped": False,
            "matched": {"tasks": 26, "files": 26},
            "closed_matched": {"tasks": 0, "files": 0},
            "scope_files": 27,
        },
    )
    browser_contract.json("/v1/me/tasks/files", {"files": alias_files, "capped": False})
    browser_contract.route(
        f"{browser_contract.base_url}/v1/sessions/sess-alias/resources/environments/default/filesystem/**",
        lambda route: route.fulfill(
            content_type="text/markdown",
            body="# Alias Live Host Loaded\n\nContent opened via online host session.",
        ),
    )

    page.set_viewport_size({"width": width, "height": height})
    page.goto(appearance_url + "/frame/task-board#tab=documents")
    docs_root = page.get_by_test_id("task-board-documents")
    expect(docs_root.get_by_role("button", name=re.compile("DOC-101"))).to_be_visible()

    # Empty viewer explanatory hint removed
    expect(docs_root.get_by_text("Files load only when clicked")).to_have_count(0)

    # 26 task rows do not compress or overlap
    row_rects = docs_root.locator(".tb-docs-task").evaluate_all(
        """els => els.slice(0, 12).map(e => {
            const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, height: r.height};
        })"""
    )
    assert len(row_rects) == 12, row_rects
    assert all(r["height"] >= 30 for r in row_rects), row_rects
    for i in range(len(row_rects) - 1):
        assert row_rects[i + 1]["top"] >= row_rects[i]["bottom"] - 1, row_rects

    # Empty host string is omitted even if supplied to tree
    if width < 1180:
        docs_root.get_by_role("button", name="Projects & series").click()
    chip_texts = docs_root.locator(".tb-docs-host-chip").all_inner_texts()
    assert chip_texts == ["WS-SHORT"], chip_texts
    if width < 1180:
        docs_root.locator(".tb-docs-drawer-backdrop").click(
            position={"x": width - 20, "y": height // 2}
        )

    # File with short host alias + resolved host_id/host_path loads live via active host session
    docs_root.get_by_role("button", name=re.compile("DOC-101")).click()
    docs_root.get_by_role("button", name=re.compile("very-long-verification-acceptance")).click()
    expect(docs_root.get_by_text("Content opened via online host session.")).to_be_visible()

    if width < 720:
        docs_root.get_by_role("button", name="Back").click()

    # Offline notice wraps long host path cleanly inside container without horizontal overflow
    docs_root.get_by_role("button", name=re.compile("offline-very-long")).click()
    notice_geom = docs_root.locator(".tb-docs-notice-path").first.evaluate(
        """el => {
            const box = el.getBoundingClientRect();
            const host = el.closest('.tb-docs-viewer') || el.parentElement;
            const viewer = host.getBoundingClientRect();
            return {
                scrollWidth: el.scrollWidth,
                clientWidth: el.clientWidth,
                rightDiff: box.right - viewer.right,
            };
        }"""
    )
    assert notice_geom["scrollWidth"] <= notice_geom["clientWidth"] + 1, notice_geom
    assert notice_geom["rightDiff"] <= 1, notice_geom
