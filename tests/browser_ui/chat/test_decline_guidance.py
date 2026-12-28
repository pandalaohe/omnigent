"""Guided rejection in the built SPA against synthetic approval API responses."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterator
from itertools import combinations
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Locator, Page, Request, Route, WebSocketRoute, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    chat_session_handle,
    list_payload,
)
from tests.browser_ui.conftest import BrowserContract

_CHILD = "conv_child_verify_result_" + "a1b2c3d4" * 10
_PARENT = "conv_parent"
_VIEWER = "browser-editor"
_ELICITATION = "elicit_demo"
_FINGERPRINT = "bound-demo"
_OPEN = "Reject with guidance"
_CONFIRM = "Confirm rejection with guidance"
_CHECK = "Check guidance status"
_REASON = "Ownership unclear."
_NEXT_STEP = "Keep it and verify the result."
_PREVIEW = f"Reason: {_REASON}\nNext step: {_NEXT_STEP}"
_ACKNOWLEDGED = "The original turn acknowledged the guidance. Task progress is unconfirmed."
_BLIND = "Guidance was withheld because the approval's visibility or authority changed."


@pytest.fixture
def guidance_chat(page: Page, browser_contract: BrowserContract) -> Iterator[ChatSessionContract]:
    origin = urlsplit(browser_contract.base_url)

    def loopback_only(route: Route) -> None:
        request = route.request
        # Simulate no desktop app listening on the three handoff probe ports.
        if request.method == "GET" and re.fullmatch(
            r"http://127\.0\.0\.1:2841[789]/status", request.url
        ):
            route.abort("connectionrefused")
            return
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            route.fallback()
        else:
            browser_contract.violations.append(
                f"Unexpected external {request.resource_type} "
                f"scheme={target.scheme} host={target.hostname or '(none)'}"
            )
            route.abort("blockedbyclient")

    def deny_websocket(socket: WebSocketRoute) -> None:
        target = urlsplit(socket.url)
        browser_contract.violations.append(
            f"Unexpected websocket scheme={target.scheme} host={target.hostname or '(none)'}"
        )
        # Close the intercepted socket after Playwright opens the mock handshake.
        asyncio.get_running_loop().create_task(
            socket._impl_obj.close(code=1008, reason="Unexpected browser-contract WebSocket")
        )

    browser_contract.route("**/*", loopback_only)
    browser_contract.websocket("**/*", deny_websocket)
    updates_url = re.escape(f"ws://{origin.netloc}/v1/sessions/updates")
    for chat in chat_session_handle(page, browser_contract, session_id=_CHILD):
        # The helper's later wildcard wins within this context. Restrict it to the
        # exact fixture origin and path, including when an external URL has the same path.
        browser_contract.websocket(re.compile(rf"^(?!{updates_url}(?:\?|$))"), deny_websocket)
        yield chat


def _request_event(elicitation_id: str, command: str, **params: object) -> dict:
    return {
        "elicitation_id": elicitation_id,
        "params": {
            "mode": "form",
            "message": f"Run the check: {command}?",
            "phase": "codex_command_approval",
            "async_kind": "approval",
            "command": command,
            "requestedSchema": {},
            "decline_guidance_v1": True,
            "decline_guidance_structured": True,
            "decline_guidance_fingerprint": _FINGERPRINT,
            "approval_request_fingerprint": "command-demo",
            **params,
        },
    }


def _binding_path(elicitation_id: str) -> str:
    return f"/v1/sessions/{_CHILD}/elicitations/{elicitation_id}"


def _button(container: Page | Locator, label: str) -> Locator:
    return container.get_by_role("button", name=label, exact=True)


def _text_geometry(element: Locator) -> dict:
    return element.evaluate("""node => {
        const bounds = node.getBoundingClientRect();
        const range = document.createRange();
        range.selectNodeContents(node);
        const lines = [...range.getClientRects()].filter(rect => rect.width > 0);
        return {
            box: bounds.toJSON(),
            lineCount: new Set(lines.map(rect => rect.top)).size,
            horizontalFit: node.scrollWidth <= node.clientWidth + 1 && lines.every(
                rect => rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1
            ),
            verticalFit: node.scrollHeight <= node.clientHeight + 1,
        };
    }""")


def _focus_geometry(field: Locator) -> dict:
    return field.evaluate("""async node => {
        const clip = await new Promise(resolve => {
            const observer = new IntersectionObserver(([entry]) => {
                observer.disconnect();
                resolve(entry);
            });
            observer.observe(node);
        });
        const box = clip.boundingClientRect;
        const { offsetLeft, offsetTop, width, height } = visualViewport;
        return {
            box: box.toJSON(),
            intersectionRatio: clip.intersectionRatio,
            focusVisible: node.matches(':focus-visible'),
            withinVisualViewport:
                box.left >= offsetLeft && box.right <= offsetLeft + width &&
                box.top >= offsetTop && box.bottom <= offsetTop + height,
            centerReceivesPointer: document.elementFromPoint(
                (box.left + box.right) / 2, (box.top + box.bottom) / 2
            ) === node,
        };
    }""")


def _edge_hits(control: Locator) -> dict[str, bool]:
    return control.evaluate("""node => {
        node.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
        const {left, top, right, bottom, width, height} = node.getBoundingClientRect();
        const centerX = left + width / 2;
        const centerY = top + height / 2;
        // Probe just inside each side at its midpoint to avoid the rounded corners.
        const points = {
            top: [centerX, top + 1],
            bottom: [centerX, bottom - 1],
            left: [left + 1, centerY],
            right: [right - 1, centerY],
        };
        return Object.fromEntries(Object.entries(points).map(([side, [x, y]]) => [
            side, node.contains(document.elementFromPoint(x, y)),
        ]));
    }""")


def _open_inbox(
    page: Page, chat: ChatSessionContract, event: dict, resolutions: list[dict]
) -> tuple[list[str], Callable[[], None]]:
    contract = chat.contract
    inbox_url = f"{chat.base_url}/inbox"
    parent_path = f"/v1/sessions/{_PARENT}"
    offered = True
    blind = False
    notices: list[str] = []

    def parent_snapshot(_request: Request) -> dict:
        pending_event = event
        if offered:
            pending_event = {
                **event,
                "params": {
                    **event["params"],
                    "triage": {
                        "offer_id": "offer_demo",
                        "root_session_id": _PARENT,
                        "mode": "answer",
                        "state": "offered",
                    },
                },
            }
        pending = not resolutions
        return {
            **chat.session_snapshot(),
            "id": _PARENT,
            "title": "Parent review",
            "pending_elicitations_count": 0,
            "child_pending_elicitations_count": int(pending),
            "pending_approval_ids": [_ELICITATION] if pending else [],
            "pending_elicitations": [pending_event] if pending else [],
        }

    def list_notices(_request: Request) -> dict:
        body = (
            _BLIND
            if blind
            else (
                f"{_ACKNOWLEDGED}\n\nLast checked 2024-01-01 00:00 UTC. "
                f"[Check session](/c/{_CHILD})."
            )
        )
        notices.append(body)
        data = (
            [
                {
                    "id": "inbox_demo",
                    "kind": "info",
                    "origin": "system",
                    "title": "Approval declined",
                    "body_md": body,
                    "source_session_id": None,
                    "links": [],
                    "actions": [],
                    "status": "read",
                    "created_at": 1_704_067_200,
                }
            ]
            if resolutions
            else []
        )
        return {"data": data, "next_cursor": None, "unread_count": 0}

    def read_blind() -> None:
        nonlocal blind
        blind = True
        page.reload()

    contract.json(
        "/v1/info",
        {
            "accounts_enabled": False,
            "single_user": True,
            "sharing_mode": "off",
            "inbox_items_available": True,
            "features": {},
        },
    )
    contract.json("/v1/sessions", lambda request: list_payload([parent_snapshot(request)]))
    contract.json(parent_path, parent_snapshot)
    contract.json(f"{parent_path}/items", list_payload([]))
    contract.json(
        f"{parent_path}/child_sessions",
        list_payload([{"id": _CHILD, "title": "Verify result", "busy": False}]),
    )
    contract.json("/v1/inbox/items", list_notices)
    with page.expect_response(lambda response: urlsplit(response.url).path == parent_path):
        page.goto(inbox_url)
    expect(page.get_by_text("Nothing waiting on you", exact=True)).to_be_visible()
    expect(page.get_by_test_id("inbox-item")).to_have_count(0)
    offered = False
    page.reload()
    return notices, read_blind


def _prove_ambiguous_recovery(page: Page, chat: ChatSessionContract) -> None:
    # The second request is separate so the primary case always records a 202.
    elicitation_id = "elicit_demo_lost"
    command = "pnpm vitest --run"
    event = _request_event(elicitation_id, command)
    binding = _binding_path(elicitation_id)
    contract = chat.contract
    lost_posts: list[dict] = []
    status_checks: list[dict] = []
    pending_reads: list[Route] = []
    session_path = f"/v1/sessions/{_CHILD}"
    slim_query = {key: ["false"] for key in ("include_items", "include_liveness", "include_usage")}

    def is_exact_snapshot(request: Request) -> bool:
        url = urlsplit(request.url)
        return (
            request.method == "GET"
            and url.path == session_path
            and parse_qs(url.query) == slim_query
        )

    def lose_post(route: Route) -> None:
        if route.request.method != "POST":
            route.fallback()
            return
        lost_posts.append(route.request.post_data_json)
        route.abort("failed")

    def unavailable(request: Request) -> dict:
        status_checks.append(parse_qs(urlsplit(request.url).query))
        return {"status": "unavailable"}

    def hold_matching_snapshot(route: Route) -> None:
        if status_checks and not pending_reads and is_exact_snapshot(route.request):
            pending_reads.append(route)
        else:
            route.fallback()

    contract.route(chat.base_url + f"{binding}/resolve", lose_post)
    contract.json(f"{binding}/guidance-status", unavailable)
    chat.update_session(pending_elicitations=[event], pending_elicitations_count=1)
    chat.emit({"event": "response.elicitation_request", "data": event})
    card = page.get_by_test_id("approval-card").filter(has_text=command)
    _button(card, _OPEN).click()
    card.get_by_role("textbox", name="Why are you rejecting this?").fill(_REASON)
    card.get_by_role("textbox", name="What should the session do next?").fill(_NEXT_STEP)
    _button(card, _CONFIRM).click()
    check = _button(card, _CHECK)
    expect(check).to_be_visible()
    expect(_button(card, _OPEN)).to_have_count(0)
    assert status_checks == []

    contract.route(
        re.compile(rf"^{re.escape(chat.base_url + session_path)}\?"), hold_matching_snapshot
    )
    with page.expect_request(is_exact_snapshot):
        check.click()
    # Waiting for a matching editable snapshot cannot unlock a replacement verdict.
    expect(card.get_by_text("Checking guidance status…", exact=True)).to_be_visible()
    expect(_button(card, _OPEN)).to_have_count(0)
    expect(_button(card, "Approve")).to_have_count(0)
    expect(_button(card, "Reject")).to_have_count(0)
    assert len(pending_reads) == 1
    pending_reads[0].fulfill(json=chat.session_snapshot())
    for label in (_OPEN, "Approve", "Reject"):
        expect(_button(card, label)).to_be_enabled()
    expect(check).to_have_count(0)
    assert status_checks == [{"request_fingerprint": [_FINGERPRINT]}]
    assert lost_posts == [
        {
            "action": "decline",
            "content": {
                "decline_reason": _REASON,
                "next_step": _NEXT_STEP,
                "decline_guidance_version": 2,
                "request_fingerprint": _FINGERPRINT,
            },
        }
    ]


@pytest.mark.parametrize("surface", ["chat", "inbox"])
@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(
            390, 844, marks=pytest.mark.browser_context_args(has_touch=True, is_mobile=True)
        ),
        (1280, 800),
    ],
)
def test_decline_guidance(
    page: Page,
    guidance_chat: ChatSessionContract,
    output_path: str,
    surface: str,
    width: int,
    height: int,
) -> None:
    chat = guidance_chat
    contract = chat.contract
    session_path = f"/v1/sessions/{_CHILD}"
    binding = _binding_path(_ELICITATION)
    page.set_viewport_size({"width": width, "height": height})
    chat.harness = "codex-native"
    chat.update_session(permission_level=2, owner=_VIEWER, title="Verify result")
    contract.json("/v1/me", {"user_id": _VIEWER, "is_admin": False})
    contract.json(f"{session_path}/policies", list_payload([]))
    contract.json(f"{session_path}/owner", {"owner": None})
    contract.json(
        f"{session_path}/permissions",
        {"permissions": [], "next_cursor": None, "managed_by_automation": None},
    )
    contract.json(f"{session_path}/codex_goal", {"goal": None})
    contract.json("/v1/policy-registry", list_payload([]))
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    resolutions: list[dict] = []
    status_checks: list[dict] = []
    outcome = "pending"

    def resolve(request: Request) -> dict:
        resolutions.append(request.post_data_json)
        return {"queued": False}

    def status(request: Request) -> dict:
        status_checks.append(parse_qs(urlsplit(request.url).query))
        return {"status": outcome}

    contract.json(f"{binding}/resolve", resolve, method="POST", status=202)
    contract.json(f"{binding}/guidance-status", status)
    command = "pnpm vitest"
    target = _CHILD
    if surface == "inbox":
        source = {"session_id": _CHILD, "label": "Verify result"}
        event = _request_event(_ELICITATION, command, target_session_id=_CHILD, source=source)
        notices, read_blind = _open_inbox(page, chat, event, resolutions)
        target = f"Verify result ({_CHILD})"
    else:
        event = _request_event(_ELICITATION, command)
        page.goto(chat.url)
        chat.wait_for_stream()
        chat.update_session(pending_elicitations=[event], pending_elicitations_count=1)
        chat.emit({"event": "response.elicitation_request", "data": event})

    card = page.get_by_test_id("approval-card")
    toggle = _button(card, _OPEN)
    expect(toggle).to_be_visible()
    output = Path(output_path)
    output.mkdir(parents=True, exist_ok=True)
    prefix = output / f"decline-guidance-{surface}-{width}"
    collapsed = card.bounding_box()
    assert collapsed is not None
    reference_height = 452 if surface == "inbox" else 324
    edge_hits: dict[str, dict[str, dict[str, bool]]] = {}
    action_overlaps: dict[str, list[tuple[str, str]]] = {}
    measurements: dict[str, object] = {
        "collapsed": collapsed,
        "referenceHeight": reference_height,
        "heightDelta": collapsed["height"] - reference_height,
        "edgeHits": edge_hits,
        "actionOverlaps": action_overlaps,
    }
    geometry_issues: list[str] = []
    if width == 390 and collapsed["height"] > reference_height:
        geometry_issues.append(
            f"Collapsed {surface} card is taller than {reference_height}px: {collapsed['height']}"
        )

    def record_geometry() -> None:
        measurements["issues"] = geometry_issues
        prefix.with_suffix(".geometry.json").write_text(json.dumps(measurements, indent=2) + "\n")

    def measure_actions(*groups: tuple[str, tuple[str, ...], Locator]) -> None:
        controls = {
            stage: {label: _button(container, label) for label in labels}
            for stage, labels, container in groups
        }
        # Take all boxes before any hit check scrolls an individual button into view.
        boxes = {
            label: control.bounding_box(timeout=3_000)
            for stage_controls in controls.values()
            for label, control in stage_controls.items()
        }
        if width == 390:
            group_name = "+".join(controls)
            overlaps = action_overlaps[group_name] = []
            for (first_label, first), (second_label, second) in combinations(boxes.items(), 2):
                if (
                    first
                    and second
                    and max(first["x"], second["x"])
                    < min(first["x"] + first["width"], second["x"] + second["width"])
                    and max(first["y"], second["y"])
                    < min(first["y"] + first["height"], second["y"] + second["height"])
                ):
                    overlaps.append((first_label, second_label))
            if overlaps:
                geometry_issues.append(f"Overlapping actions in {group_name}: {overlaps}")

        for stage, stage_controls in controls.items():
            measurements[stage] = {label: boxes[label] for label in stage_controls}
            for label, control in stage_controls.items():
                try:
                    control.click(trial=True, timeout=3_000)
                except PlaywrightTimeoutError:
                    geometry_issues.append(f"{label} is unreachable in {stage}")
                if width != 390:
                    continue
                box = boxes[label]
                if not box or min(box["width"], box["height"]) < 44:
                    geometry_issues.append(
                        f"{label} hit target in {stage} is smaller than 44×44: {box}"
                    )
                hits = _edge_hits(control)
                edge_hits.setdefault(stage, {})[label] = hits
                if not all(hits.values()):
                    geometry_issues.append(f"{label} edge hits failed in {stage}: {hits}")
        record_geometry()

    measure_actions(("collapsedActions", ("Approve", "Reject", _OPEN), card))
    toggle.click()
    target_text = f"Guidance for {target}"
    editor = card.get_by_role("region", name=target_text, exact=True)
    reason = editor.get_by_role("textbox", name="Why are you rejecting this?")
    next_step = editor.get_by_role("textbox", name="What should the session do next?")
    preview = editor.locator("pre")
    expect(reason).to_be_focused()
    opening_focus = _focus_geometry(reason)
    measurements["openingReasonFocus"] = opening_focus
    reason.fill(_REASON)
    long_next_step = f"{_NEXT_STEP} " + "verifyresult" * 8
    next_step.fill(long_next_step)
    assert preview.text_content() == f"Reason: {_REASON}\nNext step: {long_next_step}"
    identity_geometry = _text_geometry(editor.get_by_text(target_text, exact=True))
    preview_geometry = _text_geometry(preview)
    measurements["identity"] = identity_geometry
    measurements["longPreview"] = preview_geometry
    next_step.fill(_NEXT_STEP)
    assert preview.text_content() == _PREVIEW
    expect(editor.get_by_text(f"{len(_PREVIEW)} / 500 characters", exact=True)).to_be_visible()
    measurements["documentFits"] = page.evaluate(
        "document.documentElement.scrollWidth <= innerWidth"
    )
    editor.scroll_into_view_if_needed()
    reason.focus()
    screenshot_focus = _focus_geometry(reason)
    measurements["screenshotReasonFocus"] = screenshot_focus
    # Capture only the fixture-backed page, with the same focused field just measured.
    page.screenshot(path=str(prefix.with_suffix(".open.png")))
    record_geometry()

    next_step.press("Control+Enter")
    expect(editor).to_be_visible()
    next_step.press("Escape")
    expect(editor).to_have_count(0)
    expect(toggle).to_be_focused()
    assert resolutions == [] and status_checks == [] and chat.event_posts == []
    toggle.click()
    expect(reason).to_be_focused()
    assert preview.text_content() == _PREVIEW
    if width == 390:
        # Model the shorter visible area without depending on an OS keyboard.
        page.set_viewport_size({"width": width, "height": 460})
    action_viewport_height = page.evaluate("visualViewport.height")
    measurements["actionViewportHeight"] = action_viewport_height
    if width == 390 and action_viewport_height > 460:
        geometry_issues.append(
            f"Visual viewport did not shrink to 460px: {action_viewport_height}"
        )
    measure_actions(
        ("openOriginalActions", ("Approve", "Reject", _OPEN), card),
        ("openEditorActions", (_CONFIRM, "Close editor"), editor),
    )
    page.set_viewport_size({"width": width, "height": height})

    with page.expect_response(
        lambda response: urlsplit(response.url).path == f"{binding}/resolve"
    ) as posted:
        _button(editor, _CONFIRM).click()
    assert posted.value.status == 202
    assert resolutions == [
        {
            "action": "decline",
            "content": {
                "decline_reason": _REASON,
                "next_step": _NEXT_STEP,
                "decline_guidance_version": 2,
                "request_fingerprint": _FINGERPRINT,
            },
        }
    ]
    assert status_checks == []
    if surface == "chat":
        expect(_button(card, _CHECK)).to_be_visible()
    chat.update_session(pending_elicitations=[], pending_elicitations_count=0)
    chat.emit(
        {
            "event": "response.elicitation_resolved",
            "data": {"elicitation_id": _ELICITATION, "action": "decline"},
        }
    )
    if surface == "chat":
        expect(card).to_have_attribute("data-state", "responded")
        expect(card.get_by_text("Rejected", exact=True)).to_be_visible()
        terminal = (
            ("blocked", "The original turn failed.")
            if width == 390
            else ("continued", "The session continued after receiving your guidance.")
        )
        states = [
            ("pending", "Guidance is awaiting delivery."),
            ("acknowledged", "Guidance was delivered. Continuation is unconfirmed."),
            terminal,
        ]
        for count, (outcome, label) in enumerate(states, start=1):
            _button(card, _CHECK).click()
            expect(card.get_by_text(label, exact=True)).to_be_visible()
            assert status_checks == [{"request_fingerprint": [_FINGERPRINT]}] * count
        settled = card
    else:
        expect(page.get_by_test_id("inbox-item")).to_have_count(0)
        page.reload()
        settled = page.get_by_test_id("inbox-suggestion")
        _button(settled, "System · For your information: Approval declined").click()
        expect(settled.get_by_text(_ACKNOWLEDGED, exact=True)).to_be_visible()
        expect(settled.get_by_role("link", name="Check session", exact=True)).to_have_attribute(
            "href", f"/c/{_CHILD}"
        )

    settled.scroll_into_view_if_needed()
    page.screenshot(path=str(prefix.with_suffix(".settled.png")))
    if surface == "inbox":
        read_blind()
        _button(settled, "System · For your information: Approval declined").click()
        expect(settled.get_by_text(_BLIND, exact=True)).to_be_visible()
        expect(settled.get_by_text(_ACKNOWLEDGED, exact=True)).to_have_count(0)
        expect(settled.get_by_role("link")).to_have_count(0)
        assert notices[-1] == _BLIND
        assert status_checks == []
    else:
        measure_actions(("settledActions", (_CHECK,), card))
        outcome = "unavailable"
        _button(card, _CHECK).click()
        expect(card.get_by_text("Guidance status is unavailable.", exact=True)).to_be_visible()
        expect(_button(card, _CHECK)).to_have_count(0)
        assert status_checks == [{"request_fingerprint": [_FINGERPRINT]}] * 4
        if width == 390:
            _prove_ambiguous_recovery(page, chat)

    record_geometry()
    assert len(resolutions) == 1 and chat.event_posts == []
    assert errors == []
    assert not contract.violations
    assert measurements["documentFits"]
    for focus in (opening_focus, screenshot_focus):
        assert focus["focusVisible"] and focus["withinVisualViewport"], focus
        assert focus["intersectionRatio"] >= 0.99 and focus["centerReceivesPointer"], focus
    for geometry, minimum_lines in (
        (identity_geometry, 2 if width == 390 else 1),
        (preview_geometry, 3 if width == 390 else 2),
    ):
        assert geometry["horizontalFit"] and geometry["verticalFit"], geometry
        assert geometry["lineCount"] >= minimum_lines, geometry
    assert not geometry_issues, "\n".join(geometry_issues)
