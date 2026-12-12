"""A task's related file is checked on click against a fixture repository's real state."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, expect

from omnigent.host.file_state import file_state
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.task_board_contract import empty_task_board_overview
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url

_HOST = "workstation.example.test"
_HOST_ID = "5f0c2a1e9b7d4c3a8e6f1d2b3c4a5e6f"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _fixture_repository(root: Path) -> tuple[str, str]:
    """A repository with ``kept.md`` present and ``plan.md`` removed by a commit."""
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "kept.md").write_text("still here\n")
    (root / "plan.md").write_text("# plan, last version\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "add plan")
    version = _git(root, "rev-parse", "HEAD")
    _git(root, "rm", "-q", "plan.md")
    _git(root, "commit", "-q", "-m", "clean up plan")
    return version, _git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("width", [1280, 390])
def test_task_file_checked_on_click_shows_removed_file_git_version(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    tmp_path: Path,
    output_path: str,
    width: int,
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    page.clock.set_fixed_time(now)
    root = tmp_path / "work"
    version, removing = _fixture_repository(root)
    browser_contract.json(
        "/v1/info",
        {
            "single_user": True,
            "accounts_enabled": False,
            "features": {},
            "task_board_enabled": True,
        },
    )
    preferences = {
        "user_id": "local",
        "is_admin": True,
        "preferences": {
            "version": 1,
            "settings": {
                "session_navigation": {"showTaskBoard": True},
                "task_board": {"defaultView": "routes", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
    browser_contract.json(
        "/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}}
    )
    browser_contract.json(
        "/v1/me/preferences/keep_warm/convert", {"layers": {}, "already": True}, method="POST"
    )
    browser_contract.json(
        "/v1/system/settings",
        {"health_check": {"project_id": None, "host_id": None, "prompt": None}},
    )
    browser_contract.json(
        "/v1/system/status",
        {"hosts": [{"host_id": _HOST_ID, "name": _HOST}], "findings": [], "level": "ok"},
    )
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/me/tasks/overview", empty_task_board_overview(now.isoformat()))
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json(
        "/v1/sessions", {"data": [], "has_more": False, "last_id": None, "first_id": None}
    )
    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {
                    "id": "tracker",
                    "name": "Tracker",
                    "source": None,
                    "created": now.isoformat(),
                    "counts": {"open": 1, "closed": 0, "gone": 0},
                    "issues": [],
                }
            ]
        },
    )
    task = {
        "uid": "files-1",
        "title": "Review the plan files",
        "progress": "in-process",
        "created": (now - timedelta(hours=3)).isoformat(),
        "updated": (now - timedelta(hours=1)).isoformat(),
        "omnigent.ai:source": "tracker",
        "omnigent.ai:sourceDisplay": {
            "version": 1,
            "rows": [
                {
                    "id": "kept",
                    "label": "Notes",
                    "value": str(root / "kept.md"),
                    "file": {"host": _HOST},
                },
                {
                    "id": "plan",
                    "label": "Plan",
                    "value": str(root / "plan.md"),
                    "file": {"host": _HOST},
                },
            ],
        },
    }
    browser_contract.json("/v1/me/tasks", {"entries": [task], "updated": now.isoformat()})
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": now.isoformat(),
            "openProject": "src:tracker",
            "openGroup": None,
            "projects": [
                {
                    "key": "src:tracker",
                    "name": "Tracker",
                    "open": 1,
                    "activeOpen": 1,
                    "shelved": 0,
                    "now": 1,
                    "stopped": 0,
                    "wait": 0,
                    "run": 0,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "",
                            "name": None,
                            "open": 1,
                            "activeOpen": 1,
                            "shelved": 0,
                            "now": 1,
                            "stopped": 0,
                            "wait": 0,
                            "run": 0,
                        }
                    ],
                }
            ],
            "seriesDone": None,
        },
    )
    browser_contract.json("/v1/me/tasks/item", task)
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    browser_contract.json("/v1/me/tasks/closed-counts", {"days": []})
    asked: list[dict[str, list[str]]] = []

    def answer(request: Request) -> dict[str, object]:
        query = parse_qs(urlparse(request.url).query)
        asked.append(query)
        state = file_state(query["path"][0], content=query.get("content") == ["true"])
        return {"object": "host.file_state", **state}

    browser_contract.json(f"/v1/hosts/{_HOST_ID}/file-state", answer)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 900})

    page.goto(appearance_url + "/task-board")
    page.get_by_role("button", name="Review the plan files").first.click()
    detail = page.get_by_role("region", name="Details: Review the plan files")
    files = detail.locator(".tb-file-row")
    expect(files).to_have_count(2)
    assert asked == []

    plan = files.filter(has_text="plan")
    plan.get_by_role("button", name="Open", exact=True).click()
    expect(plan.get_by_text("Removed", exact=True)).to_be_visible()
    expect(plan.get_by_text(f"Removed in {removing[:7]}: clean up plan")).to_be_visible()
    plan.get_by_role("button", name=f"View last version in Git {version[:7]}").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("note")).to_contain_text(
        f"Showing the version in Git {version[:7]}."
    )
    expect(dialog.get_by_text("# plan, last version")).to_be_visible()
    page.screenshot(path=str(Path(output_path) / f"task-file-removed-version-{width}.png"))
    page.keyboard.press("Escape")

    kept = files.filter(has_text="kept")
    kept.get_by_role("button", name="Open", exact=True).click()
    expect(kept.get_by_text("File is there")).to_be_visible()
    page.screenshot(path=str(Path(output_path) / f"task-file-states-{width}.png"))

    # One request per click; content only when a version is viewed.
    assert [(query["path"][0], "content" in query) for query in asked] == [
        (str(root / "plan.md"), False),
        (str(root / "plan.md"), True),
        (str(root / "kept.md"), False),
    ]
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0
    assert not errors
