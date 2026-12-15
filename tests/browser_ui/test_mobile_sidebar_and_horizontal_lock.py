"""Browser contracts for mobile horizontal lock, unified sidebar scroll, and touch section drag."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import (
    appearance_features as appearance_features,
)
from tests.browser_ui.test_sessions_appearance import (
    appearance_url as appearance_url,
)

_LAYOUT_KEY = "omnigent:sidebar-layout"
_EXPANDED_PROJECTS_KEY = "omnigent:expanded-project-sections"
_DRAWER = 'aside[aria-label="Conversations"]'
_NAV = f"{_DRAWER} nav"

_HORIZONTAL_LOCK_AUDIT_JS = """() => {
  const vw = window.innerWidth;
  const allowSelector = [
    '[role="tablist"]',
    '.tb-tabs',
    '.usage-tabs',
    '.ua-section-nav',
    '[data-horizontal-scroll]',
    'table',
    '.table-wrap',
    '[role="grid"]',
    'pre',
    '.cm-scroller',
    '.monaco-editor',
    '.shiki',
    '[data-streamdown="table-wrapper"]',
  ].join(', ');
  const isAllowlisted = (el) => Boolean(el.closest(allowSelector));
  const scrollers = [];
  const overflows = [];

  const clippingAncestorRight = (el) => {
    if (getComputedStyle(el).position === 'fixed') return vw;
    let parent = el.parentElement;
    while (parent && parent !== document.body) {
      const ps = getComputedStyle(parent);
      if (
        ps.overflowX === 'hidden' ||
        ps.overflowX === 'clip' ||
        ps.overflowX === 'auto' ||
        ps.overflowX === 'scroll'
      ) {
        return parent.getBoundingClientRect().right;
      }
      parent = parent.parentElement;
    }
    return vw;
  };

  for (const el of document.querySelectorAll('*')) {
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (el.getAttribute('aria-hidden') === 'true') continue;
    if (el.closest('[inert], [data-collapsed="true"]')) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 1 && r.height <= 1) continue;
    if (r.width <= 0 || r.height <= 0 || r.right <= 1 || r.left >= vw - 1) continue;
    if (isAllowlisted(el)) continue;

    if (style.overflowX === 'auto' || style.overflowX === 'scroll') {
      const before = el.scrollLeft;
      el.scrollLeft = 40;
      const moved = el.scrollLeft;
      el.scrollLeft = before;
      if (el.scrollWidth > el.clientWidth + 1 || moved !== before) {
        scrollers.push({
          tag: el.tagName,
          testId: el.getAttribute('data-testid'),
          cls: typeof el.className === 'string' ? el.className.slice(0, 80) : '',
          scrollWidth: Math.round(el.scrollWidth),
          clientWidth: Math.round(el.clientWidth),
          moved,
        });
      }
    } else if (style.overflowX === 'visible') {
      const clipRight = clippingAncestorRight(el);
      if (r.right > clipRight + 2.0) {
        overflows.push({
          tag: el.tagName,
          testId: el.getAttribute('data-testid'),
          cls: typeof el.className === 'string' ? el.className.slice(0, 80) : '',
          right: Math.round(r.right),
          clipRight: Math.round(clipRight),
        });
      }
    }
  }

  return {
    docScrollWidth: Math.round(document.documentElement.scrollWidth),
    innerWidth: vw,
    scrollers,
    overflows,
  };
}"""


def _seed_contract_routes(contract: BrowserContract, *, project_count: int = 12) -> dict[str, Any]:
    now_s = datetime(2026, 12, 14, 12, 9, tzinfo=UTC).timestamp()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s))
    projects = [
        {"id": f"proj-{i:02d}", "name": f"Project {i:02d}", "icon": None}
        for i in range(1, project_count + 1)
    ]
    sessions = [
        {
            "id": "sess-pin-1",
            "object": "conversation",
            "title": "Pinned session example with a longer title to verify truncation",
            "agent_id": "agent-1",
            "agent_name": "Agent Alpha",
            "host_id": "host-a",
            "project_id": "proj-02",
            "workspace": "/opt/work/example/project-02",
            "status": "idle",
            "foreground_status": "idle",
            "liveness": "stopped",
            "livenessState": "stopped",
            "harness": "claude-native",
            "created_at": now_s - 3600,
            "updated_at": now_s - 30,
            "labels": {"omnigent.pinned": "1000"},
            "permission_level": None,
        },
        {
            "id": "sess-proj-2",
            "object": "conversation",
            "title": "Project two active session row",
            "agent_id": "agent-1",
            "agent_name": "Agent Alpha",
            "host_id": "host-a",
            "project_id": "proj-02",
            "workspace": "/opt/work/example/project-02",
            "status": "running",
            "foreground_status": "running",
            "liveness": "running",
            "livenessState": "running",
            "harness": "codex-native",
            "created_at": now_s - 1800,
            "updated_at": now_s - 10,
            "labels": {},
            "permission_level": None,
        },
    ]

    contract.json(
        "/v1/info",
        {
            "accounts_enabled": False,
            "single_user": True,
            "task_board_enabled": True,
            "task_board_native_attention_enabled": True,
            "usage_board_enabled": True,
            "features": {
                "usage_page": True,
                "automations_v2": True,
                "workflows": True,
                "spaces": True,
                "sidebar_grouping_ui": True,
            },
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
        },
    )
    contract.json("/v1/sessions/projects", projects)
    contract.json(
        "/v1/projects",
        {"object": "list", "data": projects, "has_more": False, "last_id": None},
    )
    contract.json(
        "/v1/projects/order",
        {"ordered_project_ids": [p["id"] for p in projects], "sort_mode": "manual"},
    )
    contract.json(
        "/v1/me/recent-sessions",
        {"data": sessions, "first_id": None, "last_id": None, "has_more": False},
    )
    contract.json(
        "/v1/me/preferences",
        {
            "version": 1,
            "settings": {
                "session_navigation": {"showTaskBoard": True},
                "task_board": {"theme": "dark", "defaultView": "overview"},
                "usage_context": {"version": 6, "board": {}},
            },
        },
    )
    pref_pattern = re.compile(rf"^{re.escape(contract.base_url)}/v1/me/preferences(?:/.*)?$")
    contract.json(pref_pattern, {"ok": True, "version": 1, "settings": {}}, method="PATCH")
    contract.json(pref_pattern, {"ok": True, "version": 1, "settings": {}}, method="PUT")

    def sessions_handler(request):
        url = urlparse(request.url)
        query = url.query
        if "pinned=" in query:
            rows = [sessions[0]]
        elif "project=Project+01" in query or "project=Project%2001" in query:
            rows = []
        elif "project=" in query:
            rows = [sessions[1]]
        elif "archived_only=" in query:
            rows = []
        else:
            rows = sessions
        return {
            "object": "list",
            "data": rows,
            "first_id": rows[0]["id"] if rows else None,
            "last_id": rows[-1]["id"] if rows else None,
            "has_more": False,
        }

    contract.json("/v1/sessions", sessions_handler)
    contract.json(
        "/v1/sessions/archived-facets",
        {"projects": [], "host_ids": [], "agent_names": []},
    )
    contract.json("/v1/me/sessions", {"items": [], "next_cursor": None})
    contract.json(
        "/health",
        {"sessions": {s["id"]: {"runner_online": True, "host_online": True} for s in sessions}},
    )
    contract.json(
        re.compile(rf"^{re.escape(contract.base_url)}/v1/spaces/sessions/[^/]+(?:/.*)?(?:\?.*)?$"),
        {"items": [], "choices": [], "next_cursor": None},
    )

    empty_list = {
        "object": "list",
        "data": [],
        "first_id": None,
        "last_id": None,
        "has_more": False,
    }
    contract.json("/v1/sessions/sess-pin-1", sessions[0])
    contract.json(
        "/v1/sessions/sess-pin-1/items",
        {
            "object": "list",
            "data": [
                {
                    "id": "msg-u1",
                    "response_id": "resp-1",
                    "type": "message",
                    "role": "user",
                    "status": "completed",
                    "content": [{"type": "input_text", "text": "Check mobile layout lock."}],
                },
                {
                    "id": "msg-a1",
                    "response_id": "resp-1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Mobile horizontal lock active."}],
                },
            ],
            "first_id": "msg-a1",
            "last_id": "msg-u1",
            "has_more": False,
        },
    )
    contract.sse("/v1/sessions/sess-pin-1/stream", ": keepalive\n\n")
    contract.json(
        "/v1/sessions/sess-pin-1/agent",
        {
            "id": "agent-1",
            "object": "agent",
            "name": "Agent Alpha",
            "description": "Example agent",
            "harness": "claude-native",
            "mcp_servers": [],
            "policies": [],
            "terminals": [],
        },
    )
    contract.json("/v1/sessions/sess-pin-1/model-options", {"models": []})
    contract.json(
        "/v1/sessions/sess-pin-1/auto-rotation",
        {
            "eligible": False,
            "ineligible_reason": "harness",
            "harness": None,
            "enabled": False,
            "compactions_setting": 4,
            "remaining_pct_setting": 25,
            "sources": {
                "enabled": "default",
                "compactions": "default",
                "remaining_pct": "default",
            },
            "compactions": 0,
            "remaining_pct": None,
            "approximate": [],
            "due": False,
            "rotation_pending": False,
        },
    )
    contract.json(
        "/v1/sessions/sess-pin-1/standing-approval",
        {"root_id": "sess-pin-1", "record": {"kinds": [], "exceptions": [], "since": 0}},
    )
    contract.json(
        "/v1/sessions/sess-pin-1/standing-pass",
        {"root_id": "sess-pin-1", "record": {"kinds": [], "exceptions": [], "since": 0}},
    )
    contract.json(
        "/v1/sessions/sess-pin-1/host-terminals",
        {"terminals": [], "complete": True},
    )
    contract.json(
        "/v1/sessions/sess-pin-1/resources/environments/default",
        {"metadata": {"root": "/opt/work/example/project-02"}},
    )
    contract.json(
        re.compile(
            rf"^{re.escape(contract.base_url)}/v1/sessions/sess-pin-1/"
            r"(?:comments|child_sessions|side_chats|policies|resources/.*)"
        ),
        empty_list,
    )
    contract.json(
        re.compile(rf"^{re.escape(contract.base_url)}/v1/sessions/sess-proj-2/.*"),
        empty_list,
    )
    contract.json("/v1/sessions/sess-proj-2", sessions[1])
    contract.json("/v1/sessions/sess-proj-2/items", empty_list)

    contract.json(
        "/v1/hosts",
        {
            "hosts": [
                {
                    "host_id": "host-a",
                    "name": "workstation-a",
                    "owner": "local",
                    "status": "online",
                    "configured_harnesses": {"claude-native": True, "codex-native": True},
                }
            ]
        },
    )
    contract.json("/v1/hosts/host-a/mcp-servers", {"mcp_servers": []})
    contract.json("/v1/hosts/host-a/model-options", {"models": [], "routable_models": []})
    contract.json(
        re.compile(rf"^{re.escape(contract.base_url)}/v1/hosts/[^/]+/.*"),
        {"models": [], "routable_models": [], "mcp_servers": []},
    )
    contract.json(
        "/v1/projects/proj-01/collaboration",
        {"repositories": [], "bindings": [], "problems": []},
    )
    contract.json(
        re.compile(
            rf"^{re.escape(contract.base_url)}/v1/projects/[^/]+/(?:entries|host-roots)(?:\?.*)?$"
        ),
        {"entries": [], "roots": []},
    )
    contract.response("/v1/sessions/sess-pin-1/read-state", method="PUT", status=204)
    contract.json(
        "/v1/system/status",
        {
            "revision": 1,
            "level": "ok",
            "findings": [],
            "server": {
                "state": "online",
                "since": int(now_s - 3600),
                "cpu_count": 8,
                "last_point": None,
            },
            "hosts": [],
            "monitor_overhead": {
                "server": {
                    "cpu_pct": 0.2,
                    "mem_estimate_bytes": 12 * 1024 * 1024,
                    "estimated": True,
                },
                "hosts": {},
            },
        },
    )
    contract.json(
        "/v1/system/settings",
        {
            "cpu_pct": 85,
            "cpu_sustain_min": 5,
            "mem_pct": 90,
            "disk_pct": 90,
            "server_5xx_pct": 5,
            "health_check": {"project_id": None, "host_id": None, "prompt": None},
            "default_health_check_prompt": "Run health check",
        },
    )
    contract.json("/v1/system/history", {"points": []})
    contract.json(
        "/v1/me/tasks/overview",
        {
            "asOf": now_iso,
            "project": None,
            "tiles": {
                "done24": 1,
                "done24Projects": 1,
                "now": 1,
                "otherOpen": 1,
                "shelved": 0,
                "stalled": 0,
                "waitingTasks": 0,
                "runningTasks": 1,
            },
            "waiting": {"decide": [], "stalled": []},
            "now": {"total": 0, "items": []},
            "timeline": {
                "pastFrom": now_iso,
                "now": now_iso,
                "futureTo": now_iso,
                "done24Total": 0,
                "started24Total": 0,
                "done6h": [],
                "done2h": [],
                "started6h": [],
                "started3h": [],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": [],
            },
            "projects": [],
            "sessions": {
                "stopped": 0,
                "failed": 0,
                "moving": {"running": 0, "background": 0, "timer": 0, "stuck": 0},
                "by_project": [],
            },
        },
    )
    contract.json(
        "/v1/me/tasks",
        {"@type": "Group", "uid": "omnigent:tasks", "updated": now_iso, "entries": []},
    )
    contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": now_iso,
            "openProject": None,
            "openGroup": None,
            "projects": [],
            "seriesDone": None,
        },
    )
    contract.json("/v1/me/tasks/attention", {"items": [], "clearedSinceYesterday": 0})
    contract.json("/v1/me/tasks/sources", {"sources": []})
    contract.json("/v1/me/tasks/files/tree", {"total": 0, "projects": []})
    contract.json(
        "/v1/me/tasks/files/tasks",
        {
            "tasks": [],
            "next_cursor": None,
            "capped": False,
            "matched": {"tasks": 0, "files": 0},
            "closed_matched": {"tasks": 0, "files": 0},
            "scope_files": 0,
        },
    )
    contract.json("/v1/me/tasks/files", {"files": [], "capped": False})
    contract.json("/v1/me/tasks/history", {"entries": []})
    contract.json("/v1/me/tasks/summary", {"projects": [], "totalOpen": 0})
    contract.json(
        "/v1/me/tasks/counts",
        {
            "closed": 0,
            "opened": 0,
            "done": 0,
            "failed": 0,
            "cancelled": 0,
            "groups": 0,
            "days": [],
            "projects": [],
        },
    )
    contract.json("/v1/me/tasks/search", {"entries": [], "more": False})
    contract.json("/v1/me/tasks/search/options", {"hosts": [], "agents": []})
    contract.json(
        "/v1/me/tasks/follows", {"follows": [], "notices": [], "session": "", "entries": []}
    )
    contract.json(
        "/v1/me/tasks/by-session", {"follows": [], "notices": [], "session": "", "entries": []}
    )
    contract.json(
        re.compile(rf"^{re.escape(contract.base_url)}/v1/me/tasks/item(?:\?.*)?$"),
        {"item": None},
    )
    contract.json("/v1/me/tasks/project-usage", {"projects": [], "truncated": False})
    contract.json("/v1/me/tasks/account-spend", {"cost_usd": 0, "priced_days": 0})
    contract.json(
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
    amt = {
        "tokens": 0,
        "requests": 0,
        "failed": 0,
        "coverage": "complete",
        "last_at": now_s,
        "api_value": {
            "state": "exact",
            "low": "0.00",
            "high": "0.00",
            "currency": "USD",
            "reason": None,
            "formatted": {"low": "0.00", "high": "0.00"},
        },
        "paid": {
            "state": "exact",
            "low": "0.00",
            "high": "0.00",
            "currency": "USD",
            "reason": None,
            "formatted": {"low": "0.00", "high": "0.00"},
        },
        "payback": {
            "state": "exact",
            "low": "0.00",
            "high": "0.00",
            "currency": "USD",
            "reason": None,
            "formatted": {"low": "0.00", "high": "0.00"},
        },
    }
    contract.json("/v1/me/usage", {"generated_at": now_s, "accounts": []})
    contract.json("/v1/me/usage/accounts", {"accounts": [], "pools": []})
    contract.json("/v1/me/usage/summary", {"pools": [], "windows": []})
    contract.json(
        "/v1/me/usage/activity",
        {"range": "today", "generated_at": now_s, "tz": "UTC", "accounts": []},
    )
    contract.json(
        "/v1/me/usage/activity/spend",
        {
            p: {"state": "exact", "currency": "USD", "formatted": {"low": "0.00", "high": "0.00"}}
            for p in ("today", "h24", "d7", "d30")
        },
    )
    contract.json(
        "/v1/me/usage/analysis",
        {
            "filter": {
                "range": "today",
                "group": "model",
                "day": None,
                "slot": None,
                "from": None,
                "to": None,
                "tz": "UTC",
                "account": [],
                "model": [],
                "host": [],
                "agent": [],
            },
            "generated_at": now_s,
            "tz": "UTC",
            "span": {
                "requested_from": now_s - 86400,
                "counted_from": now_s - 86400,
                "until": now_s,
            },
            "complete": True,
            "totals": amt,
            "series": [],
            "groups": [],
            "facets": {"account": [], "model": [], "host": [], "agent": []},
            "heat": [],
            "days": [],
            "classes": {
                "basis": "price_table_estimate",
                "items": [],
                "unpriced_tokens": {},
                "unsplit_tokens": 0,
                "unsplit_cost": {"low": "0.00", "high": "0.00"},
            },
            "cache_savings": {"state": "unknown"},
        },
    )
    contract.json(
        "/v1/me/usage/pricing-baseline",
        {
            "revision": 0,
            "defaults": {
                "default_discount": "1",
                "display_currency": "USD",
                "fx_to_display": {"USD": "1"},
            },
            "cards": [],
        },
    )
    contract.json(
        "/v1/me/usage/issues", {"failures": [], "unpriced_models": [], "source_reports": []}
    )
    contract.json("/v1/me/usage/events", {"events": [], "next_before": None})
    contract.json("/v1/me/usage/sources", {"sources": []})
    contract.json(
        "/v1/me/usage/price-source",
        {
            "source": "builtin",
            "can_edit": True,
            "model_count": 0,
            "fetched_at": None,
            "version": None,
            "state": "unavailable",
            "error": None,
        },
    )
    contract.json("/v1/usage", {"total_cost_usd": 0, "daily_costs": [], "sessions": []})
    contract.json(
        "/v1/scheduled-tasks",
        {
            "scheduled_tasks": [
                {
                    "id": "sched-1",
                    "name": "Nightly UI Contract Sweep",
                    "prompt": "Run layout contract suite",
                    "rrule": "FREQ=DAILY;BYHOUR=2;BYMINUTE=0",
                    "timezone": "UTC",
                    "enabled": True,
                    "archived": False,
                    "project_id": "proj-01",
                    "host_id": "host-a",
                    "created_at": now_s - 86400,
                    "updated_at": now_s - 3600,
                }
            ]
        },
    )
    contract.json(
        "/v1/workflows",
        {"data": [], "has_more": False, "last_id": None, "next_cursor": None},
    )
    contract.json(
        "/v1/workflows/shared",
        {"data": [], "has_more": False, "last_id": None, "next_cursor": None},
    )
    contract.json("/v1/inbox", {"items": [], "next_cursor": None})
    contract.json("/v1/spaces", {"items": [], "next_cursor": None})
    contract.json("/v1/spaces/shared", {"items": [], "next_cursor": None})
    contract.json("/v1/spaces/templates", {"items": [], "next_cursor": None})
    contract.json("/v1/spaces/shelf", {"pinned": [], "has_owned": False, "next_cursor": None})
    contract.json("/v1/proactive-agent/settings", {"enabled": False, "global": {}, "projects": {}})
    contract.json(
        "/v1/proactive-agent/suggestions",
        {"items": [], "next_cursor": None, "unread_count": 0},
    )
    contract.json(
        "/v1/calling-defaults/resolve",
        {
            "agent_id": None,
            "harness": None,
            "model": None,
            "effort": None,
            "sources": {},
            "problems": [],
        },
    )
    contract.json("/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}})
    contract.json("/v1/custom-agents", empty_list)
    contract.json("/v1/model-connections", {"connections": [], "can_manage": True})
    contract.json("/v1/agent-controls", {"overrides": {}, "defaults": {}})
    contract.json("/v1/policies", {"data": []})
    contract.json("/v1/policy-registry", {"data": []})
    contract.json("/v1/sharing", {"sharing_mode": "off", "editable": False, "options": ["off"]})
    contract.json(
        "/v1/artifact-sharing",
        {"external": False, "share_code_set": False, "allow_comments": True},
    )
    contract.json("/v1/me/permission-reviewer", {"enabled": False})
    contract.json("/v1/skills", {"skills": []})
    return {"projects": projects}


def _sidebar_layout_payload() -> dict[str, Any]:
    return {
        "version": 1,
        "sections": [
            {
                "id": "default-favorites",
                "kind": "favorites",
                "name": "Pinned",
                "maxRows": 3,
                "items": [],
            },
            {
                "id": "default-other-projects",
                "kind": "other_projects",
                "name": "Projects",
                "maxRows": 4,
            },
            {
                "id": "default-other-sessions",
                "kind": "other_sessions",
                "name": "Sessions",
                "maxRows": None,
            },
        ],
    }


def _open_mobile_drawer(
    page: Page, base_url: str, *, layout: dict[str, Any] | None = None
) -> None:
    payload = json.dumps(layout or _sidebar_layout_payload())
    expanded = json.dumps(["Project 01", "Project 02", "Project 03"])
    page.add_init_script(
        f"localStorage.setItem({json.dumps(_LAYOUT_KEY)}, {json.dumps(payload)});"
        f"localStorage.setItem({json.dumps(_EXPANDED_PROJECTS_KEY)}, {json.dumps(expanded)});"
    )
    page.goto(base_url)
    page.get_by_role("button", name="Open sidebar", exact=True).click()
    drawer = page.locator(_DRAWER)
    expect(drawer).to_be_visible()
    expect(drawer).not_to_have_attribute("data-collapsed", "true")
    page.wait_for_function(
        f"() => document.querySelector({json.dumps(_DRAWER)}).getBoundingClientRect().x > -1"
    )
    expect(drawer.get_by_text("Project 01", exact=True)).to_be_visible()


@pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
)
def test_mobile_horizontal_lock_across_views_and_sidebar(
    page: Page, appearance_url: str, browser_contract: BrowserContract
) -> None:
    _seed_contract_routes(browser_contract)
    page_errors: list[str] = []
    console_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    _open_mobile_drawer(page, appearance_url)

    # Touch-drag sideways inside Projects list: nothing in the drawer may pan horizontally.
    drawer = page.locator(_DRAWER)
    proj = drawer.get_by_text("Project 01", exact=True)
    box = proj.bounding_box()
    assert box is not None
    cdp = page.context.new_cdp_session(page)
    try:
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]},
        )
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchMove", "touchPoints": [{"x": x + 40, "y": y}]},
        )
        page.wait_for_timeout(120)
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchMove", "touchPoints": [{"x": x - 15, "y": y}]},
        )
        page.wait_for_timeout(120)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        cdp.detach()

    nav_left = page.locator(_NAV).evaluate("el => el.scrollLeft")
    assert nav_left == 0, f"sidebar nav scrolled horizontally: {nav_left}"
    kebab_clipped = drawer.evaluate(
        """aside => {
            const ar = aside.getBoundingClientRect();
            const hits = [];
            const sel = '[data-testid="project-actions"], [data-testid="conversation-actions"]';
            for (const btn of aside.querySelectorAll(sel)) {
                const r = btn.getBoundingClientRect();
                if (
                    r.height > 0 &&
                    r.bottom > 0 &&
                    r.top < ar.bottom &&
                    r.right > ar.right + 0.5
                ) {
                    hits.push({ right: r.right, asideRight: ar.right });
                }
            }
            return hits;
        }"""
    )
    assert kebab_clipped == [], f"sidebar trailing kebab clipped: {kebab_clipped}"

    sidebar_audit = page.evaluate(_HORIZONTAL_LOCK_AUDIT_JS)
    assert sidebar_audit["docScrollWidth"] <= sidebar_audit["innerWidth"] + 1, sidebar_audit
    assert sidebar_audit["scrollers"] == [], f"sidebar horizontal scrollers: {sidebar_audit}"
    assert sidebar_audit["overflows"] == [], f"sidebar overflows: {sidebar_audit}"

    # Close drawer before sweeping main routes.
    page.get_by_test_id("sidebar-scrim").click(position={"x": 378, "y": 420})

    def _wait_hash_tab(expected_hash: str) -> None:
        page.wait_for_function(
            "expected => window.location.hash === expected",
            arg=expected_hash,
        )
        expect(page.locator(".tb-page-header h1")).to_be_visible()
        expect(page.get_by_label("Loading tasks")).to_have_count(0)

    route_waits: list[tuple[str, Any]] = [
        (
            "/system",
            lambda: expect(page.get_by_role("heading", name="System status")).to_be_visible(),
        ),
        ("/c/sess-pin-1", lambda: expect(page.locator(".chat-header")).to_be_visible()),
        ("/task-board#tab=overview", lambda: _wait_hash_tab("#tab=overview")),
        (
            "/task-board#tab=sessions",
            lambda: (
                expect(page.locator(".tb-s2-list")).to_be_visible(),
                expect(page.get_by_label("Loading tasks")).to_have_count(0),
            ),
        ),
        ("/task-board#tab=routes", lambda: _wait_hash_tab("#tab=routes")),
        ("/task-board#tab=tl", lambda: _wait_hash_tab("#tab=tl")),
        (
            "/task-board#tab=documents",
            lambda: (
                expect(page.locator(".tb-docs-layout")).to_be_visible(),
                expect(page.get_by_label("Loading tasks")).to_have_count(0),
            ),
        ),
        ("/task-board#tab=history", lambda: _wait_hash_tab("#tab=history")),
        (
            "/task-board#tab=settings",
            lambda: (
                expect(page.locator(".tb-display-settings")).to_be_visible(),
                expect(page.get_by_label("Loading tasks")).to_have_count(0),
            ),
        ),
        ("/usage/board", lambda: expect(page.locator(".usage-top h1")).to_be_visible()),
        ("/usage/board/cost", lambda: expect(page.locator(".usage-top h1")).to_be_visible()),
        ("/usage", lambda: expect(page.get_by_role("heading", name="Usage")).to_be_visible()),
        (
            "/tasks",
            lambda: expect(page.get_by_role("heading", name="Automations")).to_be_visible(),
        ),
        (
            "/workflows",
            lambda: expect(page.get_by_role("heading", name="Workflows")).to_be_visible(),
        ),
        ("/inbox", lambda: expect(page.get_by_role("heading", name="Inbox")).to_be_visible()),
        (
            "/settings/general",
            lambda: expect(page.get_by_role("heading", name="General")).to_be_visible(),
        ),
        (
            "/settings/appearance",
            lambda: expect(page.get_by_role("heading", name="Appearance")).to_be_visible(),
        ),
        (
            "/settings/archived",
            lambda: expect(page.get_by_role("heading", name="Archived sessions")).to_be_visible(),
        ),
        (
            "/settings/archived?tab=projects",
            lambda: expect(page.get_by_role("heading", name="Archived projects")).to_be_visible(),
        ),
    ]
    for route_path, wait_ready in route_waits:
        page.goto(f"{appearance_url}{route_path}")
        try:
            wait_ready()
        except Exception as exc:
            print(
                f"[horizontal-lock] {route_path} wait failed: "
                f"page_errors={page_errors} console_errors={console_errors}"
            )
            raise AssertionError(
                f"{route_path}: page_errors={page_errors}, console_errors={console_errors}"
            ) from exc
        if route_path == "/tasks":
            expect(page.get_by_test_id("tasks-list")).to_be_attached()
            maybe_later = page.get_by_role("button", name="Maybe later", exact=True)
            if maybe_later.count() > 0 and maybe_later.first.is_visible():
                maybe_later.first.click()
                expect(maybe_later).to_have_count(0)
            radios = page.get_by_role("radiogroup", name="Filter automations").get_by_role("radio")
            expect(radios.first).to_be_visible()
            assert radios.count() >= 3, radios.count()
            segmented_boxes = radios.evaluate_all(
                """els => els.map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: (el.textContent || '').trim(),
                        left: r.left,
                        right: r.right,
                        height: r.height,
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                    };
                })"""
            )
            for idx, box in enumerate(segmented_boxes):
                assert box["height"] <= 36, box
                assert box["scrollWidth"] <= box["clientWidth"] + 1, box
                assert box["right"] <= 390.5, box
                if idx > 0:
                    prev = segmented_boxes[idx - 1]
                    assert box["left"] >= prev["right"] - 1, (prev, box)
        audit = page.evaluate(_HORIZONTAL_LOCK_AUDIT_JS)
        assert audit["docScrollWidth"] <= audit["innerWidth"] + 1, (route_path, audit)
        assert audit["scrollers"] == [], (route_path, audit["scrollers"])
        assert audit["overflows"] == [], (route_path, audit["overflows"])
    assert page_errors == [], (page_errors, console_errors)


@pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
)
def test_mobile_swipe_inside_projects_scrolls_unified_nav_without_drag(
    page: Page, appearance_url: str, browser_contract: BrowserContract
) -> None:
    _seed_contract_routes(browser_contract, project_count=20)
    _open_mobile_drawer(page, appearance_url)

    bodies = page.locator(f'{_DRAWER} [data-testid="sidebar-section-body"]').evaluate_all(
        """els => els.map(el => ({
            overflowY: getComputedStyle(el).overflowY,
            maxHeight: el.style.maxHeight,
        }))"""
    )
    assert len(bodies) > 0
    for body in bodies:
        assert body["overflowY"] != "auto", body
        assert body["maxHeight"] == "", body

    nav = page.locator(_NAV)
    assert nav.evaluate("el => el.scrollHeight > el.clientHeight")
    before_top = nav.evaluate("el => el.scrollTop")

    project_row = page.locator(_DRAWER).get_by_text("Project 02", exact=True)
    box = project_row.bounding_box()
    assert box is not None
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2

    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]},
        )
        for step in range(1, 7):
            cdp.send(
                "Input.dispatchTouchEvent",
                {"type": "touchMove", "touchPoints": [{"x": x, "y": y - step * 32}]},
            )
            page.wait_for_timeout(15)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        cdp.detach()

    poll_until(
        lambda: nav.evaluate("el => el.scrollTop") > before_top + 20,
        timeout_s=5.0,
        interval_s=0.05,
    )
    after_top = nav.evaluate("el => el.scrollTop")
    assert after_top > before_top + 20, (
        f"expected nav scrollTop to grow ({before_top}->{after_top})"
    )
    body_scrolls = page.locator(f'{_DRAWER} [data-testid="sidebar-section-body"]').evaluate_all(
        "els => els.map(el => el.scrollTop)"
    )
    assert all(top == 0 for top in body_scrolls), body_scrolls
    assert page.locator('body [class*="max-w-[16rem]"]').count() == 0


@pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
)
def test_mobile_section_header_drag_moves_section_vertically_only(
    page: Page, appearance_url: str, browser_contract: BrowserContract
) -> None:
    _seed_contract_routes(browser_contract, project_count=4)
    _open_mobile_drawer(page, appearance_url)

    projects_section = page.locator(f'{_DRAWER} [data-section-id="default-other-projects"]')
    pinned_section = page.locator(f'{_DRAWER} [data-section-id="default-favorites"]')
    header_sel = 'h2 > button[aria-roledescription="sortable"]'
    projects_header = projects_section.locator(header_sel).first
    pinned_header = pinned_section.locator(header_sel).first

    src = projects_header.locator("span").first.bounding_box()
    dst = pinned_header.locator("span").first.bounding_box()
    assert src is not None and dst is not None
    start_x = src["x"] + src["width"] * 0.5
    start_y = src["y"] + src["height"] * 0.5
    dst_y = dst["y"] + dst["height"] * 0.5
    assert start_x > 0, src
    hit_text = page.evaluate(
        """({ x, y }) => {
            const hit = document.elementFromPoint(x, y);
            const btn = hit?.closest('h2 > button[aria-roledescription="sortable"]');
            return btn ? (btn.textContent || '').trim() : null;
        }""",
        {"x": start_x, "y": start_y},
    )
    assert hit_text == "Projects", (
        f"unexpected element at drag point ({start_x}, {start_y}): {hit_text}"
    )

    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": start_x, "y": start_y, "id": 1}]},
        )
        overlay = page.locator('body [class*="max-w-[16rem]"]')
        expect(overlay).to_be_visible(timeout=5_000)
        expect(overlay).to_have_text("Projects")
        start_overlay_box = overlay.bounding_box()
        assert start_overlay_box is not None

        expected_dy = abs(start_y - dst_y)
        min_step_dy = min(10.0, max(2.0, expected_dy * 0.2))

        cdp.send(
            "Input.dispatchTouchEvent",
            {
                "type": "touchMove",
                "touchPoints": [{"x": start_x + 30, "y": (start_y + dst_y) / 2, "id": 1}],
            },
        )
        poll_until(
            lambda: (
                (box := overlay.bounding_box()) is not None
                and abs(box["y"] - start_overlay_box["y"]) >= min_step_dy
            ),
            timeout_s=5.0,
            interval_s=0.02,
        )
        mid_box = overlay.bounding_box()
        assert mid_box is not None
        assert abs(mid_box["x"] - start_overlay_box["x"]) <= 1.0, (start_overlay_box, mid_box)

        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchMove", "touchPoints": [{"x": start_x + 60, "y": dst_y, "id": 1}]},
        )
        expect(page.get_by_test_id("section-order-insertion")).to_be_visible()
        poll_until(
            lambda: (
                (box := overlay.bounding_box()) is not None
                and abs(box["y"] - mid_box["y"]) >= min_step_dy
            ),
            timeout_s=5.0,
            interval_s=0.02,
        )
        end_box = overlay.bounding_box()
        assert end_box is not None
        assert abs(end_box["x"] - mid_box["x"]) <= 1.0, (mid_box, end_box)

        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        cdp.detach()

    layout = page.evaluate(f"() => JSON.parse(localStorage.getItem({json.dumps(_LAYOUT_KEY)}))")
    ids = [sec["id"] for sec in layout["sections"]]
    assert ids.index("default-other-projects") < ids.index("default-favorites"), ids


def test_desktop_sidebar_keeps_max_rows_cap_and_empty_project_box(
    page: Page, appearance_url: str, browser_contract: BrowserContract
) -> None:
    _seed_contract_routes(browser_contract, project_count=8)
    page.set_viewport_size({"width": 1280, "height": 800})
    payload = json.dumps(_sidebar_layout_payload())
    expanded = json.dumps(["Project 01"])
    page.add_init_script(
        f"localStorage.setItem({json.dumps(_LAYOUT_KEY)}, {json.dumps(payload)});"
        f"localStorage.setItem({json.dumps(_EXPANDED_PROJECTS_KEY)}, {json.dumps(expanded)});"
    )
    page.goto(appearance_url)

    drawer = page.locator(_DRAWER)
    expect(drawer).to_be_visible()
    body_sel = '[data-section-id="default-other-projects"] [data-testid="sidebar-section-body"]'
    projects_body = drawer.locator(body_sel).first
    expect(projects_body).to_have_css("max-height", f"{4 * 29}px")
    expect(projects_body).to_have_css("overflow-y", "auto")
    expect(drawer.get_by_text("No sessions.", exact=False).first).to_be_visible()
