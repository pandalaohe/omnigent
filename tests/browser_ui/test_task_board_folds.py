"""The built task card: folds that open where they sit, and relations bounded to what is shown."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.task_board_contract import empty_task_board_overview
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url

SOURCE = "feed"
CHILDREN = 352
OPEN_CHILDREN = 22
GONE_CHILDREN = 5
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
WIDTHS = [(1440, 900), (390, 844)]


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _child(index: int) -> str:
    return f"child-{index:03d}"


def _child_summary(index: int) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "uid": _child(index),
        "title": f"Child task {index:03d}",
        "omnigent.ai:source": SOURCE,
        "omnigent.ai:key": f"K-{index:03d}",
        "progress": "in-process" if index < OPEN_CHILDREN else "completed",
        "updated": _stamp(NOW - timedelta(hours=1)),
    }
    if index >= OPEN_CHILDREN:
        summary["progressUpdated"] = _stamp(NOW - timedelta(minutes=index))
    return summary


def _lead() -> dict[str, Any]:
    related = {
        _child(i): {"@type": "Relation", "relation": {"child": True}} for i in range(CHILDREN)
    }
    related["boss"] = {"@type": "Relation", "relation": {"parent": True}}
    targets = {
        uid: {"source": SOURCE, "uid": uid}
        for uid in related
        if uid == "boss" or int(uid.split("-")[1]) < CHILDREN - GONE_CHILDREN
    }
    states: dict[str, dict[str, str]] = {"boss": {"progress": "in-process"}}
    for i in range(CHILDREN - GONE_CHILDREN):
        summary = _child_summary(i)
        states[_child(i)] = {"progress": summary["progress"]}
        if "progressUpdated" in summary:
            states[_child(i)]["closed"] = summary["progressUpdated"]
    spans = [
        {
            "session": f"00000000-0000-4000-8000-{i:012d}",
            "agent": "codex",
            "host": "workstation",
            "from": _stamp(NOW - timedelta(days=9 - i)),
            "to": _stamp(NOW - timedelta(days=9 - i, hours=-2)),
        }
        for i in range(8)
    ]
    return {
        "uid": "lead",
        "title": "Coordinate the release",
        "omnigent.ai:source": SOURCE,
        "progress": "in-process",
        "updated": _stamp(NOW - timedelta(hours=2)),
        "omnigent.ai:next": "Ship it: (1) build (2) test (3) release",
        "relatedTo": related,
        "omnigent.ai:relatedTargets": targets,
        "omnigent.ai:relationStates": states,
        "omnigent.ai:unresolved": [_child(i) for i in range(CHILDREN - GONE_CHILDREN, CHILDREN)],
        "omnigent.ai:workedBy": spans,
        "omnigent.ai:checklist": [
            {"state": "done", "text": "Cut the branch"},
            {"state": "open", "text": "Publish notes"},
        ],
    }


def _board(page: Page, browser_contract: BrowserContract) -> list[list[dict[str, Any]]]:
    """Serve one board whose lead task has 352 children; return the lookup calls made."""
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
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/me/tasks/overview", empty_task_board_overview(_stamp(NOW)))
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {
                    "id": SOURCE,
                    "name": "Feed",
                    "source": None,
                    "created": _stamp(NOW),
                    "issues": [],
                }
            ]
        },
    )
    lead = _lead()
    listed = [
        {key: value for key, value in lead.items() if not key.startswith("omnigent.ai:relation")},
        {
            "uid": "boss",
            "title": "Run the programme",
            "omnigent.ai:source": SOURCE,
            "progress": "in-process",
            "updated": _stamp(NOW),
        },
        *(_child_summary(i) for i in range(3)),
    ]
    browser_contract.json("/v1/me/tasks", {"entries": listed, "updated": _stamp(NOW)})
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": _stamp(NOW),
            "openProject": f"src:{SOURCE}",
            "openGroup": None,
            "projects": [
                {
                    "key": f"src:{SOURCE}",
                    "name": "Feed",
                    "open": len(listed),
                    "activeOpen": len(listed),
                    "shelved": 0,
                    "now": len(listed),
                    "wait": 0,
                    "run": 0,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "",
                            "name": None,
                            "open": len(listed),
                            "activeOpen": len(listed),
                            "shelved": 0,
                            "now": len(listed),
                            "wait": 0,
                            "run": 0,
                        }
                    ],
                }
            ],
            "seriesDone": None,
        },
    )
    browser_contract.json("/v1/me/tasks/item", lambda _request: lead)
    calls: list[list[dict[str, Any]]] = []

    def lookup(request: Request) -> dict[str, Any]:
        refs = request.post_data_json["refs"]
        calls.append(refs)
        return {
            "entries": [
                _child_summary(int(ref["uid"].split("-")[1]))
                for ref in refs
                if ref["uid"].startswith("child-")
            ]
        }

    browser_contract.json("/v1/me/tasks/lookup", lookup, method="POST")
    page.clock.set_fixed_time(NOW)
    return calls


@pytest.fixture
def card_page(page: Page, appearance_url: str, browser_contract: BrowserContract):
    def open_card(width: int, height: int) -> list[list[dict[str, Any]]]:
        page.set_viewport_size({"width": width, "height": height})
        calls = _board(page, browser_contract)
        page.goto(
            appearance_url
            + "/task-board?detail="
            + quote(json.dumps([SOURCE, "lead"], separators=(",", ":")))
        )
        expect(page.get_by_role("region", name="Details: Coordinate the release")).to_be_visible()
        return calls

    return open_card


@pytest.mark.parametrize(("width", "height"), WIDTHS)
def test_card_shows_ten_relations_and_pages_the_rest(card_page, page: Page, width, height) -> None:
    calls = card_page(width, height)
    card = page.get_by_role("region", name="Details: Coordinate the release")
    relations = card.get_by_role("region", name="Upstream and downstream")
    downstream = relations.locator(".tb-card-rel-side").nth(1)
    expect(downstream.locator(".tb-card-rel")).to_have_count(10)
    expect(downstream.get_by_role("button", name="+342 more (see all)")).to_be_visible()
    expect(downstream.locator(".tb-card-rel-kind")).to_have_text(
        "Children 352 open 22 · closed 325 · not on this board 5"
    )
    expect(card.locator(".tb-card-steps li")).to_have_count(3)
    expect(card.get_by_role("region", name="Checklist")).to_contain_text("1/2")
    expect(card.get_by_role("region", name="Linked sessions")).to_contain_text(
        "3 earlier sessions"
    )
    # Titles from the lookup are on screen, so its request has been answered.
    expect(downstream).to_contain_text("Child task 009")
    # Card open: one lookup for the shown relations the board has not loaded.
    assert len(calls) == 1 and len(calls[0]) <= 20, calls

    downstream.get_by_role("button", name="+342 more (see all)").click()
    overlay = page.get_by_role("dialog")
    expect(overlay.locator("summary")).to_have_text(
        ["Children · Open 22", "Children · Closed 325", "Children · Not on this board 5"]
    )
    open_group = overlay.locator(".tb-fold-block").nth(0)
    expect(open_group.locator(".tb-card-rel")).to_have_count(OPEN_CHILDREN)
    closed_group = overlay.locator(".tb-fold-block").nth(1)
    expect(closed_group.locator(".tb-card-rel")).to_have_count(0)
    before = len(calls)
    closed_group.locator("summary").click()
    expect(closed_group.locator(".tb-card-rel")).to_have_count(50)
    closed_group.get_by_role("button", name="Next page").click()
    expect(closed_group).to_contain_text("2/7")
    expect(closed_group).to_contain_text("Child task 072")
    # One lookup per page of 50, only for folds that are open.
    assert all(len(refs) <= 50 for refs in calls[before:]), calls[before:]
    assert len(calls) - before == 2, calls[before:]
    page.go_back()
    expect(overlay).not_to_be_visible()
    expect(card).to_be_visible()


PROBE = """([root, i, block]) => {
  const s = [...document.querySelector(root).querySelectorAll('details > summary')]
    .filter(e => e.offsetParent)[i];
  if (!s) return null;
  s.scrollIntoView({block});
  const r = s.getBoundingClientRect();
  const x = r.left + Math.min(r.width / 2, 60), y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y);
  return {text: s.textContent.trim().slice(0, 40), ok: !!hit && (hit === s || s.contains(hit)),
          x, y, h: r.height, fold: s.parentElement.classList.contains('tb-fold-block'),
          blocker: hit ? hit.tagName + '.' + hit.className : null};
}"""
OPEN_STATE = """([root, i]) => [...document.querySelector(root)
  .querySelectorAll('details > summary')].filter(e => e.offsetParent)[i].parentElement.open"""


def _check_folds(page: Page, where: str, root: str) -> list[str]:
    """Click every visible fold under `root` twice, at the viewport bottom and centre."""
    failures: list[str] = []
    count = page.evaluate(
        "root => [...document.querySelector(root).querySelectorAll('details > summary')]"
        ".filter(e => e.offsetParent).length",
        root,
    )
    assert count, f"no folds on {where}"
    for index in range(count):
        for block in ("end", "center"):
            probe = page.evaluate(PROBE, [root, index, block])
            if probe is None:
                continue
            label = f"{where} {block} {probe['text']!r}"
            if probe["fold"] and probe["h"] < 34:
                failures.append(f"{label}: {probe['h']} px high")
            if not probe["ok"]:
                failures.append(f"{label}: covered by {probe['blocker']}")
                continue
            for _ in range(2):
                was = page.evaluate(OPEN_STATE, [root, index])
                page.mouse.click(probe["x"], probe["y"])
                page.wait_for_timeout(60)
                if page.evaluate(OPEN_STATE, [root, index]) == was:
                    failures.append(f"{label}: did not toggle")
                    break
                probe = page.evaluate(PROBE, [root, index, block])
    return failures


@pytest.mark.parametrize(("width", "height"), WIDTHS)
def test_every_card_fold_opens_where_it_sits(card_page, page: Page, width, height) -> None:
    card_page(width, height)
    failures = _check_folds(page, "card", ".tb-dc")
    card = page.get_by_role("region", name="Details: Coordinate the release")
    card.get_by_role("button", name="+342 more (see all)").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    page.wait_for_timeout(400)  # let the dialog's open animation finish before measuring
    failures += _check_folds(page, "overlay", "[role=dialog]")
    assert not failures, "\n".join(failures)
