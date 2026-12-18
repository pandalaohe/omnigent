"""Comprehensive browser UI-fit contract auditing all major surfaces across 3 widths."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Locator, Page, expect

from omnigent.agent_controls import agent_controls_snapshot
from omnigent.server.child_idle import DEFAULT_CHECKIN_INSTRUCTIONS
from tests.browser_ui._ui_fit_probe import (
    FindingKey,
    UiFitFinding,
    assert_ui_fit_contract,
    probe_ui_fit,
)
from tests.browser_ui.chat._geometry_helpers import open_landing, open_live
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    chat_session_handle,
    list_payload,
    model_option,
)
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.task_board_contract import empty_task_board_overview
from tests.browser_ui.usage_long_names import LONG_NAMES

KNOWN_UI_FIT_DEBT: dict[FindingKey, str] = {
    (
        "approval-card-acp-long-pending",
        "desktop-1440",
        "unbounded-card",
        "approval-card:Parent session passed this to youPar",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "approval-card-acp-long-pending",
        "phone-390",
        "unbounded-card",
        "approval-card:Parent session passed this to youPar",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "approval-card-acp-long-pending",
        "side-panel",
        "unbounded-card",
        "approval-card:Parent session passed this to youPar",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "approval-card-acp-long-settled",
        "desktop-1440",
        "unbounded-card",
        "approval-card:Approved· permissionRun remote deplo",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "approval-card-acp-long-settled",
        "phone-390",
        "unbounded-card",
        "approval-card:Approved· permissionRun remote deplo",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "approval-card-acp-long-settled",
        "side-panel",
        "unbounded-card",
        "approval-card:Approved· permissionRun remote deplo",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "automations-list",
        "phone-390",
        "blind-truncation",
        "task-row-open:Nightly Cross-Repository Layout Regr",
    ): ("ScheduledTaskRow title truncates without title or tooltip"),
    (
        "automations-list",
        "side-panel",
        "blind-truncation",
        "task-row-open:Nightly Cross-Repository Layout Regr",
    ): ("ScheduledTaskRow title truncates without title or tooltip"),
    (
        "chat-actions-menu",
        "phone-390",
        "blind-truncation",
        "span:Investigate responsive layout behavi",
    ): ("chat actions menu header title span truncates long session name without title"),
    (
        "chat-plus-menu",
        "phone-390",
        "blind-truncation",
        "composer-side-chat-action:Start a new side chatAsk without aff",
    ): ("ComposerAddMenu side-chat item description wraps below 1lh clipped span"),
    (
        "chat-plus-menu",
        "side-panel",
        "blind-truncation",
        "composer-side-chat-action:Start a new side chatAsk without aff",
    ): ("ComposerAddMenu side-chat item description wraps below 1lh clipped span"),
    (
        "dialog-command-palette",
        "desktop-1440",
        "blind-truncation",
        "span:Investigate responsive layout behavi",
    ): ("QuickPick row label or description truncates without title or tooltip"),
    (
        "dialog-command-palette",
        "phone-390",
        "blind-truncation",
        "span:Investigate responsive layout behavi",
    ): ("QuickPick row label or description truncates without title or tooltip"),
    (
        "dialog-command-palette",
        "phone-390",
        "blind-truncation",
        "span:New session in Example Monorepo Serv",
    ): ("QuickPick row label or description truncates without title or tooltip"),
    (
        "dialog-command-palette",
        "phone-390",
        "blind-truncation",
        "span:Project: Example Monorepo Service — ",
    ): ("QuickPick row label or description truncates without title or tooltip"),
    (
        "dialog-command-palette",
        "side-panel",
        "blind-truncation",
        "span:Investigate responsive layout behavi",
    ): ("QuickPick row label or description truncates without title or tooltip"),
    (
        "question-card",
        "desktop-1440",
        "blind-truncation",
        "span:architecture-specification-draft-v2.",
    ): ("ComposerAttachments file tile truncates filename without title or tooltip"),
    (
        "question-card",
        "phone-390",
        "blind-truncation",
        "span:architecture-specification-draft-v2.",
    ): ("ComposerAttachments file tile truncates filename without title or tooltip"),
    (
        "question-card",
        "phone-390",
        "unbounded-card",
        "approval-card:Provide missing architecture decisio",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "question-card",
        "side-panel",
        "blind-truncation",
        "span:architecture-specification-draft-v2.",
    ): ("ComposerAttachments file tile truncates filename without title or tooltip"),
    (
        "question-card",
        "side-panel",
        "unbounded-card",
        "approval-card:Provide missing architecture decisio",
    ): ("approval or question card exceeds 40% viewport height with no inner scroll"),
    (
        "right-panel-diff-viewer",
        "phone-390",
        "blind-truncation",
        "composer-viewing-chip:Viewing: src/very-long-submodule-dir",
    ): ("ComposerViewingChip inner span misses matching prefix in parent button title"),
    (
        "session-choice-editor",
        "desktop-1440",
        "blind-truncation",
        "button:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "desktop-1440",
        "blind-truncation",
        "select:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "desktop-1440",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "desktop-1440",
        "blind-truncation",
        "span:Codex · gateway-alpha/gpt-6.3-astra-",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "desktop-1440",
        "blind-truncation",
        "span:Primary Tier Row — Extended Coding G",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "Copy from host:example-workstation-alpha-with-exten",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "Copy from work type:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "button:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "select:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "span:Codex · gateway-alpha/gpt-6.3-astra-",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "phone-390",
        "blind-truncation",
        "span:Primary Tier Row — Extended Coding G",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "Copy from host:example-workstation-alpha-with-exten",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "Copy from work type:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "button:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "select:Complex Feature Implementation & Mul",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "span:Codex · gateway-alpha/gpt-6.3-astra-",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "session-choice-editor",
        "side-panel",
        "blind-truncation",
        "span:Primary Tier Row — Extended Coding G",
    ): ("session-choice tier/link control truncates without title or tooltip"),
    (
        "settings-appearance",
        "desktop-1440",
        "blind-truncation",
        "span:example-workstation-alpha-with-exten",
    ): ("host row label span truncates long hostname without title or tooltip"),
    ("settings-appearance", "phone-390", "blind-truncation", "span:compute-node-charlie.local"): (
        "host row label span truncates long hostname without title or tooltip"
    ),
    (
        "settings-appearance",
        "phone-390",
        "blind-truncation",
        "span:example-workstation-alpha-with-exten",
    ): ("host row label span truncates long hostname without title or tooltip"),
    (
        "settings-appearance",
        "phone-390",
        "blind-truncation",
        "span:workstation-bravo-linux-runner.local",
    ): ("host row label span truncates long hostname without title or tooltip"),
    ("settings-appearance", "side-panel", "blind-truncation", "span:compute-node-charlie.local"): (
        "host row label span truncates long hostname without title or tooltip"
    ),
    (
        "settings-appearance",
        "side-panel",
        "blind-truncation",
        "span:example-workstation-alpha-with-exten",
    ): ("host row label span truncates long hostname without title or tooltip"),
    (
        "settings-appearance",
        "side-panel",
        "blind-truncation",
        "span:workstation-bravo-linux-runner.local",
    ): ("host row label span truncates long hostname without title or tooltip"),
    (
        "settings-agents",
        "phone-390",
        "blind-truncation",
        "button:example-workstation-alpha-with-exten",
    ): ("Agents host switcher Segmented radio clips long hostname without title"),
    (
        "settings-general",
        "desktop-1440",
        "blind-truncation",
        "select-value:Unchecked by default",
    ): ("SelectTrigger fixed w-44 truncates viewing marker option without title"),
    (
        "settings-general",
        "desktop-1440",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    (
        "settings-general",
        "phone-390",
        "blind-truncation",
        "Cleanup provider:Server LLM (configuration file)",
    ): ("VoiceInputSettings cleanup provider select truncates selected value without title"),
    ("settings-general", "phone-390", "blind-truncation", "select-value:Unchecked by default"): (
        "SelectTrigger fixed w-44 truncates viewing marker option without title"
    ),
    (
        "settings-general",
        "phone-390",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    ("settings-general", "side-panel", "blind-truncation", "select-value:Unchecked by default"): (
        "SelectTrigger fixed w-44 truncates viewing marker option without title"
    ),
    (
        "settings-general",
        "side-panel",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    (
        "settings-general-helptip",
        "desktop-1440",
        "blind-truncation",
        "select-value:Unchecked by default",
    ): ("SelectTrigger fixed w-44 truncates viewing marker option without title"),
    (
        "settings-general-helptip",
        "desktop-1440",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    (
        "settings-general-helptip",
        "phone-390",
        "blind-truncation",
        "Cleanup provider:Server LLM (configuration file)",
    ): ("VoiceInputSettings cleanup provider select truncates selected value without title"),
    (
        "settings-general-helptip",
        "phone-390",
        "blind-truncation",
        "select-value:Unchecked by default",
    ): ("SelectTrigger fixed w-44 truncates viewing marker option without title"),
    (
        "settings-general-helptip",
        "phone-390",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    (
        "settings-general-helptip",
        "side-panel",
        "blind-truncation",
        "select-value:Unchecked by default",
    ): ("SelectTrigger fixed w-44 truncates viewing marker option without title"),
    (
        "settings-general-helptip",
        "side-panel",
        "blind-truncation",
        "select:example-workstation-alpha-with-exten",
    ): ("native host select clips long hostname without title or tooltip"),
    (
        "settings-import",
        "desktop-1440",
        "blind-truncation",
        "import-host-select:example-workstation-alpha-with-exten",
    ): ("import machine select trigger overflows or clips status badge without title"),
    ("settings-import", "desktop-1440", "blind-truncation", "import-host-select:online"): (
        "import machine select trigger overflows or clips status badge without title"
    ),
    (
        "settings-import",
        "phone-390",
        "blind-truncation",
        "import-host-select:example-workstation-alpha-with-exten",
    ): ("import machine select trigger overflows or clips status badge without title"),
    ("settings-import", "phone-390", "blind-truncation", "import-host-select:online"): (
        "import machine select trigger overflows or clips status badge without title"
    ),
    (
        "settings-import",
        "side-panel",
        "blind-truncation",
        "import-host-select:example-workstation-alpha-with-exten",
    ): ("import machine select trigger overflows or clips status badge without title"),
    ("settings-import", "side-panel", "blind-truncation", "import-host-select:online"): (
        "import machine select trigger overflows or clips status badge without title"
    ),
    (
        "settings-model-providers-detail",
        "phone-390",
        "blind-truncation",
        "h2:Gateway Alpha Multi-Region Inference",
    ): ("ModelProvidersSection detail heading truncates without title or tooltip"),
    (
        "settings-model-providers-detail",
        "side-panel",
        "blind-truncation",
        "h2:Gateway Alpha Multi-Region Inference",
    ): ("ModelProvidersSection detail heading truncates without title or tooltip"),
    (
        "right-panel-csv-viewer",
        "desktop-1440",
        "squeezed-input",
        "input:Filter overflow_px",
    ): ("DataTablePreview min-w-24 column squeezes CSV Filter input below 72px usable width"),
    (
        "right-panel-csv-viewer",
        "side-panel",
        "squeezed-input",
        "input:Filter overflow_px",
    ): ("DataTablePreview min-w-24 column squeezes CSV Filter input below 72px usable width"),
    (
        "sidebar-settings-240",
        "240px-nav",
        "blind-truncation",
        "select-value:Unchecked by default",
    ): ("SelectTrigger fixed w-44 truncates viewing marker option without title"),
    (
        "task-board",
        "desktop-1440",
        "blind-truncation",
        "span:HH:MM Nightly Cross-Repository Layou",
    ): ("TaskBoardTimeline schedule pill truncates title without title or tooltip"),
    ("task-board", "phone-390", "blind-truncation", "span:Approve extended retry budget for mu"): (
        "TaskBoardTimeline narrow list truncates task title without title or tooltip"
    ),
    ("task-board", "phone-390", "blind-truncation", "span:Nightly Cross-Repository Layout Regr"): (
        "TaskBoardTimeline schedule pill truncates title without title or tooltip"
    ),
    (
        "task-board",
        "side-panel",
        "blind-truncation",
        "span:Approve extended retry budget for mu",
    ): ("TaskBoardTimeline narrow list truncates task title without title or tooltip"),
    (
        "task-board",
        "side-panel",
        "blind-truncation",
        "span:Nightly Cross-Repository Layout Regr",
    ): ("TaskBoardTimeline schedule pill truncates title without title or tooltip"),
}

# Context limits host column headers truncate the full hostname while their title
# falls back to the short host id; repeated in the general page and its helptip snapshot.
for _surface in ("settings-general", "settings-general-helptip"):
    for _viewport in ("desktop-1440", "phone-390", "side-panel"):
        for _host in (
            "compute-node-charlie.local",
            "example-workstation-alpha-with-exten",
            "workstation-bravo-linux-runner.local",
        ):
            KNOWN_UI_FIT_DEBT[(_surface, _viewport, "blind-truncation", f"span:{_host}")] = (
                "ContextUsageSettings host column header title shows host id instead of full name"
            )

_VIEWPORTS: list[tuple[str, int, int, bool]] = [
    ("phone-390", 390, 844, False),
    ("side-panel", 800, 900, True),
    ("desktop-1440", 1440, 900, False),
]

_LONG_HOST = "example-workstation-alpha-with-extended-region-qualifier.local"
_LONG_MODEL = "gateway-alpha/gpt-6.3-astra-preview-extended-thinking-202612"
_LONG_PROJECT = "Example Monorepo Service — Extended Workspace Integration Suite"
_LONG_PATH = "/opt/work/example-org/sample-service-monorepo/worktrees/feature-ui-fit-audit"
_LONG_SESSION = (
    "Investigate responsive layout behavior across narrow desktop panels and mobile drawers"
)
_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

_SETTINGS_SECTIONS: tuple[str, ...] = (
    "account",
    "admin",
    "cold-archive",
    "agents",
    "api-keys",
    "appearance",
    "archived",
    "browser",
    "cli",
    "general",
    "git",
    "import",
    "instructions",
    "integrations",
    "mcp",
    "members",
    "model-providers",
    "policies",
    "sharing",
    "shortcuts",
    "system",
    "updates",
)


def _install_ui_env(page: Page, *, width: int, height: int, desktop_app: bool = False) -> None:
    """Configure zh-CN locale and desktop wrapper mode before navigation."""
    lines = ["localStorage.setItem('omnigent:ui-language', 'zh-CN');"]
    if desktop_app:
        lines.append("window.omnigentDesktop = { kind: 'electron', browserOpenOrNavigate() {} };")
    page.add_init_script("\n".join(lines))
    page.set_viewport_size({"width": width, "height": height})


def _save_shot(page: Page, output_path: str, name: str, *, full_page: bool = False) -> None:
    shots_dir = Path(output_path) / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name)
    page.screenshot(
        path=str(shots_dir / f"{safe}.jpg"),
        type="jpeg",
        quality=82,
        full_page=full_page,
    )


_ACTIVE_AUDIT_ERRORS: list[str] | None = None


@contextmanager
def _audit_scope() -> Iterator[None]:
    """Collect per-surface failures in a single audit pass before failing the test."""
    global _ACTIVE_AUDIT_ERRORS
    prev = _ACTIVE_AUDIT_ERRORS
    errors: list[str] = []
    _ACTIVE_AUDIT_ERRORS = errors
    try:
        yield
    finally:
        _ACTIVE_AUDIT_ERRORS = prev
    if errors:
        raise AssertionError(
            f"{len(errors)} surface check(s) failed during single-pass audit:\n\n"
            + "\n\n".join(errors)
        )


def _collect_audit_errors(fn: Callable[..., None]) -> Callable[..., None]:
    @wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> None:
        with _audit_scope():
            fn(*args, **kwargs)

    return _wrapped


def _record_audit_error(surface: str, viewport_label: str, exc: BaseException) -> None:
    if _ACTIVE_AUDIT_ERRORS is None:
        raise exc
    _ACTIVE_AUDIT_ERRORS.append(f"[{surface}@{viewport_label}] {exc}")


def _check_or_record(
    findings: list[UiFitFinding],
    *,
    surface: str,
    viewport_label: str,
    output_path: str,
    extra: dict[str, Any] | None = None,
) -> None:
    out_dir = Path(output_path)
    try:
        assert_ui_fit_contract(
            findings,
            surface=surface,
            viewport_label=viewport_label,
            known_debt=KNOWN_UI_FIT_DEBT,
            output_dir=out_dir,
            extra=extra,
        )
    except AssertionError as exc:
        _record_audit_error(surface, viewport_label, exc)


def _write_error_record(
    surface: str,
    viewport_label: str,
    output_path: str,
    exc: BaseException,
) -> None:
    records_dir = Path(output_path) / "ui-fit-records"
    records_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", f"{surface}__{viewport_label}")
    (records_dir / f"{safe}.json").write_text(
        json.dumps(
            {
                "surface": surface,
                "viewport": viewport_label,
                "count": 0,
                "crashed": True,
                "error": str(exc),
                "findings": [],
                "extra": {},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_skip_record(
    surface: str,
    viewport_label: str,
    output_path: str,
    reason: str,
) -> None:
    records_dir = Path(output_path) / "ui-fit-records"
    records_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", f"{surface}__{viewport_label}")
    (records_dir / f"{safe}.json").write_text(
        json.dumps(
            {
                "surface": surface,
                "viewport": viewport_label,
                "count": 0,
                "crashed": False,
                "skipped": reason,
                "findings": [],
                "extra": {},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _probe_and_record(
    page: Page,
    *,
    surface: str,
    viewport_label: str,
    output_path: str,
    shot_name: str | None = None,
    scope: Locator | str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Capture a screenshot, probe UI fit (catching boundary crashes), and record JSON."""
    _save_shot(page, output_path, shot_name or f"{surface}__{viewport_label}")
    try:
        findings = probe_ui_fit(page, surface=surface, viewport_label=viewport_label, scope=scope)
    except AssertionError as exc:
        _write_error_record(surface, viewport_label, output_path, exc)
        _record_audit_error(surface, viewport_label, exc)
        return
    _check_or_record(
        findings,
        surface=surface,
        viewport_label=viewport_label,
        output_path=output_path,
        extra=extra,
    )


def _probe_popup_state(
    page: Page,
    trigger: Locator,
    *,
    surface: str,
    viewport_label: str,
    output_path: str,
    shot_name: str,
    close_key: str = "Escape",
    scope: Locator | str | None = None,
    optional_reason: str | None = None,
) -> None:
    """Click ``trigger`` when visible, probe popups/content, screenshot, then close.

    A missing trigger fails the audit unless ``optional_reason`` records why the
    control is legitimately absent in this fixture or product state.
    """
    if trigger.count() == 0 or not trigger.first.is_visible():
        if optional_reason is not None:
            _write_skip_record(surface, viewport_label, output_path, optional_reason)
            return
        exc = AssertionError(
            f"Expected popup trigger missing or hidden for {surface} ({viewport_label})"
        )
        _write_error_record(surface, viewport_label, output_path, exc)
        _record_audit_error(surface, viewport_label, exc)
        return
    trigger.first.click()
    try:
        page.wait_for_timeout(150)
        _probe_and_record(
            page,
            surface=surface,
            viewport_label=viewport_label,
            output_path=output_path,
            shot_name=f"{surface}__{viewport_label}__{shot_name}",
            scope=scope,
        )
    finally:
        if close_key:
            page.keyboard.press(close_key)
            page.wait_for_timeout(80)


def _regex_path(contract: BrowserContract, pattern: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(contract.base_url)}{pattern}(?:\?.*)?$")


def _seed_full_shell_contracts(
    contract: BrowserContract,
    *,
    features: dict[str, Any] | None = None,
    with_rich_entities: bool = True,
) -> None:
    """Register complete neutral SPA mocks covering shell, settings, usage, and tasks."""
    now = time.time()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    empty = list_payload([])

    contract.json(
        "/v1/info",
        {
            "accounts_enabled": True,
            "single_user": False,
            "login_url": "/login",
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": True,
            "automations_enabled": True,
            "usage_board_enabled": True,
            "task_board_enabled": True,
            "scheduled_task_sandbox_workspaces": True,
            "scheduled_task_session_modes": True,
            "scheduled_task_projects": True,
            "scheduled_task_subhour": True,
            "sandbox_provider": "sandbox-alpha",
            "sandbox_providers": ["sandbox-alpha"],
            "sandbox_provider_capabilities": {
                "sandbox-alpha": {
                    "repo_catalog": [
                        {
                            "name": "example-core-runtime",
                            "url": "https://github.com/example/example-core-runtime",
                        },
                        {
                            "name": "extended-service-mesh-controller",
                            "url": "https://github.com/example/extended-service-mesh-controller",
                        },
                    ]
                }
            },
            "enabled_connections": ["mcp", "github"],
            "api_keys_available": True,
            "sibling_sessions": True,
            "session_archive_available": True,
            "telemetry": {"enabled": False, "locked": False, "source": "default"},
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": "ui-fit-audit-contract",
            "smart_routing_enabled": False,
            "smart_routing_sources": {"external": False, "oss": False},
            "session_journal": True,
            "worktree_status": True,
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
            "features": {
                "workflows": True,
                "automations_v2": True,
                "sidebar_grouping_ui": True,
                "usage_page": True,
                "spaces": False,
                **(features or {}),
            },
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
        },
    )
    contract.json(
        "/v1/me",
        {
            "user_id": "example-operator",
            "is_admin": True,
            "email": "operator@example.test",
            "preferences": {"version": 1, "settings": {}},
        },
    )
    contract.json("/v1/me/preferences", {"preferences": {"version": 1, "settings": {}}})
    contract.json("/v1/me/sound-alerts/claim", {"claimed": True}, method="POST")
    contract.json("/v1/me/sessions", empty)
    contract.json("/v1/me/usage/accounts", {"accounts": []})
    contract.json("/v1/me/usage/requests", {"requests": []})
    contract.json(
        "/v1/connections/databricks/status",
        {"connected": False, "configured": False, "hosts": []},
    )
    contract.json("/v1/connections/github/repos", {"repositories": [], "has_next": False})
    contract.json("/v1/calling-defaults/sync", {"synced": True}, method="POST")
    contract.json("/v1/traces", {"ok": True}, method="POST")
    contract.json(
        _regex_path(contract, r"/v1/me/preferences/[^/]+"),
        {"version": 1, "value": None},
        method="GET",
    )
    contract.json(_regex_path(contract, r"/v1/me/preferences/[^/]+"), {"ok": True}, method="PATCH")
    contract.json(_regex_path(contract, r"/v1/me/preferences/[^/]+"), {"ok": True}, method="POST")
    contract.json(
        _regex_path(contract, r"/v1/me/preferences/[^/]+/migrate"),
        {"migrated": False, "value": None},
        method="POST",
    )
    contract.json("/v1/agent-controls", agent_controls_snapshot(None))
    contract.json("/v1/calling-defaults", {"defaults": {}})
    contract.json("/v1/calling-defaults/model-overrides", {"overrides": []})
    contract.json("/v1/me/calling-defaults", {"defaults": {}})
    contract.json("/v1/system/telemetry", {"enabled": False, "locked": False, "source": "default"})
    contract.json("/v1/system/brief", {"status": "ok", "items": []})
    contract.json(
        "/v1/settings/session-title-instructions", {"instructions": "", "enabled": False}
    )
    contract.json("/v1/proactive-agent/settings", {"enabled": False, "interval_minutes": 60})
    contract.json("/v1/proactive-agent/prompt", {"prompt": ""})
    contract.json("/v1/proactive-agent/runs", {"runs": []})
    contract.json("/v1/sandbox-profiles", {"profiles": []})
    contract.json("/v1/sandbox-providers", {"providers": []})
    contract.json("/v1/me/attention/settings", {"enabled": False})
    contract.json("/v1/me/digests/preview", {"items": []})
    contract.json("/v1/me/connected-apps", {"apps": []})
    contract.json("/v1/me/recent-sessions", {"sessions": []})
    contract.json("/v1/me/schedule", {"items": []})
    contract.json("/v1/me/schedule/reminders", {"reminders": []})
    contract.json("/v1/inbox/items", {"items": []})
    contract.json(_regex_path(contract, r"/v1/hosts/[^/]+/mcp-servers/enabled"), {"enabled": []})
    contract.json("/v1/workflows/shared", list_payload([]))
    contract.json("/v1/factory/shared-projects", list_payload([]))
    contract.json("/v1/skills", {"skills": []})
    contract.json("/v1/sessions/cold", empty)
    contract.json("/v1/sessions/search", empty)
    contract.json("/v1/scheduled-tasks/shared", {"scheduled_tasks": []})
    contract.json("/v1/scheduled-tasks/inbox", {"items": [], "runs": []})
    contract.json(_regex_path(contract, r"/v1/scheduled-tasks/[^/]+/runs"), {"runs": []})
    contract.json(_regex_path(contract, r"/v1/scheduled-tasks/[^/]+/run-stats"), {})
    contract.json(_regex_path(contract, r"/v1/scheduled-tasks/[^/]+/run-steps"), {"steps": []})
    contract.json(
        _regex_path(contract, r"/v1/scheduled-tasks/[^/]+/run-pull-requests"),
        {"pull_requests": []},
    )
    contract.json(
        "/v1/projects/proj-1", {"id": "proj-1", "name": _LONG_PROJECT, "icon": None, "config": {}}
    )
    contract.json(
        "/v1/projects/proj-1/entries",
        {"entries": [{"host_id": "host-alpha", "workspace": _LONG_PATH, "updated_at": None}]},
    )
    contract.json(
        "/v1/projects/proj-1/host-roots",
        {
            "roots": [{"host_id": "host-alpha", "workspace": _LONG_PATH, "source": "entry"}],
            "default_host_id": "host-alpha",
            "default_host_reason": "single_root",
        },
    )
    contract.json("/v1/projects/proj-1/calling-defaults", {"defaults": {}})
    contract.json(
        "/v1/projects/proj-1/collaboration", {"repositories": [], "bindings": [], "problems": []}
    )
    contract.json(
        _regex_path(contract, r"/v1/sessions/[^/]+/worktree-status"),
        {
            "own": {
                "state": "clean",
                "reason": None,
                "path": _LONG_PATH,
                "branch": "feature/extended-responsive-layout-verification-branch",
                "merged": False,
                "merge_target": "main",
                "files": [],
            },
            "aggregate": {"state": "clean", "reason": None},
            "blockers": [],
            "session_count": 1,
        },
    )
    contract.json(
        _regex_path(contract, r"/v1/sessions/[^/]+/elicitations/[^/]+/resolve"),
        {"queued": False, "item_id": "item-resolved-1"},
        method="POST",
    )
    contract.json(
        _regex_path(contract, r"/v1/sessions/[^/]+/resources/environments/default/files-index"),
        {
            "object": "list",
            "data": [
                {"path": "src/very-long-submodule-directory/audit-handler.ts"},
                {"path": "docs/architecture-overview.md"},
                {"path": "data/metrics-summary.csv"},
            ],
            "total": 3,
            "has_more": False,
            "truncated": False,
            "degraded": False,
        },
    )
    contract.json(
        _regex_path(contract, r"/v1/model-connections/[^/]+/catalog"),
        {"fetched_at": int(now), "ids": [_LONG_MODEL, "speech-transcribe-extended-v2"]},
    )
    contract.json(
        _regex_path(contract, r"/v1/projects/[^/]+/factory"),
        {"enabled": False, "mandate": "", "stages": {"stages": []}, "permission_level": 4},
    )
    contract.json(
        _regex_path(contract, r"/v1/projects/[^/]+/slack/links"),
        list_payload([]),
    )
    contract.json(
        _regex_path(contract, r"/v1/projects/[^/]+/attention"),
        {
            "project": {
                "coordinator_session_id": None,
                "expected_default_hours": 24,
                "stall_after_minutes": 120,
                "max_nudges": 2,
                "close_gate": "remind",
                "done_unticked_nudge": True,
            }
        },
    )
    contract.json("/v1/me/tasks/sources", {"sources": []})
    contract.json("/v1/me/tasks", {"entries": [], "updated": now_iso})
    contract.json(
        _regex_path(contract, r"/v1/hosts/[^/]+/file-state"),
        {"exists": True, "mtime": int(now)},
    )
    contract.json(
        _regex_path(contract, r"/v1/hosts/[^/]+/folder-facts"),
        {
            "exists": True,
            "is_dir": True,
            "is_repo": True,
            "toplevel": _LONG_PATH,
            "branch": "main",
            "default_branch": "main",
            "head": "0123456789abcdef0123456789abcdef01234567",
            "detached": False,
            "dirty": False,
            "remotes": [
                {"name": "origin", "url": "https://github.com/example/example-core-runtime"}
            ],
            "setup_command_configured": False,
            "error": None,
        },
    )
    contract.json(
        _regex_path(contract, r"/v1/projects/[^/]+/hosts/[^/]+/agent-code-note"),
        {"text": None, "delivered": True, "reason": None},
    )
    contract.json(
        "/v1/me/preferences/keep_warm/convert",
        {
            "layers": {"corner": {}, "hosts": {}, "agents": {}, "cells": {}, "hostWins": {}},
            "already": True,
        },
        method="POST",
    )
    contract.json(
        "/v1/calling-defaults/resolve",
        {
            "agent_id": "agent-codex-native",
            "harness": "codex-native",
            "model": _LONG_MODEL,
            "effort": "high",
            "speed": "standard",
            "permission": "ask",
            "sources": {},
            "problems": [],
        },
    )
    contract.json("/v1/calling-defaults/catalogs", {"rows": []})
    contract.json("/v1/child-checkin/defaults", {"instructions": DEFAULT_CHECKIN_INSTRUCTIONS})
    contract.json(
        "/v1/instruction-layers",
        {"data": [], "agents": [], "order": [], "route_sizes": [], "size_reminder_chars": 20000},
    )

    agents = [
        {
            "id": "agent-codex-native",
            "name": "codex-native-ui",
            "display_name": "Codex Native (Extended Route)",
            "harness": "codex-native",
            "builtin": True,
            "product_of": "codex-native",
            "integration_mode": "native-tui",
        },
        {
            "id": "agent-codex-sdk",
            "name": "codex-sdk",
            "display_name": "Codex SDK Worker Pool",
            "harness": "codex",
            "builtin": True,
            "product_of": "codex",
            "integration_mode": "sdk-in-process",
        },
        {
            "id": "agent-claude-native",
            "name": "claude-native-ui",
            "display_name": "Claude Native Terminal",
            "harness": "claude-native",
            "builtin": True,
            "product_of": "claude-native",
            "integration_mode": "native-tui",
        },
        {
            "id": "agent-claude-sdk",
            "name": "claude-sdk",
            "display_name": "Claude SDK Worker",
            "harness": "claude-sdk",
            "builtin": True,
            "product_of": "claude-sdk",
            "integration_mode": "sdk-in-process",
        },
    ]
    harnesses = [
        {
            "id": "codex-native",
            "name": "codex-native",
            "label": "Codex",
            "capabilities": {"integration_mode": "native-tui", "effort": "openai"},
        },
        {
            "id": "codex",
            "name": "codex",
            "label": "Codex SDK",
            "capabilities": {"integration_mode": "sdk-in-process", "effort": "openai"},
        },
        {
            "id": "claude-native",
            "name": "claude-native",
            "label": "Claude Code",
            "capabilities": {"integration_mode": "native-tui", "effort": "anthropic"},
        },
        {
            "id": "claude-sdk",
            "name": "claude-sdk",
            "label": "Claude SDK",
            "capabilities": {"integration_mode": "sdk-in-process", "effort": "anthropic"},
        },
    ]
    caps_by_harness = {
        h["id"]: {
            "label": h["label"],
            "effort": h["capabilities"]["effort"],
            "integration_mode": h["capabilities"]["integration_mode"],
            "calling_defaults": {"model_options": True},
        }
        for h in harnesses
    }
    contract.json("/v1/agents", list_payload(agents))
    contract.json("/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}})
    contract.json(
        "/v1/harnesses",
        {"data": harnesses, "setup_steps": {}, "capabilities_by_harness": caps_by_harness},
    )

    hosts = [
        {
            "host_id": "host-alpha",
            "name": _LONG_HOST,
            "owner": "example-owner",
            "platform": "darwin",
            "status": "online",
            "harness_login_supported": True,
            "harness_accounts_supported": True,
            "gateway_inference": {},
            "harness_accounts": {
                "codex": {"kind": "subscription", "email": "user@example.test", "plan": "Pro"},
                "claude": {"kind": "subscription", "email": "user@example.test", "plan": "Max"},
            },
            "configured_harnesses": {
                "codex-native": True,
                "codex": True,
                "claude-native": True,
                "claude-sdk": True,
            },
        },
        {
            "host_id": "host-bravo",
            "name": "workstation-bravo-linux-runner.local",
            "owner": "example-owner",
            "platform": "linux",
            "status": "online",
            "configured_harnesses": {"codex-native": True, "claude-native": True},
        },
        {
            "host_id": "host-charlie",
            "name": "compute-node-charlie.local",
            "owner": "example-owner",
            "platform": "linux",
            "status": "online",
            "configured_harnesses": {"codex-native": True, "claude-sdk": True},
        },
    ]
    contract.json("/v1/hosts", {"hosts": hosts})
    contract.json(
        _regex_path(contract, r"/v1/hosts/[^/]+/agent-settings/[^/]+"),
        {
            "family": "codex",
            "root": "/opt/work/agent-home",
            "choosable": False,
            "exists": False,
            "read_only_reason": None,
            "revision": None,
            "fields": [],
            "account": None,
        },
    )
    contract.json(
        _regex_path(contract, r"/v1/hosts/[^/]+/harnesses/[^/]+/model-options"),
        {
            "models": [
                {"id": _LONG_MODEL, "label": "Astra Extended Preview"},
                {"id": "anthropic/claude-opus-4-6-extended", "label": "Opus Extended"},
            ]
        },
    )
    contract.json(
        _regex_path(contract, r"/v1/hosts/[^/]+/harnesses/[^/]+/startup"),
        {"environment": None},
    )
    contract.json(_regex_path(contract, r"/v1/hosts/[^/]+/worktrees"), empty)
    contract.json(_regex_path(contract, r"/v1/hosts/[^/]+/mcp-servers"), {"mcp_servers": []})
    contract.json(_regex_path(contract, r"/v1/hosts/[^/]+/directories"), {"directories": []})

    contract.json(
        "/v1/custom-agents",
        list_payload(
            [
                {
                    "id": "custom-audit-agent",
                    "name": "Extended Multi-Repository Architecture Verification Agent",
                    "description": (
                        "Runs structured verification across monorepo workspaces "
                        "and reports coverage deltas."
                    ),
                    "harness": "codex-native",
                    "model": _LONG_MODEL,
                }
            ]
            if with_rich_entities
            else []
        ),
    )
    contract.json(
        "/v1/model-connections",
        {
            "connections": [
                {
                    "name": "gateway-alpha-primary",
                    "display_name": "Gateway Alpha Multi-Region Inference Router",
                    "kind": "gateway",
                    "base_url": "https://gateway-alpha.example.test/v1",
                    "wire_api": "responses",
                    "key_set": True,
                    "key_source": "stored",
                    "editable": True,
                    "used_by": 2,
                    "models": [
                        {
                            "key": "primary-extended",
                            "display_name": "Primary Extended Model",
                            "model_id": _LONG_MODEL,
                            "status": "listed",
                        },
                        {
                            "key": "speech-fast",
                            "display_name": "Speech Transcription Fast",
                            "model_id": "speech-transcribe-extended-v2",
                            "status": "listed",
                        },
                    ],
                    "catalog": {
                        "fetched_at": now_iso,
                        "ids": [_LONG_MODEL, "speech-transcribe-extended-v2"],
                        "complete": True,
                    },
                }
            ]
            if with_rich_entities
            else [],
            "can_manage": True,
        },
    )
    contract.json("/v1/connections/github/status", {"enabled": True, "connected": False})
    contract.json(
        "/v1/mcp-registry/services",
        {
            "data": [
                {
                    "id": "mcp-svc-1",
                    "title": "Example Knowledge Vault MCP Connector",
                    "description": "Remote knowledge connector for responsive layout verification",
                    "auth": "oauth",
                    "connected": False,
                    "tools": ["search_docs"],
                    "connect_provider": "mcp-vault",
                }
            ]
            if with_rich_entities
            else [],
            "next_cursor": None,
        },
    )
    contract.json(
        "/v1/mcp-registry/admin/services",
        {
            "services": [],
            "capabilities": {
                "cipher_configured": True,
                "cipher_backend": "local",
                "oauth_state_secret_configured": True,
                "public_url_configured": True,
                "max_services": 40,
            },
        },
    )
    contract.json(
        "/v1/policies",
        list_payload(
            [
                {
                    "id": "policy-audit-1",
                    "name": "Strict Workspace Edit Verification Guardrail Policy",
                    "mode": "ask",
                }
            ]
            if with_rich_entities
            else []
        ),
    )
    contract.json("/v1/policy-registry", empty)
    contract.json(
        "/v1/me/api-keys",
        {
            "keys": [
                {
                    "id": "key-1",
                    "name": "ci-automation-deployment-verification-token",
                    "prefix": "omni_test_",
                    "created_at": int(now) - 86400,
                    "expires_at": None,
                    "last_used_at": None,
                    "regenerated_at": None,
                    "scopes": ["usage", "sessions"],
                }
            ]
            if with_rich_entities
            else [],
            "read_only": [],
            "available_scopes": ["usage", "sessions", "tasks"],
        },
    )
    contract.json(
        "/auth/users",
        {
            "users": [
                {
                    "id": "example-member-with-an-uncommonly-long-account-name-for-layout-testing",
                    "is_admin": False,
                    "has_password": True,
                    "created_at": 1_704_067_200,
                    "last_login_at": 1_704_067_200,
                }
            ]
            if with_rich_entities
            else []
        },
    )
    contract.json(
        "/v1/sharing",
        {
            "object": "sharing",
            "sharing_mode": "off",
            "editable": True,
            "options": ["off"],
            "public_sharing_enabled": False,
            "public_sharing_editable": True,
            "default_public_sessions": "off",
            "default_public_sessions_options": ["off"],
            "sibling_session_destinations": "any_host",
            "sibling_session_destinations_options": ["any_host"],
        },
    )
    contract.json(
        "/v1/sessions/archived-facets", {"projects": [], "host_ids": [], "agent_names": []}
    )
    contract.json(
        "/v1/session-archive",
        {
            "object": "session_archive",
            "archive_dir": "/opt/work/example/cold",
            "retention_days": 60,
            "retention_days_config_default": 60,
            "retention_days_override": None,
            "retention_days_max": 3650,
            "dry_run": True,
            "state": "dry-run",
            "folder_ready": True,
            "blocked_reason": None,
            "blocked_detail": None,
            "archive_id": "arch-audit-1",
            "free_bytes": 10_737_418_240,
            "can_initialize": False,
            "cutoff": 1790812800,
            "cutoff_iso": "2026-10-01T00:00:00Z",
            "last_run": {"mode": "dry-run", "trees_packed": 0, "sessions_deleted": 0, "errors": 0},
            "auto_archive": {
                "days": 7,
                "days_config_default": 7,
                "days_override": None,
                "child_days": 7,
                "child_days_config_default": 7,
                "child_days_override": None,
                "max_days": 3650,
                "dry_run": True,
                "state": "dry-run",
                "last_run": {
                    "mode": "dry-run",
                    "would_archive": 4,
                    "excluded_counts": {"busy": 1, "pinned": 1},
                },
            },
            "months": [
                {
                    "month": "2026-09",
                    "tree_count": 1,
                    "session_count": 3,
                    "size_bytes": 80_000,
                    "restorable_tree_count": 1,
                    "restored_tree_count": 0,
                }
            ],
        },
    )
    contract.json(
        "/v1/session-archive/auto-archive-preview",
        method="POST",
        body={
            "object": "session_auto_archive_preview",
            "days": 7,
            "child_days": 7,
            "total_count": 4,
            "top_level_count": 1,
            "child_count": 3,
            "scanned_count": 20,
            "truncated": False,
            "excluded_counts": {"busy": 1},
            "refreshed_count": 0,
            "orphaned_under_archived": 1,
            "candidates": [],
            "dry_run": True,
            "state": "dry-run",
            "ran_at": int(now),
        },
    )
    contract.json(
        "/v1/session-archive/months/2026-09",
        {
            "workspace_id": 0,
            "month": "2026-09",
            "trees": [],
        },
    )
    contract.json(
        "/v1/projects",
        list_payload([{"id": "proj-1", "name": _LONG_PROJECT, "icon": None}]),
    )
    contract.json("/v1/projects/order", {"ordered_project_ids": None, "sort_mode": "alphabetical"})
    contract.json("/v1/sessions/projects", [{"id": "proj-1", "name": _LONG_PROJECT}])
    contract.json("/v1/sessions", empty)
    contract.json("/v1/extensions", empty)
    contract.json("/v1/workflows", empty)
    contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    contract.json(
        "/v1/scheduled-tasks/default-timezone",
        lambda request: request.post_data_json,
        method="PUT",
    )
    contract.json("/v1/me/session-choice", {"settings": None, "revision": "empty"})
    contract.json("/v1/me/session-choice/notice", {"notice": None})
    contract.json("/v1/me/session-choice/meters", {"meters": [], "running": {}, "floors": {}})
    contract.json("/v1/me/usage/lines", {"schema": 1, "tiles": {}})
    contract.json("/v1/me/usage", {"generated_at": now, "accounts": []})
    contract.json("/v1/usage", {"daily_costs": [], "sessions": [], "total_cost_usd": 0})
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
        "/v1/system/status",
        {
            "revision": 2,
            "level": "ok",
            "findings": [],
            "server": {
                "state": "online",
                "since": int(now) - 3600,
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
    contract.websocket("**/v1/sessions/updates*", lambda ws: ws.on_message(lambda _msg: None))


def _append_sidebar_sessions(chat: ChatSessionContract, rows: list[dict[str, Any]]) -> None:
    """Append custom sidebar session dicts and register their item/session snapshots."""
    for row in rows:
        chat.sidebar_sessions.append(row)
        sid = row["id"]
        chat.contract.json(f"/v1/sessions/{sid}", row)
        chat.contract.json(f"/v1/sessions/{sid}/items", list_payload([]))


def _seed_live_chat_extras(chat: ChatSessionContract) -> None:
    """Extend a ChatSessionContract with full UI routes and neutral long names."""
    sid = chat.session_id
    api = f"/v1/sessions/{sid}"
    long_model = model_option(_LONG_MODEL, display_name="Astra 6.3 Extended Thinking Preview")
    long_model["serviceTiers"] = [
        {"id": "priority", "name": "Fast"},
        {"id": "ultrafast", "name": "Ultrafast"},
    ]
    chat.set_catalog(
        harness="codex-native",
        models=[
            long_model,
            model_option(
                "anthropic/claude-opus-4-6-extended", display_name="Claude Opus 4.6 Extended"
            ),
            model_option("gpt-5.4-mini", display_name="GPT 5.4 Mini"),
        ],
        selected_model=_LONG_MODEL,
    )
    chat.update_session(
        title=_LONG_SESSION,
        workspace=_LONG_PATH,
        git_branch="feature/extended-responsive-layout-verification-branch",
        worktree=_LONG_PATH,
        labels={"omnigent.wrapper": "codex-native-ui"},
    )
    chat.seed_transcript(4)
    chat.contract.json(
        "/v1/info",
        {
            "accounts_enabled": True,
            "single_user": False,
            "login_url": "/login",
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": True,
            "automations_enabled": True,
            "usage_board_enabled": True,
            "task_board_enabled": True,
            "scheduled_task_sandbox_workspaces": True,
            "scheduled_task_session_modes": True,
            "scheduled_task_projects": True,
            "scheduled_task_subhour": True,
            "sandbox_provider": "sandbox-alpha",
            "sandbox_providers": ["sandbox-alpha"],
            "sandbox_provider_capabilities": {
                "sandbox-alpha": {
                    "repo_catalog": [
                        {
                            "name": "example-core-runtime",
                            "url": "https://github.com/example/example-core-runtime",
                        }
                    ]
                }
            },
            "enabled_connections": ["mcp", "github"],
            "api_keys_available": True,
            "sibling_sessions": True,
            "session_archive_available": True,
            "telemetry": {"enabled": False, "locked": False, "source": "default"},
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": "ui-fit-audit-contract",
            "smart_routing_enabled": False,
            "smart_routing_sources": {"external": False, "oss": False},
            "session_journal": True,
            "worktree_status": True,
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
            "features": {
                "workflows": True,
                "automations_v2": True,
                "sidebar_grouping_ui": True,
                "usage_page": True,
                "spaces": False,
            },
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
        },
    )
    chat.contract.json("/v1/me/usage", {"generated_at": time.time(), "accounts": []})
    chat.contract.json("/v1/usage", {"daily_costs": [], "sessions": [], "total_cost_usd": 0})
    chat.contract.json("/v1/me/session-choice", {"settings": None, "revision": "sample"})
    chat.contract.json("/v1/me/session-choice/meters", {"meters": [], "running": {}, "floors": {}})
    chat.contract.json("/v1/me/usage/lines", {"schema": 1, "tiles": {}})
    chat.contract.json("/v1/policy-registry", list_payload([]))
    chat.contract.json("/v1/workflows", list_payload([]))
    chat.contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    chat.contract.json(f"{api}/policies", list_payload([]))
    chat.contract.json(f"{api}/owner", {"owner": None})
    chat.contract.json(f"{api}/child_sessions", list_payload([]))
    chat.contract.json(f"{api}/journal", list_payload([]))
    chat.contract.json(f"{api}/permissions", {"permissions": []})
    chat.contract.json(f"{api}/pull-requests", {**list_payload([]), "synced": True})
    chat.contract.json(f"{api}/codex_goal", {"goal": None})
    chat.contract.response(f"{api}/read-state", method="PUT")
    chat.contract.json(f"{api}/side_chats", list_payload([]))
    chat.contract.json(f"{api}/mcp-servers", {"mcp_servers": []})
    chat.contract.json(f"{api}/comments", {"data": []})
    chat.contract.json(f"{api}/resources/terminals", list_payload([]))
    chat.contract.json(
        f"{api}/resources/environments/default",
        {"available": True, "root": _LONG_PATH, "metadata": {"root": _LONG_PATH}},
    )
    chat.contract.json(f"{api}/resources/environments/default/changes", list_payload([]))
    chat.contract.json(f"{api}/resources/environments/default/filesystem", list_payload([]))
    chat.contract.json(
        f"{api}/skills",
        {
            "skills": [
                {
                    "name": "architecture-review",
                    "description": "Review distributed design docs and verification artifacts.",
                },
                {
                    "name": "layout-contract-audit",
                    "description": "Audit browser viewport fit across narrow and wide frames.",
                },
            ]
        },
    )


@pytest.fixture
def chat_session_contract(
    page: Page,
    browser_contract: BrowserContract,
) -> Iterator[ChatSessionContract]:
    """Seed shell-wide endpoints under a live ChatSessionContract with LIFO priority."""
    _seed_full_shell_contracts(browser_contract, with_rich_entities=True)
    yield from chat_session_handle(page, browser_contract)


# ---------------------------------------------------------------------------
# Synthetic self-tests proving _ui_fit_probe catches each defect and clears on fix
# ---------------------------------------------------------------------------


def test_ui_fit_probe_catches_squeezed_inputs(page: Page, output_path: str) -> None:
    """Verify probe fails on narrow inputs/selects and clears once widened."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.set_content(
        """
        <div style="display:flex; width:240px; gap:8px; padding:12px;">
          <input id="tight" aria-label="Gateway model"
                 style="width:42px; padding:4px 8px; border:1px solid #888;"
                 value="gpt-6.3-astra" />
          <select id="sel" aria-label="Meter tier"
                  style="width:34px; padding:2px 6px; border:1px solid #888;">
            <option>Monthly Quota Pool Extended</option>
          </select>
        </div>
        """
    )
    bad = probe_ui_fit(page, surface="synthetic-input", viewport_label="390")
    kinds = {(f.kind, f.signature) for f in bad}
    assert ("squeezed-input", "input:Gateway model") in kinds
    assert ("squeezed-input", "select:Meter tier") in kinds

    page.set_content(
        """
        <div style="display:flex; flex-direction:column; width:300px; gap:8px; padding:12px;">
          <input id="wide" aria-label="Gateway model"
                 style="width:240px; padding:4px 8px; border:1px solid #888;"
                 value="gpt-6.3" />
          <select id="selwide" aria-label="Meter tier"
                  style="width:240px; padding:2px 6px; border:1px solid #888;">
            <option>Monthly Pool</option>
          </select>
        </div>
        """
    )
    good = probe_ui_fit(page, surface="synthetic-input", viewport_label="390")
    assert good == []


def test_ui_fit_probe_catches_clipped_and_occluded_popups(
    page: Page, output_path: str, tmp_path: Path
) -> None:
    """Verify probe catches off-screen, ancestor-clipped, and occluded popups."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.set_content(
        """
        <div id="offscreen" data-slot="popover-content"
             style="position:fixed; left:300px; top:40px; width:220px; height:90px;
                    background:#fff; border:1px solid #ccc;">
          Offscreen Menu
        </div>
        <div style="position:relative; width:140px; height:40px; overflow:hidden;
                    margin-top:160px;">
          <div id="anc-clip" role="menu"
               style="position:absolute; left:0; top:0; width:240px; height:120px;
                      background:#fff;">
            Ancestor Clipped
          </div>
        </div>
        <div id="occluded" role="dialog"
             style="position:fixed; left:20px; top:300px; width:220px; height:120px;
                    z-index:10; background:#fff;">
          Behind Overlay
        </div>
        <div style="position:fixed; left:0; top:0; width:390px; height:500px;
                    z-index:20; background:rgba(0,0,0,0.4);"></div>
        """
    )
    bad = probe_ui_fit(page, surface="synthetic-popup", viewport_label="390")
    popup_sigs = {f.detail for f in bad if f.kind == "clipped-popup"}
    assert any("off-screen" in d for d in popup_sigs)
    assert any("clipped by ancestor" in d for d in popup_sigs)
    assert any("occluded by" in d for d in popup_sigs)

    page.set_content(
        """
        <div id="clean-pop" data-slot="popover-content"
             style="position:fixed; left:20px; top:40px; width:260px; height:90px;
                    background:#fff; border:1px solid #ccc; z-index:50;">
          Clean Popup Content
        </div>
        """
    )
    good = probe_ui_fit(page, surface="synthetic-popup", viewport_label="390")
    assert good == []

    # Missing required popup trigger fails explicitly and writes an error record.
    page.set_content("<button id='other'>Other</button>")
    with pytest.raises(AssertionError, match="Expected popup trigger missing"):
        with _audit_scope():
            _probe_popup_state(
                page,
                page.locator("#missing-trigger"),
                surface="synthetic-popup-missing",
                viewport_label="390",
                output_path=str(tmp_path),
                shot_name="open",
            )
    error_record = json.loads(
        (tmp_path / "ui-fit-records" / "synthetic-popup-missing__390.json").read_text(
            encoding="utf-8"
        )
    )
    assert error_record["crashed"] is True
    assert error_record["count"] == 0
    assert "Expected popup trigger missing" in error_record["error"]

    # Explicitly optional missing trigger writes a skip record instead of failing.
    with _audit_scope():
        _probe_popup_state(
            page,
            page.locator("#missing-trigger"),
            surface="synthetic-popup-skipped",
            viewport_label="390",
            output_path=str(tmp_path),
            shot_name="open",
            optional_reason="fixture-conditional",
        )
    skip_record = json.loads(
        (tmp_path / "ui-fit-records" / "synthetic-popup-skipped__390.json").read_text(
            encoding="utf-8"
        )
    )
    assert skip_record["skipped"] == "fixture-conditional"
    assert skip_record["crashed"] is False


def test_ui_fit_probe_catches_blind_truncation(page: Page, output_path: str) -> None:
    """Verify probe fails when ellipsis hides text without title/tooltip and passes when titled."""
    page.set_viewport_size({"width": 390, "height": 844})
    long_text = "Extremely Long Unreadable Identifier That Truncates Without Any Hover Reveal"
    page.set_content(
        f"""
        <div style="width:140px; padding:8px;">
          <span id="blind"
                style="display:block; width:120px; overflow:hidden;
                       text-overflow:ellipsis; white-space:nowrap;">
            {long_text}
          </span>
        </div>
        """
    )
    bad = probe_ui_fit(page, surface="synthetic-trunc", viewport_label="390")
    assert any(f.kind == "blind-truncation" for f in bad)

    page.set_content(
        f"""
        <div style="width:140px; padding:8px;">
          <span id="revealed" title="{long_text}"
                style="display:block; width:120px; overflow:hidden;
                       text-overflow:ellipsis; white-space:nowrap;">
            {long_text}
          </span>
        </div>
        """
    )
    good = probe_ui_fit(page, surface="synthetic-trunc", viewport_label="390")
    assert good == []

    # Horizontal clipping inside a tall vertical scroller must not be masked by overflow-y: auto.
    page.set_content(
        f"""
        <div style="width:140px; height:60px; overflow-y:auto; overflow-x:hidden; padding:4px;">
          <div style="height:220px;">
            <span id="x-clip-in-y-scroll" style="display:inline-block; white-space:nowrap;">
              {long_text}
            </span>
          </div>
        </div>
        """
    )
    y_scroll_bad = probe_ui_fit(page, surface="synthetic-trunc-y-scroll", viewport_label="390")
    assert any(f.kind == "blind-truncation" for f in y_scroll_bad)

    # Missing scope selector must raise rather than silently falling back to document.body.
    with pytest.raises(AssertionError, match="probe scope missing"):
        probe_ui_fit(
            page,
            surface="synthetic-missing-scope",
            viewport_label="390",
            scope="#does-not-exist",
        )


def test_ui_fit_probe_catches_unbounded_cards(page: Page, output_path: str) -> None:
    """Verify probe catches tall uncapped cards (even with <pre> scroll) and clears when capped."""
    page.set_viewport_size({"width": 390, "height": 844})
    lines_35 = "\n".join(
        f"ssh -i ~/.ssh/deploy_key operator@host-alpha.example.test "
        f"'systemctl status worker-{i:02d}'"
        for i in range(1, 36)
    )
    page.set_content(
        f"""
        <div data-testid="approval-card"
             style="width: 340px; padding: 12px; border: 1px solid #ccc;">
          <h4>Approval required</h4>
          <div style="white-space: pre-line; font-size: 13px; line-height: 20px;">
            {lines_35}
          </div>
          <button>Approve</button>
        </div>
        """
    )
    bad = probe_ui_fit(page, surface="synthetic-card", viewport_label="390")
    assert any(f.kind == "unbounded-card" for f in bad)
    bad_scoped = probe_ui_fit(
        page,
        surface="synthetic-card-scoped",
        viewport_label="390",
        scope=page.get_by_test_id("approval-card").first,
    )
    assert any(f.kind == "unbounded-card" for f in bad_scoped)

    # Compound case: small scrolling <pre> does not mask an uncapped sibling prose block.
    lines_25 = "\n".join(
        f"remote step {i:02d}: rsync bundle to staging host" for i in range(1, 26)
    )
    page.set_content(
        f"""
        <div data-testid="approval-card"
             style="width: 340px; padding: 12px; border: 1px solid #ccc;">
          <h4>Approval required</h4>
          <div style="white-space: pre-line; font-size: 13px; line-height: 20px;">
            {lines_25}
          </div>
          <pre style="max-height: 120px; overflow-y: auto; margin: 4px 0;">{lines_35}</pre>
          <button>Approve</button>
        </div>
        """
    )
    bad_compound = probe_ui_fit(page, surface="synthetic-card-compound", viewport_label="390")
    assert any(f.kind == "unbounded-card" for f in bad_compound)

    page.set_content(
        f"""
        <div data-testid="approval-card"
             style="width: 340px; padding: 12px; border: 1px solid #ccc;">
          <h4>Approval required</h4>
          <div style="max-height: 220px; overflow-y: auto; white-space: pre-line;
                      font-size: 13px; line-height: 20px;">
            {lines_35}
          </div>
          <button>Approve</button>
        </div>
        """
    )
    good = probe_ui_fit(page, surface="synthetic-card", viewport_label="390")
    assert good == []


# ---------------------------------------------------------------------------
# Group 1: Chat + Composer (landing, live transcript, actions, find, popovers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_chat_and_composer(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    chat = chat_session_contract
    _seed_live_chat_extras(chat)

    # Landing view + composer
    open_landing(page, chat, {"width": width, "height": height})
    expect(page.get_by_role("textbox").first).to_be_visible()
    _probe_and_record(
        page, surface="chat-landing", viewport_label=vp_label, output_path=output_path
    )

    # Live session view + composer
    open_live(page, chat, {"width": width, "height": height})
    composer = page.get_by_role("textbox").first
    expect(composer).to_be_visible()
    _probe_and_record(page, surface="chat-live", viewport_label=vp_label, output_path=output_path)

    # Actions menu (`…`)
    _probe_popup_state(
        page,
        page.get_by_test_id("header-conversation-actions").or_(
            page.get_by_test_id("session-actions-menu")
        ),
        surface="chat-actions-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Agent/Model config gear & model picker
    _probe_popup_state(
        page,
        page.get_by_test_id("composer-agent-config-value").or_(
            page.get_by_test_id("composer-config-gear")
        ),
        surface="chat-agent-config-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Phone composer hides permission and speed controls while collapsed; focus expands it.
    def _expand_phone_composer() -> None:
        if vp_label == "phone-390":
            composer.focus()
            page.wait_for_timeout(120)

    # Permission tier chip menu
    _expand_phone_composer()
    _probe_popup_state(
        page,
        page.get_by_test_id("composer-permission-chip"),
        surface="chat-permission-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Speed menu and Composer `+` add/attach menu
    _expand_phone_composer()
    _probe_popup_state(
        page,
        page.get_by_test_id("composer-speed-trigger"),
        surface="chat-speed-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )
    add_btn = (
        page.get_by_role("button", name=re.compile("Add to message|Attach|添加|附件", re.I))
        .or_(page.locator('[data-testid*="composer"] button:has(svg.lucide-plus)'))
        .first
    )
    _probe_popup_state(
        page,
        add_btn,
        surface="chat-plus-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Standing approval chip popover (phone composer bar)
    ws_btn = page.get_by_test_id("composer-workspace-controls").locator("button").first
    _probe_popup_state(
        page,
        ws_btn,
        surface="chat-standing-approval-popover",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
        optional_reason=(
            None if vp_label == "phone-390" else "Standing approval chip is phone-only"
        ),
    )

    # Slash command popover
    composer.click()
    composer.fill("/")
    page.wait_for_timeout(180)
    _probe_and_record(
        page, surface="chat-slash-popover", viewport_label=vp_label, output_path=output_path
    )
    page.keyboard.press("Escape")
    composer.fill("")

    # Find bar via Ctrl+F / Cmd+F
    page.keyboard.press("Control+f")
    if page.get_by_test_id("chat-find-bar").count() == 0:
        page.keyboard.press("Meta+f")
    if page.get_by_test_id("chat-find-bar").count() > 0:
        page.wait_for_timeout(120)
        _probe_and_record(
            page, surface="chat-find-bar", viewport_label=vp_label, output_path=output_path
        )


# ---------------------------------------------------------------------------
# Group 2: Sidebar + Navigation + Menus + Shrunk Sidebar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_sidebar(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    chat = chat_session_contract
    _seed_live_chat_extras(chat)
    now = int(time.time())
    _append_sidebar_sessions(
        chat,
        [
            {
                "id": f"{i + 10:032x}",
                "object": "conversation",
                "title": f"{_LONG_SESSION} #{i}",
                "project_id": "proj-1",
                "project_name": _LONG_PROJECT,
                "status": "running" if i == 1 else "idle",
                "host_id": "host-alpha",
                "workspace": _LONG_PATH,
                "git_branch": f"feature/extended-audit-branch-variant-{i}",
                "worktree": f"{_LONG_PATH}-wt-{i}",
                "created_at": now - 3600 * i,
                "updated_at": now - 60 * i,
                "labels": {},
                "keep_warm": (
                    {"state": "on", "episode": {"pings": 3, "cost_usd": 0.14, "estimated": False}}
                    if i == 2
                    else None
                ),
            }
            for i in range(1, 6)
        ],
    )
    chat.contract.json("/v1/projects", list_payload([{"id": "proj-1", "name": _LONG_PROJECT}]))
    chat.contract.json("/v1/sessions/projects", [{"id": "proj-1", "name": _LONG_PROJECT}])

    open_live(page, chat, {"width": width, "height": height})

    # On mobile viewport open the slide-over sidebar drawer first.
    if width < 1181 and not desktop:
        toggle = page.get_by_role(
            "button", name=re.compile("sidebar|菜单|侧边栏|Sessions", re.I)
        ).first
        if toggle.count() > 0 and toggle.is_visible():
            toggle.click()
            page.wait_for_timeout(180)

    _probe_and_record(
        page, surface="sidebar-main", viewport_label=vp_label, output_path=output_path
    )

    # Filter & grouping dropdown menu
    _probe_popup_state(
        page,
        page.get_by_test_id("session-filter"),
        surface="sidebar-filter-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Project list actions menu
    _probe_popup_state(
        page,
        page.get_by_test_id("project-list-actions"),
        surface="sidebar-project-list-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Primary nav More menu (`…` / 更多菜单)
    _probe_popup_state(
        page,
        page.get_by_test_id("sidebar-primary-nav").locator("button[aria-expanded]"),
        surface="sidebar-primary-more-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # First session row `…` actions menu (reveal via hover first)
    first_session_text = page.get_by_text(_LONG_SESSION).first
    if first_session_text.count() > 0 and first_session_text.is_visible():
        first_session_text.hover()
        page.wait_for_timeout(80)
    action_btn = page.get_by_test_id("conversation-actions").first
    _probe_popup_state(
        page,
        action_btn,
        surface="sidebar-session-row-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
    )

    # Desktop shrunk 240px sidebar check (extra width stress on 1440px)
    if vp_label == "desktop-1440":
        page.evaluate(
            """() => {
                localStorage.setItem(
                    'omnigent:panel-size-preferences',
                    JSON.stringify({ sidebarWidth: 240 })
                );
            }"""
        )
        page.goto(f"{chat.base_url}/settings/general")
        expect(
            page.locator("main").get_by_role("heading", name="General", exact=True).first
        ).to_be_visible(timeout=8_000)
        _probe_and_record(
            page,
            surface="sidebar-settings-240",
            viewport_label="240px-nav",
            output_path=output_path,
        )


# ---------------------------------------------------------------------------
# Group 3: All 22 Settings Sections + /system + Dialogs/Folds/HelpTip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_settings_all_pages(
    page: Page,
    browser_contract: BrowserContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _seed_full_shell_contracts(browser_contract, with_rich_entities=True)
    _install_ui_env(page, width=width, height=height, desktop_app=(vp_label != "phone-390"))

    for section in _SETTINGS_SECTIONS:
        page.goto(f"{browser_contract.base_url}/settings/{section}")
        page.wait_for_load_state("domcontentloaded")
        main = page.locator("main").last
        expect(main).to_be_visible(timeout=8_000)
        page.wait_for_timeout(150)

        # Expand details folds (Session routing, KeepWarm etc.) before probing. Re-query each
        # iteration so opening a fold cannot shift the next summary out of order.
        if section == "general":
            expect(main.locator("#session-choice > summary")).to_be_visible(timeout=8_000)
            for _ in range(12):
                closed_summaries = main.locator("details:not([open]) > summary:visible")
                if closed_summaries.count() == 0:
                    break
                closed_summaries.first.click()
                page.wait_for_timeout(20)
            try:
                expect(main.locator("#session-choice select").first).to_be_visible(timeout=5_000)
                expect(
                    main.locator("button:visible, span:visible, td:visible")
                    .filter(has_text="compute-node-charlie.local")
                    .first
                ).to_be_visible(timeout=5_000)
            except AssertionError as exc:
                _record_audit_error("settings-general", vp_label, exc)
            page.wait_for_timeout(100)

        _probe_and_record(
            page,
            surface=f"settings-{section}",
            viewport_label=vp_label,
            output_path=output_path,
        )

        # Probe representative dialogs/popovers per key section
        if section == "general":
            tip = main.locator('[data-slot="popover-trigger"]').first
            _probe_popup_state(
                page,
                tip,
                surface="settings-general-helptip",
                viewport_label=vp_label,
                output_path=output_path,
                shot_name="helptip",
            )
        elif section == "mcp":
            add_btn = main.get_by_role(
                "button", name=re.compile("Add service|添加服务", re.I)
            ).first
            _probe_popup_state(
                page,
                add_btn,
                surface="settings-mcp-dialog",
                viewport_label=vp_label,
                output_path=output_path,
                shot_name="add-dialog",
            )
        elif section == "api-keys":
            add_btn = main.get_by_role(
                "button", name=re.compile("Create|New API|创建|新建", re.I)
            ).first
            _probe_popup_state(
                page,
                add_btn,
                surface="settings-apikeys-dialog",
                viewport_label=vp_label,
                output_path=output_path,
                shot_name="add-dialog",
            )
        elif section == "policies":
            add_btn = main.get_by_role(
                "button", name=re.compile("Add policy|添加策略|Create", re.I)
            ).first
            _probe_popup_state(
                page,
                add_btn,
                surface="settings-policies-dialog",
                viewport_label=vp_label,
                output_path=output_path,
                shot_name="add-dialog",
            )
        elif section == "model-providers":
            prov_btn = main.get_by_role("button", name=re.compile("Gateway Alpha", re.I)).first
            if prov_btn.count() > 0 and prov_btn.is_visible():
                prov_btn.click()
                page.wait_for_timeout(150)
                _probe_and_record(
                    page,
                    surface="settings-model-providers-detail",
                    viewport_label=vp_label,
                    output_path=output_path,
                )

    # /system status page
    page.goto(f"{browser_contract.base_url}/system")
    expect(page.locator("main").last).to_be_visible(timeout=8_000)
    page.wait_for_timeout(150)
    _probe_and_record(
        page, surface="system-status", viewport_label=vp_label, output_path=output_path
    )


# ---------------------------------------------------------------------------
# Group 4: Session Choice Editor (/settings/general#session-choice)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_session_choice_editor(
    page: Page,
    browser_contract: BrowserContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _seed_full_shell_contracts(browser_contract, with_rich_entities=True)
    now = time.time()
    choice_doc = {
        "schemaVersion": 2,
        "enabled": True,
        "strategy": "drain",
        "defaultWorkType": "coding",
        "workTypes": [
            {
                "id": "coding",
                "label": "Complex Feature Implementation & Multi-File Refactor",
                "definition": "Tasks editing codebase across modules",
                "aliases": ["impl", "refactor"],
                "ifFull": "queue",
            },
            {"id": "review", "label": "Read-Only Audit", "aliases": ["audit"], "ifFull": "ask"},
        ],
        "presets": [
            {
                "id": "preset-extended-alpha",
                "name": "Extended Primary Multi-Model Fallback Chain Preset",
                "links": [
                    {
                        "agent": "agent-codex-native",
                        "model": _LONG_MODEL,
                        "effort": "high",
                        "meter": "meter-alpha-extended-subscription-quota",
                        "maxRunning": 3,
                        "fallbackMode": "drain",
                        "permissionTier": "auto",
                    },
                    {
                        "agent": "agent-claude-sdk",
                        "model": "anthropic/claude-opus-4-6-extended",
                        "effort": "medium",
                        "meter": "meter-bravo-reserve-token-pool",
                        "maxRunning": 2,
                        "fallbackMode": "return",
                        "permissionTier": "accept-edits",
                    },
                ],
            }
        ],
        "limits": {
            "meter-alpha-extended-subscription-quota": {
                "reserve": {"mode": "daily", "window": "7d", "pct": 12, "stopPct": 3},
                "maxRunning": 4,
            }
        },
        "limitRules": [
            {
                "id": "rule-host-alpha",
                "agent": "agent-codex-native",
                "host": "host-alpha",
                "model": _LONG_MODEL,
                "maxRunning": 2,
                "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 4},
            }
        ],
        "hosts": {
            "host-alpha": {
                "coding": [
                    [
                        {
                            "preset": "preset-extended-alpha",
                            "name": "Primary Tier Row — Extended Coding Gateway",
                            "links": [
                                {
                                    "agent": "agent-codex-native",
                                    "model": _LONG_MODEL,
                                    "effort": "high",
                                    "meter": "meter-alpha-extended-subscription-quota",
                                    "maxRunning": 2,
                                    "fallbackMode": "drain",
                                    "permissionTier": "auto",
                                }
                            ],
                        }
                    ]
                ]
            }
        },
        "abilityOrder": [["agent-codex-native", "agent-claude-sdk"]],
    }
    browser_contract.json("/v1/me/session-choice", {"settings": choice_doc, "revision": "audit-1"})
    browser_contract.json(
        "/v1/me/session-choice/meters",
        {
            "meters": [
                {
                    "id": "meter-alpha-extended-subscription-quota",
                    "display_name": "Alpha Extended Coding Subscription Quota Pool (Weekly)",
                    "freshness": "fresh",
                    "windows": [
                        {
                            "id": "7d",
                            "label": "Weekly",
                            "window_minutes": 10080,
                            "remaining_pct": 64,
                            "resets_at": now + 2.5 * 86400,
                        }
                    ],
                },
                {
                    "id": "meter-bravo-reserve-token-pool",
                    "display_name": "Bravo Fallback Compute Reserve Account Tier",
                    "freshness": "fresh",
                    "windows": [],
                },
            ],
            "running": {"meter-alpha-extended-subscription-quota": ["sess-a"]},
            "floors": {},
        },
    )
    browser_contract.json(
        "/v1/me/usage/lines",
        {
            "schema": 1,
            "tiles": {
                "meter-alpha-extended-subscription-quota": {
                    "state": "warn",
                    "warn_line_pct": 12,
                    "stop_line_pct": 3,
                    "released": False,
                    "running": ["one", "two"],
                }
            },
        },
    )

    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    page.goto(f"{browser_contract.base_url}/settings/general#session-choice")
    section = page.locator("#session-choice")
    expect(section).to_be_visible(timeout=8_000)

    # Expand folds inside #session-choice to reach tier editor, presets, and rules
    for summary in section.locator("details:not([open]) > summary").all():
        if summary.is_visible():
            summary.click()
    page.wait_for_timeout(150)

    # Click the first tier row to open ChoiceLinkEditor inline
    tier_row_btn = section.get_by_role(
        "button", name=re.compile("Primary Tier Row|Extended Primary")
    ).first
    if tier_row_btn.count() > 0 and tier_row_btn.is_visible():
        tier_row_btn.click()
        page.wait_for_timeout(150)

    _probe_and_record(
        page,
        surface="session-choice-editor",
        viewport_label=vp_label,
        output_path=output_path,
        scope=section,
    )

    # Open the Model Combobox dropdown inside ChoiceLinkEditor if present (deferred to 26SCH-007)
    model_combo = section.locator('[role="combobox"]').first
    _probe_popup_state(
        page,
        model_combo,
        surface="session-choice-combobox",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="dropdown",
        optional_reason="deferred to 26SCH-007",
    )


# ---------------------------------------------------------------------------
# Group 5: Usage Board (/usage/board, /frame/usage/board, cost, issues, plan, drawer, /usage)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vp_label", "width", "height", "desktop"),
    [
        ("phone-390", 390, 844, False),
        ("side-panel", 480, 900, True),
        ("desktop-1440", 1440, 900, False),
    ],
)
@_collect_audit_errors
def test_ui_fit_usage_board(
    page: Page,
    browser_contract: BrowserContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _seed_full_shell_contracts(browser_contract, with_rich_entities=True)
    now = int(time.time())
    accounts = [
        {
            "id": "plan-1",
            "display_name": LONG_NAMES["account"],
            "kind": "account",
            "plan": "Monthly",
            "band": None,
            "product": None,
            "details_url": None,
            "renews_at": now + 86400,
            "state": "low",
            "reason": None,
            "deciding_window": "5h",
            "pace_pct": 18.78,
            "read_at": now,
            "age_s": 0,
            "freshness": "fresh",
            "mark": None,
            "period": {"start": now - 86400 * 30, "days": 30, "moved_from": None},
            "pool": LONG_NAMES["pool"],
            "source_name": LONG_NAMES["source"],
            "host_label": LONG_NAMES["host"],
            "balance": {"remaining": 298.24, "unit": "CNY"},
            "balances": [
                {"id": "balance", "remaining": 298.24, "unit": "CNY", "label": "Balance"},
                {
                    "id": "large",
                    "remaining": 1234567890.45,
                    "unit": "USD",
                    "label": "Extended Compute Credits Reserve",
                },
            ],
            "windows": [
                {
                    "id": "5h",
                    "kind": "short",
                    "label": "5h",
                    "group": LONG_NAMES["pool"],
                    "percent_used": 38.0,
                    "remaining_pct": 62.0,
                    "window_minutes": 300,
                    "resets_at": now + 3600,
                    "time_left_s": 3600,
                    "pace_pct": 18.78,
                    "state": "ok",
                    "ahead_pts": 0,
                    "used_value": None,
                    "limit_value": None,
                    "unit": None,
                    "past_reset": False,
                },
                {
                    "id": "7d",
                    "kind": "weekly",
                    "label": "7d",
                    "group": LONG_NAMES["pool"],
                    "percent_used": 72.0,
                    "remaining_pct": 28.0,
                    "window_minutes": 10080,
                    "resets_at": now + 86400 * 3,
                    "time_left_s": 86400 * 3,
                    "pace_pct": 24.5,
                    "state": "low",
                    "ahead_pts": 10,
                    "used_value": None,
                    "limit_value": None,
                    "unit": None,
                    "past_reset": False,
                },
            ],
            "hosts": [],
        }
    ]
    totals = {
        "cost_usd": 42.18,
        "counted_cost_usd": 42.18,
        "tokens": 2_450_000,
        "unpriced": 0,
        "per_million": 17.2,
        "covered_cost_usd": 42.18,
        "covered_tokens": 2_450_000,
        "cost_coverage_pct": 100,
        "tokens_complete": True,
        "requests": 38,
        "failed": 2,
        "failure_pct": 5.2,
        "reasons": {"rate_limit": 2},
    }
    browser_contract.json("/v1/me/usage", {"generated_at": now, "accounts": accounts})
    browser_contract.json(
        "/v1/me/usage/activity",
        lambda req: {
            "range": (parse_qs(urlparse(req.url).query).get("range") or ["7d"])[0],
            "generated_at": now,
            "tz": "UTC",
            "accounts": [
                {
                    "account": "plan-1",
                    "span": {
                        "requested_from": now - 86400 * 7,
                        "counted_from": now - 86400 * 7,
                        "until": now,
                        "approx": False,
                    },
                    "mark": None,
                    "totals": totals,
                    "models": [{"model": LONG_NAMES["model"], **totals}],
                    "previous": None,
                    "series": [{"at": now - d * 86400, **totals} for d in range(14)],
                }
            ],
        },
    )
    browser_contract.json(
        "/v1/me/usage/activity/spend",
        {
            p: {"state": "exact", "currency": "USD", "formatted": {"low": "42", "high": "42"}}
            for p in ("today", "h24", "d7", "d30")
        },
    )
    browser_contract.json(
        "/v1/me/usage/analysis",
        {"generated_at": now, "complete": True, "pool_catalog": [], "pools": [], "rows": []},
    )
    browser_contract.json(
        "/v1/me/usage/pricing-baseline",
        {
            "revision": 1,
            "defaults": {
                "schema_version": 1,
                "default_discount": "0.8",
                "display_currency": "USD",
                "fx_to_display": {"USD": "1"},
            },
            "cards": [
                {
                    "id": "card-a",
                    "name": LONG_NAMES["card"],
                    "retail_amount": "20",
                    "purchase_currency": "USD",
                    "allowance_usd": "100",
                    "repeats": True,
                    "ends_on": None,
                    "period_kind": "month",
                    "starts_on": "2026-10-01",
                    "timezone": "UTC",
                    "target_kind": "account",
                    "target_id": "plan-1",
                    "parent_account_id": None,
                    "rates_usd_per_million": None,
                    "discount_override": None,
                }
            ],
            "price_overrides": [],
            "current_prices": {},
        },
    )
    browser_contract.json(
        "/v1/me/usage/models",
        {
            "display_name": LONG_NAMES["account"],
            "span": None,
            "models": [
                {
                    "id": LONG_NAMES["model"],
                    "pricing": None,
                    "usage": None,
                    "sources": [
                        {
                            "kind": "host",
                            "label": LONG_NAMES["host"],
                            "configuration": {
                                "label": LONG_NAMES["pool"],
                                "name": LONG_NAMES["source"],
                            },
                        }
                    ],
                }
            ],
        },
    )
    browser_contract.json(
        "/v1/me/usage/issues",
        {
            "failures": [{"account": "plan-1", **totals}],
            "unpriced_models": [{"account": "plan-1", "model": LONG_NAMES["model"], **totals}],
            "source_reports": [{"account": "plan-1", "kind": "read_failed", "at": now}],
        },
    )
    browser_contract.json(
        "/v1/me/usage/price-source",
        {
            "source": "builtin",
            "can_edit": False,
            "model_count": 0,
            "fetched_at": None,
            "error": None,
        },
    )
    browser_contract.json("/v1/me/usage/events", {"events": [], "next_before": None})
    browser_contract.json("/v1/me/usage/sources", {"sources": []})

    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    routes = [
        ("usage-board-main", "/frame/usage/board" if vp_label == "side-panel" else "/usage/board"),
        (
            "usage-board-cost",
            "/frame/usage/board/cost" if vp_label == "side-panel" else "/usage/board/cost",
        ),
        (
            "usage-board-issues",
            "/frame/usage/board/issues" if vp_label == "side-panel" else "/usage/board/issues",
        ),
        (
            "usage-board-account",
            "/frame/usage/board/plan-1" if vp_label == "side-panel" else "/usage/board/plan-1",
        ),
        (
            "usage-board-models",
            "/frame/usage/board/plan-1/models"
            if vp_label == "side-panel"
            else "/usage/board/plan-1/models",
        ),
        (
            "usage-board-settings",
            "/frame/usage/board/plan-1/settings"
            if vp_label == "side-panel"
            else "/usage/board/plan-1/settings",
        ),
        ("usage-board-drawer", "/usage/board?settings=1"),
        ("usage-page", "/usage"),
    ]
    ready_markers = {
        "usage-board-main": lambda: expect(
            page.get_by_text("Long account name with multiple segments").first
        ).to_be_visible(timeout=8_000),
        "usage-board-cost": lambda: expect(page.get_by_text("分析工具").first).to_be_visible(
            timeout=8_000
        ),
        "usage-board-issues": lambda: expect(page.get_by_text("未定价模型").first).to_be_visible(
            timeout=8_000
        ),
        "usage-board-account": lambda: expect(page.get_by_text("费用明细").first).to_be_visible(
            timeout=8_000
        ),
        "usage-board-models": lambda: expect(
            page.get_by_text("GPT-long-model").first
        ).to_be_visible(timeout=8_000),
        "usage-board-settings": lambda: expect(page.get_by_text("账户设置").first).to_be_visible(
            timeout=8_000
        ),
        "usage-board-drawer": lambda: expect(
            page.get_by_test_id("usage-settings-drawer")
        ).to_be_visible(timeout=5_000),
        "usage-page": lambda: expect(
            page.get_by_role("heading", name="Usage").first
        ).to_be_visible(timeout=8_000),
    }
    for surface, path in routes:
        if surface == "usage-page" and vp_label == "side-panel":
            page.set_viewport_size({"width": 800, "height": 900})
        else:
            page.set_viewport_size({"width": width, "height": height})
        page.goto(f"{browser_contract.base_url}{path}")
        page.wait_for_load_state("domcontentloaded")
        try:
            expect(page.get_by_text("Page not found")).to_have_count(0, timeout=8_000)
            expect(page.get_by_text("正在读取模型用量")).to_have_count(0, timeout=8_000)
            ready_markers[surface]()
        except AssertionError as exc:
            _save_shot(page, output_path, f"{surface}__{vp_label}")
            _write_error_record(surface, vp_label, output_path, exc)
            _record_audit_error(surface, vp_label, exc)
            continue
        page.wait_for_timeout(150)
        _probe_and_record(page, surface=surface, viewport_label=vp_label, output_path=output_path)


# ---------------------------------------------------------------------------
# Group 6: Tasks Tab + Task Board (/task-board, /frame/task-board) + Automations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_tasks_and_automations(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _seed_live_chat_extras(chat_session_contract)
    sid = chat_session_contract.session_id
    now = datetime.now(UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    now_epoch = int(now.timestamp())

    # 1. Right panel Tasks tab with mother/child long steps
    chat_session_contract.contract.json(
        f"/v1/sessions/{sid}/journal",
        {
            **list_payload(
                [
                    {
                        "id": "j0",
                        "position": 0,
                        "created_at": now_epoch - 600,
                        "scheduled_task_run_id": None,
                        "step": None,
                        "author": {"type": "agent"},
                        "kind": "plan",
                        "content": {
                            "name": "Coordinate cross-module responsive fit audit across panels",
                            "version": 1,
                            "source": "agent",
                            "steps": [
                                {
                                    "id": "probe",
                                    "name": (
                                        "Verify narrow viewport form controls and popups "
                                        "across all settings tabs"
                                    ),
                                    "goal": "Record width overflows",
                                    "depends_on": [],
                                },
                                {
                                    "id": "verify",
                                    "name": (
                                        "Aggregate blind truncation defects with "
                                        "shared-component diagnosis"
                                    ),
                                    "goal": "Produce ranked audit matrix",
                                    "depends_on": ["probe"],
                                },
                            ],
                        },
                    },
                    {
                        "id": "j1",
                        "position": 1,
                        "created_at": now_epoch - 300,
                        "scheduled_task_run_id": None,
                        "step": "probe",
                        "author": {"type": "agent"},
                        "kind": "status",
                        "content": {
                            "status": "started",
                            "text": "Running responsive viewport sweeps",
                            "linked_sessions": ["child-audit-1"],
                        },
                    },
                ]
            ),
            "linked_sessions": {
                "child-audit-1": {
                    "id": "child-audit-1",
                    "title": "Extended child worker session investigating mobile sidebar drawers",
                    "status": "running",
                    "updated_at": now_epoch - 30,
                }
            },
        },
    )
    chat_session_contract.contract.json(
        f"/v1/sessions/{sid}/child_sessions",
        list_payload(
            [
                {
                    "id": "child-audit-1",
                    "object": "conversation",
                    "title": "Extended child worker session investigating mobile sidebar drawers",
                    "status": "running",
                    "created_at": now_epoch - 300,
                    "updated_at": now_epoch - 30,
                    "host_id": "host-alpha",
                    "workspace": _LONG_PATH,
                    "project_id": "proj-1",
                    "labels": {},
                }
            ]
        ),
    )
    # Seed Task Board & Automations endpoints cleanly
    overview = empty_task_board_overview(now_iso)
    overview["tiles"]["waitingTasks"] = 1
    ex101_item = {
        "source": "example",
        "uid": "retry-1",
        "projectKey": "src:example",
        "groupId": "v2",
        "key": "EX-101",
        "title": (
            "Approve extended retry budget for multi-region background pipeline synchronization"
        ),
        "progress": "in-process",
        "state": "waiting",
        "scheduled": True,
        "plannedAt": (now + timedelta(hours=8)).isoformat().replace("+00:00", "Z"),
        "waitingNote": "Confirm retry threshold before continuing deployment wave",
        "at": now_iso,
        "stale": False,
        "liveSessions": [sid],
        "workedSessions": [sid],
    }
    overview["waiting"]["decide"] = [ex101_item]
    overview["timeline"]["future12h"] = {"count": 1, "items": [ex101_item]}
    c = chat_session_contract.contract
    c.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    c.json("/v1/me/tasks/overview", overview)
    c.json("/v1/me/tasks/by-session", {"session": sid, "entries": []})
    c.json(
        "/v1/me/tasks/sources",
        {"sources": [{"id": "example", "label": "Example Tracker", "kind": "local"}]},
    )
    c.json("/v1/me/tasks/tree", {"roots": [], "entries": overview["waiting"]["decide"]})
    c.json("/v1/me/tasks", {"entries": overview["waiting"]["decide"], "updated": now_iso})
    c.json("/v1/me/tasks/history", {"entries": []})
    c.json("/v1/me/tasks/summary", {"projects": []})
    c.json("/v1/me/tasks/project-usage", {"projects": []})
    c.json("/v1/me/tasks/account-spend", {"cost_usd": 0, "priced_days": 0})
    c.json("/v1/me/tasks/counts", {"active": 1, "waiting": 1, "done24": 0})
    c.json("/v1/me/tasks/files/tree", {"total": 0, "projects": []})
    c.json("/v1/me/tasks/files/tasks", {"tasks": []})
    c.json("/v1/me/tasks/files", {"files": []})
    c.json("/v1/me/tasks/item", overview["waiting"]["decide"][0])
    c.json("/v1/me/tasks/item/sessions", {"sessions": []})
    c.json("/v1/me/tasks/search/options", {"hosts": ["host-alpha"], "agents": ["codex"]})
    c.json("/v1/me/tasks/search", {"entries": [], "total": 0})
    c.json("/v1/me/tasks/sources/example/display", {"display": {}})
    c.json("/v1/me/tasks/lookup", {"entries": []}, method="POST")
    c.json("/v1/me/tasks/asks", {"asks": []})
    c.json("/v1/me/tasks/attention", {"items": []})
    c.json("/v1/me/tasks/attention/item", {"item": None})
    c.json("/v1/me/tasks/native", {"entries": []})
    c.json("/v1/me/tasks/native/series", {"series": []})
    c.json("/v1/me/tasks/offers", {"offers": []})
    c.json("/v1/me/tasks/organizer/settings", {"enabled": False})
    c.json("/v1/me/tasks/summary/groups", {"groups": []})
    c.json("/v1/me/tasks/progress/overview", {"projects": []})
    c.json(
        "/v1/scheduled-tasks",
        {
            "scheduled_tasks": [
                {
                    "id": "auto-extended-check",
                    "name": "Nightly Cross-Repository Layout Regression Sweep Pipeline",
                    "prompt": (
                        "Run cross-repository responsive layout checks and report regressions."
                    ),
                    "rrule": "FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    "timezone": "UTC",
                    "owner_user_id": "example-operator",
                    "agent_id": "agent-codex-native",
                    "model_override": None,
                    "reasoning_effort": None,
                    "permission_mode": None,
                    "mcp_services": [],
                    "session_mode": "new",
                    "session_id": None,
                    "workspace": "https://github.com/example/extended-service-mesh-controller",
                    "host_id": None,
                    "project_id": "proj-1",
                    "execution_target": "managed_sandbox",
                    "state": "active",
                    "last_run_at": None,
                    "last_run_status": None,
                    "last_run_conversation_id": None,
                    "next_run_at": (now + timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
                    "created_at": now_epoch - 7200,
                    "updated_at": now_epoch - 300,
                }
            ]
        },
    )

    # Seed open right panel Tasks tab for chat workspace
    ws_w = 1280 if vp_label == "side-panel" else width
    _install_ui_env(page, width=ws_w, height=height, desktop_app=desktop)
    ws_state = json.dumps([{"id": sid, "state": {"open": True, "rightRailTab": "tasks"}}])
    page.add_init_script(
        f"localStorage.setItem('omnigent:session-workspace-state', {json.dumps(ws_state)});"
        "localStorage.setItem('omnigent:default-workspace-panel', 'open');"
    )
    page.goto(chat_session_contract.url)
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(200)
    _probe_and_record(
        page, surface="tasks-right-tab", viewport_label=vp_label, output_path=output_path
    )

    # 2. Task Board (+ frame 480x900 on side-panel) + SidePanel
    tb_w = 480 if vp_label == "side-panel" else width
    page.set_viewport_size({"width": tb_w, "height": height})
    tb_path = "/frame/task-board" if vp_label == "side-panel" else "/task-board"
    page.goto(f"{c.base_url}{tb_path}")
    page.wait_for_load_state("domcontentloaded")
    try:
        expect(
            page.locator("span:visible").filter(has_text="Nightly Cross-Repository").first
        ).to_be_visible(timeout=5_000)
    except AssertionError as exc:
        _record_audit_error("task-board", vp_label, exc)
    page.wait_for_timeout(100)
    _probe_and_record(page, surface="task-board", viewport_label=vp_label, output_path=output_path)

    # Open EX-101 task detail SidePanel
    row_btn = (
        page.locator("button:visible")
        .filter(has_text=re.compile("EX-101|Approve extended retry"))
        .first
    )
    if row_btn.count() > 0 and row_btn.is_visible():
        row_btn.click()
        try:
            expect(page.locator("#task-board-side-panel")).to_be_visible(timeout=5_000)
            page.wait_for_timeout(150)
            _probe_and_record(
                page,
                surface="task-board-side-panel",
                viewport_label=vp_label,
                output_path=output_path,
                shot_name=f"task-board-side-panel__{vp_label}__open",
                scope="#task-board-side-panel",
            )
        except AssertionError as exc:
            _save_shot(page, output_path, f"task-board-side-panel__{vp_label}__open")
            _record_audit_error("task-board-side-panel", vp_label, exc)
        finally:
            page.keyboard.press("Escape")
            page.wait_for_timeout(80)

    # 3. Automations /tasks list & create dialog
    auto_w = width if vp_label != "side-panel" else 800
    page.set_viewport_size({"width": auto_w, "height": height})
    page.goto(f"{c.base_url}/tasks")
    page.wait_for_load_state("domcontentloaded")
    try:
        expect(
            page.get_by_text(
                re.compile(r"Nightly Cross-Repository|Maybe later|稍后|以后", re.I)
            ).first
        ).to_be_visible(timeout=8_000)
    except AssertionError as exc:
        _record_audit_error("automations-list", vp_label, exc)
    page.wait_for_timeout(150)
    intro_skip = page.get_by_role(
        "button", name=re.compile("Maybe later|稍后|以后|暂不", re.I)
    ).first
    if intro_skip.count() > 0 and intro_skip.is_visible():
        intro_skip.click()
        expect(page.locator('[data-slot="dialog-overlay"]')).to_have_count(0, timeout=3_000)
    try:
        expect(page.get_by_text("Nightly Cross-Repository").first).to_be_visible(timeout=5_000)
    except AssertionError as exc:
        _record_audit_error("automations-list", vp_label, exc)
    _probe_and_record(
        page, surface="automations-list", viewport_label=vp_label, output_path=output_path
    )
    new_auto_btn = page.get_by_test_id("new-task-button").first
    _probe_popup_state(
        page,
        new_auto_btn,
        surface="dialog-new-scheduled-task",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="dialog",
    )


# ---------------------------------------------------------------------------
# Group 7: Right Panel + File Viewer (Files, Markdown, CSV, Changes, Terminals, Agents)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_right_panel_and_file_viewer(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _seed_live_chat_extras(chat_session_contract)

    sid = chat_session_contract.session_id
    c = chat_session_contract.contract

    md_body = "# Architecture Overview\n\nDetailed module matrix and data flow specification.\n"
    csv_body = (
        "surface_name,viewport_width,component_owner,overflow_px,truncation_status\n"
        "session-choice-editor,800,ChoiceLinkEditor,28,blind-truncation\n"
        "sidebar-header-filters,390,SidebarMenuBar,0,clean\n"
    )
    ts_body = (
        "export function renderAuditSummary(title: string): string {\n  return title.trim();\n}\n"
    )

    files = [
        {
            "path": "src/very-long-submodule-directory/audit-handler.ts",
            "name": "audit-handler.ts",
            "type": "file",
            "bytes": len(ts_body),
        },
        {
            "path": "docs/architecture-overview.md",
            "name": "architecture-overview.md",
            "type": "file",
            "bytes": len(md_body),
        },
        {
            "path": "data/metrics-summary.csv",
            "name": "metrics-summary.csv",
            "type": "file",
            "bytes": len(csv_body),
        },
    ]
    c.json(f"/v1/sessions/{sid}/resources/environments/default/filesystem", list_payload(files))
    c.json(
        f"/v1/sessions/{sid}/resources/environments/default/changes",
        list_payload(
            [
                {
                    "path": "src/very-long-submodule-directory/audit-handler.ts",
                    "name": "src/very-long-submodule-directory/audit-handler.ts",
                    "status": "modified",
                    "bytes": len(ts_body),
                    "modified_at": 1,
                }
            ]
        ),
    )
    c.json(
        f"/v1/sessions/{sid}/resources/environments/default/filesystem/docs/architecture-overview.md",
        {
            "object": "session.environment.filesystem.file_content",
            "path": "docs/architecture-overview.md",
            "content_type": "text/markdown",
            "encoding": "utf-8",
            "content": md_body,
            "bytes": len(md_body),
        },
    )
    c.json(
        f"/v1/sessions/{sid}/resources/environments/default/filesystem/data/metrics-summary.csv",
        {
            "object": "session.environment.filesystem.file_content",
            "path": "data/metrics-summary.csv",
            "content_type": "text/csv",
            "encoding": "utf-8",
            "content": csv_body,
            "bytes": len(csv_body),
        },
    )
    c.json(
        f"/v1/sessions/{sid}/resources/environments/default/filesystem/src/very-long-submodule-directory/audit-handler.ts",
        {
            "object": "session.environment.filesystem.file_content",
            "path": "src/very-long-submodule-directory/audit-handler.ts",
            "content_type": "text/typescript",
            "encoding": "utf-8",
            "content": ts_body,
            "bytes": len(ts_body),
        },
    )
    c.json(
        f"/v1/sessions/{sid}/resources/environments/default/diff/src/very-long-submodule-directory/audit-handler.ts",
        {
            "object": "session.environment.filesystem.file_diff",
            "path": "src/very-long-submodule-directory/audit-handler.ts",
            "before": "// initial version\n",
            "after": ts_body,
        },
    )
    c.json(
        f"/v1/sessions/{sid}/resources/terminals",
        list_payload(
            [
                {
                    "id": "term-audit-1",
                    "object": "terminal",
                    "name": "extended-worker-terminal-session",
                    "metadata": {
                        "running": True,
                        "terminal_name": "worker-shell",
                        "session_key": "main",
                    },
                }
            ]
        ),
    )

    ws_w = 1280 if vp_label == "side-panel" else width
    _install_ui_env(page, width=ws_w, height=height, desktop_app=desktop)
    ws_state = json.dumps([{"id": sid, "state": {"open": True, "rightRailTab": "files"}}])
    page.add_init_script(
        f"localStorage.setItem('omnigent:session-workspace-state', {json.dumps(ws_state)});"
        "localStorage.setItem('omnigent:default-workspace-panel', 'open');"
    )

    # Open CSV viewer first
    page.goto(f"{c.base_url}/c/{sid}?file=data/metrics-summary.csv")
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(200)
    loading_csv = page.get_by_text(re.compile(r"^Loading(\.\.\.|…)", re.I)).first
    if loading_csv.count() > 0 and loading_csv.is_visible():
        loading_csv.wait_for(state="hidden", timeout=5_000)
    try:
        expect(page.locator("[data-preview-scroll]").first).to_be_visible(timeout=5_000)
    except AssertionError as exc:
        _record_audit_error("right-panel-csv-viewer", vp_label, exc)
    page.wait_for_timeout(150)
    _probe_and_record(
        page, surface="right-panel-csv-viewer", viewport_label=vp_label, output_path=output_path
    )

    # Open Markdown viewer
    page.goto(f"{c.base_url}/c/{sid}?file=docs/architecture-overview.md")
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(200)
    _probe_and_record(
        page, surface="right-panel-md-viewer", viewport_label=vp_label, output_path=output_path
    )

    # Open diff viewer
    page.goto(
        f"{c.base_url}/c/{sid}?file=src/very-long-submodule-directory/audit-handler.ts&diff=1"
    )
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(300)
    loading_ind = page.get_by_text(re.compile(r"^Loading(\.\.\.|…)|^Loading diff", re.I)).first
    if loading_ind.count() > 0 and loading_ind.is_visible():
        loading_ind.wait_for(state="hidden", timeout=5_000)
    page.wait_for_timeout(450)
    _probe_and_record(
        page, surface="right-panel-diff-viewer", viewport_label=vp_label, output_path=output_path
    )

    # Probe FileViewer Open-in menu if present
    _probe_popup_state(
        page,
        page.get_by_role("button", name=re.compile("Open in|打开方式", re.I)).first,
        surface="right-panel-open-in-menu",
        viewport_label=vp_label,
        output_path=output_path,
        shot_name="open",
        optional_reason="fixture has no host editor target for Open in",
    )

    # Probe Changes / Terminals / Agents tabs in RightPanel
    for tab_key in ("changes", "terminals", "subagents"):
        page.goto(f"{c.base_url}/c/{sid}?tab={tab_key}")
        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(180)
        _probe_and_record(
            page,
            surface=f"right-panel-{tab_key}",
            viewport_label=vp_label,
            output_path=output_path,
        )


# ---------------------------------------------------------------------------
# Group 8: Question & Approval Cards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_question_and_approval_cards(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    chat = chat_session_contract
    _seed_live_chat_extras(chat)
    open_live(page, chat, {"width": width, "height": height})

    # Async question card with 3 questions + attachments
    chat.emit(
        {
            "event": "response.elicitation_request",
            "data": {
                "elicitation_id": "fit-question-1",
                "params": {
                    "mode": "form",
                    "message": (
                        "Provide missing architecture decisions and attach diagnostic captures."
                    ),
                    "phase": "async_question",
                    "policy_name": "claude_async_question",
                    "async_kind": "question",
                    "ask_user_question": {
                        "questions": [
                            {
                                "id": "q1",
                                "header": "Popup Anchor Strategy",
                                "question": (
                                    "Which shared container constraint should anchor dropdown "
                                    "and combobox widths on narrow viewports?"
                                ),
                                "options": [
                                    {
                                        "label": (
                                            "A: Constrain PopoverContent max-width cleanly "
                                            "inside 100vw minus gutter"
                                        )
                                    },
                                    {
                                        "label": (
                                            "B: Keep trigger width min-w and allow horizontal "
                                            "container scrolling"
                                        )
                                    },
                                ],
                            },
                            {
                                "id": "q2",
                                "header": "Truncation Reveal Rule",
                                "question": (
                                    "How should multi-segment model identifiers reveal "
                                    "full values when space is bounded?"
                                ),
                                "options": [
                                    {
                                        "label": (
                                            "Add native title plus accessible focusable "
                                            "tooltip trigger"
                                        )
                                    },
                                    {"label": "Wrap text onto multiple lines inside table cells"},
                                ],
                            },
                            {
                                "id": "q3",
                                "header": "Card Height Cap & Expand Behavior",
                                "question": (
                                    "When an elicitation or approval message exceeds 40% "
                                    "of viewport height, how should the card contain it?"
                                ),
                                "options": [
                                    {
                                        "label": (
                                            "Scroll inner body up to threshold and show an "
                                            "inline expand button"
                                        )
                                    },
                                    {
                                        "label": (
                                            "Collapse after four lines and open full text "
                                            "in a drawer"
                                        )
                                    },
                                ],
                            },
                        ]
                    },
                },
            },
        }
    )
    q_card = page.get_by_test_id("approval-card").last
    expect(q_card).to_be_visible(timeout=5_000)
    file_input = q_card.locator('input[type="file"]').first
    if file_input.count() > 0:
        file_input.set_input_files(
            [
                {
                    "name": "extended-viewport-layout-capture.png",
                    "mimeType": "image/png",
                    "buffer": _PNG_1X1,
                },
                {
                    "name": "architecture-specification-draft-v2.pdf",
                    "mimeType": "application/pdf",
                    "buffer": b"%PDF-1.7",
                },
            ]
        )
    page.wait_for_timeout(150)
    _probe_and_record(
        page,
        surface="question-card",
        viewport_label=vp_label,
        output_path=output_path,
        scope=q_card,
    )

    # Approval card with long MCP tool name
    chat.emit(
        {
            "event": "response.elicitation_request",
            "data": {
                "elicitation_id": "fit-approval-2",
                "params": {
                    "mode": "form",
                    "message": (
                        "Approve execution of "
                        "mcp__workspace_inspector__analyze_nested_component_boundaries?"
                    ),
                    "phase": "pre_tool_use",
                    "policy_name": "permission",
                    "tool_name": "mcp__workspace_inspector__analyze_nested_component_boundaries",
                    "requestedSchema": {},
                },
            },
        }
    )
    mcp_card = page.get_by_test_id("approval-card").nth(1)
    expect(mcp_card).to_be_visible(timeout=5_000)
    mcp_card.scroll_into_view_if_needed()
    page.wait_for_timeout(120)
    _probe_and_record(
        page,
        surface="approval-card",
        viewport_label=vp_label,
        output_path=output_path,
        scope=mcp_card,
    )

    # Passed-to-user ACP approval card with a 35-line SSH deployment script (pending & settled)
    long_ssh_script = "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            *[
                f"ssh -i ~/.ssh/deploy_key operator@host-alpha.example.test "
                f"'systemctl status worker-service-{i:02d}.service "
                f"&& journalctl -u worker-service-{i:02d} -n 20'"
                for i in range(1, 35)
            ],
        ]
    )
    chat.emit(
        {
            "event": "response.elicitation_request",
            "data": {
                "elicitation_id": "fit-approval-acp-long",
                "params": {
                    "mode": "form",
                    "message": f"Run remote deployment verification script?\n{long_ssh_script}",
                    "phase": "acp_permission",
                    "policy_name": "permission",
                    "triage": {
                        "offer_id": "offer-audit-1",
                        "root_session_id": "root-audit-session",
                        "mode": "answer",
                        "state": "passed",
                        "note": "Parent session escalated this remote SSH script for your review.",
                        "recommend": "approve",
                    },
                    "requestedSchema": {},
                },
            },
        }
    )
    acp_pending_card = page.get_by_test_id("approval-card").nth(2)
    expect(acp_pending_card).to_be_visible(timeout=5_000)
    acp_pending_card.scroll_into_view_if_needed()
    page.wait_for_timeout(150)
    _probe_and_record(
        page,
        surface="approval-card-acp-long-pending",
        viewport_label=vp_label,
        output_path=output_path,
        scope=acp_pending_card,
    )

    acp_pending_card.get_by_role("button", name="Approve", exact=True).click()
    acp_settled_card = page.locator('[data-testid="approval-card"][data-state="responded"]').last
    expect(acp_settled_card).to_be_visible(timeout=5_000)
    acp_settled_card.scroll_into_view_if_needed()
    page.wait_for_timeout(150)
    _probe_and_record(
        page,
        surface="approval-card-acp-long-settled",
        viewport_label=vp_label,
        output_path=output_path,
        scope=acp_settled_card,
    )


# ---------------------------------------------------------------------------
# Group 9: Global Dialogs & QuickPicks (Command Palette, QuickPick, Project Settings, Rename)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vp_label", "width", "height", "desktop"), _VIEWPORTS)
@_collect_audit_errors
def test_ui_fit_global_dialogs_and_menus(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    vp_label: str,
    width: int,
    height: int,
    desktop: bool,
) -> None:
    _install_ui_env(page, width=width, height=height, desktop_app=desktop)
    chat = chat_session_contract
    _seed_live_chat_extras(chat)
    _append_sidebar_sessions(
        chat,
        [
            {
                "id": f"{90:032x}",
                "object": "conversation",
                "title": _LONG_SESSION,
                "project_id": "proj-1",
                "project_name": _LONG_PROJECT,
                "status": "idle",
                "host_id": "host-alpha",
                "workspace": _LONG_PATH,
                "created_at": int(time.time()) - 100,
                "updated_at": int(time.time()) - 50,
                "labels": {},
            }
        ],
    )
    chat.contract.json("/v1/projects", list_payload([{"id": "proj-1", "name": _LONG_PROJECT}]))
    chat.contract.json("/v1/sessions/projects", [{"id": "proj-1", "name": _LONG_PROJECT}])

    open_live(page, chat, {"width": width, "height": height})

    # 1. Command Palette (Meta+K / Control+K)
    page.keyboard.press("Control+k")
    if page.get_by_test_id("command-palette-input").count() == 0:
        page.keyboard.press("Meta+k")
    if page.get_by_test_id("command-palette-input").count() > 0:
        try:
            page.wait_for_timeout(150)
            _probe_and_record(
                page,
                surface="dialog-command-palette",
                viewport_label=vp_label,
                output_path=output_path,
            )
        finally:
            page.keyboard.press("Escape")
            page.wait_for_timeout(100)

    # 2. Go-to-File QuickPick (`⌘P` / Files finder)
    page.keyboard.press("Control+p")
    if page.locator("[data-quick-pick-dialog]").count() == 0:
        page.keyboard.press("Meta+p")
    if page.locator("[data-quick-pick-dialog]").count() > 0:
        try:
            page.wait_for_timeout(150)
            _probe_and_record(
                page,
                surface="dialog-quick-pick",
                viewport_label=vp_label,
                output_path=output_path,
            )
        finally:
            page.keyboard.press("Escape")
            page.wait_for_timeout(100)

    # 3. Rename session dialog via session actions menu
    actions_btn = (
        page.get_by_test_id("header-conversation-actions")
        .or_(page.get_by_test_id("session-actions-menu"))
        .first
    )
    if actions_btn.count() > 0 and actions_btn.is_visible():
        actions_btn.click()
        page.wait_for_timeout(120)
        ren_item = page.get_by_role("menuitem", name=re.compile("Rename|重命名", re.I)).first
        if ren_item.count() > 0 and ren_item.is_visible():
            ren_item.click()
            try:
                page.wait_for_timeout(150)
                _probe_and_record(
                    page,
                    surface="dialog-rename-session",
                    viewport_label=vp_label,
                    output_path=output_path,
                )
            finally:
                page.keyboard.press("Escape")
                page.wait_for_timeout(100)
        else:
            page.keyboard.press("Escape")

    # 4. Project settings dialog from sidebar project menu (if visible)
    if width < 1181 and not desktop:
        toggle = page.get_by_role("button", name="Open sidebar").first
        if toggle.count() > 0 and toggle.is_visible():
            toggle.click()
            page.wait_for_timeout(250)
    if width >= 1181 or desktop:
        proj_row = page.get_by_text(_LONG_PROJECT).first
        if proj_row.count() > 0 and proj_row.is_visible():
            proj_row.hover()
            page.wait_for_timeout(80)
    proj_btn = page.get_by_test_id("project-actions").first
    proj_box = proj_btn.bounding_box() if proj_btn.count() > 0 and proj_btn.is_visible() else None
    if proj_box and proj_box["x"] >= 0:
        proj_btn.click()
        page.wait_for_timeout(120)
        settings_item = page.get_by_role(
            "menuitem", name=re.compile("Project settings|Settings|设置", re.I)
        ).first
        if settings_item.count() > 0 and settings_item.is_visible():
            settings_item.click()
            try:
                page.wait_for_timeout(180)
                dialog = page.get_by_role("dialog").last
                _probe_and_record(
                    page,
                    surface="dialog-project-settings",
                    viewport_label=vp_label,
                    output_path=output_path,
                )
                # Probe additional tabs inside ProjectSettingsDialog
                for idx, tab in enumerate(dialog.get_by_role("tab").all()[1:4], start=1):
                    if tab.is_visible():
                        tab.click()
                        page.wait_for_timeout(120)
                        tab_name = f"tab-{idx}"
                        _probe_and_record(
                            page,
                            surface=f"dialog-project-settings-{tab_name}",
                            viewport_label=vp_label,
                            output_path=output_path,
                        )
            finally:
                page.keyboard.press("Escape")
