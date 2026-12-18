"""Browser contract: rotated continuous-chat shell actions target the live successor."""

from __future__ import annotations

import json
import re
import time
from contextlib import ExitStack, contextmanager
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, Request, Route, WebSocketRoute, expect

from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from tests.browser_ui.chat.session_contract import (
    chat_session_handle,
    list_payload,
    message_item,
)
from tests.browser_ui.conftest import BrowserContract


def _agent_payload(agent_id: str, terminals: list[str]) -> dict[str, object]:
    return {
        "id": agent_id,
        "object": "agent",
        "name": agent_id,
        "description": "Browser-contract chat agent",
        "harness": "openai-agents",
        "mcp_servers": [],
        "policies": [],
        "terminals": terminals,
    }


def _segment_row(session_id: str, *, edge_committed_at: int | None) -> dict[str, object]:
    return {
        "id": session_id,
        "created_at": 1_704_067_200,
        "updated_at": 1_704_067_200,
        "pinned": False,
        "edge_committed_at": edge_committed_at,
        "tier": "hot",
        "handover": None,
    }


@pytest.mark.parametrize(
    "workspace_sidebar_v2", [False, True], ids=["classic-rail", "tabs-sidebar"]
)
def test_rotated_continuous_chat_shell_command_targets_successor(
    page: Page,
    browser_contract: BrowserContract,
    workspace_sidebar_v2: bool,
) -> None:
    with ExitStack() as stack:
        pred = stack.enter_context(
            contextmanager(chat_session_handle)(
                page,
                browser_contract,
                session_id="pred-session",
            )
        )
        succ = stack.enter_context(
            contextmanager(chat_session_handle)(
                page,
                browser_contract,
                session_id="succ-session",
            )
        )

        pred.agent_id = "pred-agent"
        succ.agent_id = "succ-agent"
        pred.update_session(
            permission_level=LEVEL_READ,
            host_id="host-pred",
            runner_online=False,
            host_online=False,
        )
        succ.update_session(
            permission_level=LEVEL_OWNER,
            host_id="host-succ",
            runner_online=False,
            host_online=False,
        )
        pred.set_health(runner_online=False, host_online=False)
        succ.set_health(runner_online=True, host_online=True)
        pred.set_items(
            [
                message_item(
                    "pred-msg-1",
                    "assistant",
                    "Run on predecessor:\n\n```zsh\necho from-predecessor\n```",
                    response_id="pred-resp-1",
                )
            ]
        )
        succ.set_items(
            [
                message_item(
                    "succ-msg-1",
                    "assistant",
                    "Run on successor:\n\n```zsh\necho hello-successor\n```",
                    response_id="succ-resp-1",
                )
            ]
        )

        pred_agent = _agent_payload(pred.agent_id, ["bash"])
        succ_agent = _agent_payload(succ.agent_id, ["zsh"])

        browser_contract.json(
            "/v1/info",
            {
                "accounts_enabled": False,
                "single_user": True,
                "login_url": None,
                "needs_setup": False,
                "databricks_features": False,
                "managed_sandboxes_enabled": False,
                "sandbox_provider": None,
                "sandbox_providers": [],
                "sandbox_provider_capabilities": {},
                "enabled_connections": [],
                "sharing_mode": "off",
                "public_sharing_enabled": False,
                "server_version": "browser-chat-contract",
                "smart_routing_enabled": False,
                "smart_routing_sources": {"external": False, "oss": False},
                "features": {"workspace_sidebar_v2": workspace_sidebar_v2},
                "harness_install_enabled": False,
                "installable_harnesses": [],
                "dictation_available": False,
                "branding": {
                    "app_name": None,
                    "heading": None,
                    "logos": {"main": None, "loading": None, "favicon": None},
                    "powered_by": True,
                },
            },
        )
        browser_contract.json("/v1/agents", lambda _req: list_payload([pred_agent, succ_agent]))
        browser_contract.json(f"/v1/sessions/{pred.session_id}/agent", pred_agent)
        browser_contract.json(f"/v1/sessions/{succ.session_id}/agent", succ_agent)
        browser_contract.json(
            "/v1/sessions",
            lambda _req: list_payload([pred.session_snapshot(), succ.session_snapshot()]),
        )
        browser_contract.json(
            re.compile(
                rf"^{re.escape(browser_contract.base_url)}/v1/hosts/[^/]+/worktrees(?:\?.*)?$"
            ),
            list_payload([]),
        )
        health_urls: list[str] = []

        def handle_health(req: Request) -> dict[str, object]:
            health_urls.append(req.url)
            sessions: dict[str, object] = {}
            if pred.session_id in req.url or "session_ids=" not in req.url:
                sessions[pred.session_id] = {"runner_online": False, "host_online": False}
            if succ.session_id in req.url:
                sessions[succ.session_id] = {"runner_online": True, "host_online": True}
            return {"sessions": sessions}

        browser_contract.json(
            re.compile(rf"^{re.escape(browser_contract.base_url)}/health(?:\?.*)?$"),
            handle_health,
        )

        rotated = False

        def handle_newer_lineage(_req: object) -> dict[str, object]:
            segments = (
                [
                    _segment_row(succ.session_id, edge_committed_at=1_704_067_300),
                    _segment_row(pred.session_id, edge_committed_at=None),
                ]
                if rotated
                else [_segment_row(pred.session_id, edge_committed_at=None)]
            )
            return {
                "segments": segments,
                "older_cursor": None,
                "newer_cursor": None,
                "older_boundary": None,
                "boundary": None,
            }

        browser_contract.json(
            re.compile(
                rf"^{re.escape(browser_contract.base_url)}/v1/sessions/{re.escape(pred.session_id)}/lineage\?direction=newer$"
            ),
            handle_newer_lineage,
        )
        browser_contract.json(
            re.compile(
                rf"^{re.escape(browser_contract.base_url)}/v1/sessions/[^/?]+/lineage\?direction=older.*$"
            ),
            {
                "segments": [],
                "older_cursor": None,
                "newer_cursor": None,
                "older_boundary": None,
                "boundary": None,
            },
        )

        pred_terminal_posts: list[dict[str, object]] = []
        succ_terminal_posts: list[dict[str, object]] = []
        succ_terminals: list[dict[str, object]] = []
        pred_ws_attaches: list[str] = []
        succ_ws_attaches: list[str] = []
        succ_ws_inputs: list[bytes] = []

        def handle_pred_terminals(route: Route) -> None:
            if route.request.method == "POST":
                pred_terminal_posts.append(route.request.post_data_json or {})
                route.fulfill(
                    status=400, json={"error": {"message": "unexpected predecessor POST"}}
                )
                return
            if route.request.method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(list_payload([])),
                )
                return
            route.fallback()

        def handle_succ_terminals(route: Route) -> None:
            if route.request.method == "POST":
                payload = route.request.post_data_json or {}
                succ_terminal_posts.append(payload)
                term_name = payload.get("terminal", "zsh")
                session_key = payload.get("session_key", "u-rot1")
                resource: dict[str, object] = {
                    "id": "terminal_zsh_u-rot1",
                    "object": "session.resource",
                    "type": "terminal",
                    "session_id": succ.session_id,
                    "name": f"{term_name}:{session_key}",
                    "metadata": {
                        "terminal_name": term_name,
                        "session_key": session_key,
                        "running": True,
                    },
                }
                succ_terminals.append(resource)
                route.fulfill(
                    status=201, content_type="application/json", body=json.dumps(resource)
                )
                return
            if route.request.method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(list_payload(succ_terminals)),
                )
                return
            route.fallback()

        browser_contract.route(
            re.compile(
                rf"^{re.escape(browser_contract.base_url)}/v1/sessions/{re.escape(pred.session_id)}/resources/terminals(?:\?.*)?$"
            ),
            handle_pred_terminals,
        )
        browser_contract.route(
            re.compile(
                rf"^{re.escape(browser_contract.base_url)}/v1/sessions/{re.escape(succ.session_id)}/resources/terminals(?:\?.*)?$"
            ),
            handle_succ_terminals,
        )

        def attach_pred(socket: WebSocketRoute) -> None:
            pred_ws_attaches.append(socket.url)
            socket.send(b"$ ")

        def attach_succ(socket: WebSocketRoute) -> None:
            succ_ws_attaches.append(socket.url)

            def on_msg(message: str | bytes) -> None:
                if isinstance(message, bytes):
                    succ_ws_inputs.append(message)

            socket.on_message(on_msg)
            socket.send(b"\x1b[?2004h$ ")

        browser_contract.websocket(
            f"**/v1/sessions/{pred.session_id}/resources/terminals/*/attach*",
            attach_pred,
        )
        browser_contract.websocket(
            f"**/v1/sessions/{succ.session_id}/resources/terminals/terminal_zsh_u-rot1/attach*",
            attach_succ,
        )

        page.set_viewport_size({"width": 1280, "height": 800})
        page.goto(pred.url)
        expect(page.get_by_text("echo from-predecessor")).to_be_visible(timeout=20_000)
        pred.wait_for_stream()

        # Before rotation, predecessor is read-only/offline so shell launch stays hidden.
        expect(page.get_by_role("button", name="Open in a new shell", exact=True)).to_have_count(0)

        # Rotate continuous chat from pred -> succ while keeping URL on /c/pred-session.
        rotated = True
        pred.emit(
            {
                "event": "session.superseded",
                "data": {
                    "conversation_id": pred.session_id,
                    "target_conversation_id": succ.session_id,
                    "reason": "clear",
                },
            }
        )

        expect(page.get_by_text("echo hello-successor")).to_be_visible(timeout=20_000)
        assert urlparse(page.url).path == f"/c/{pred.session_id}"

        succ_block = page.locator(".chat-code-block").filter(has_text="echo hello-successor")
        open_shell_btn = succ_block.get_by_role("button", name="Open in a new shell", exact=True)
        expect(open_shell_btn).to_be_visible(timeout=10_000)
        expect(open_shell_btn).to_be_enabled()
        open_shell_btn.click()

        terminal = page.get_by_test_id("terminal-view").filter(visible=True)
        expect(terminal).to_have_attribute("data-state", "connected", timeout=10_000)

        expected_cmd = b"echo hello-successor"
        deadline = time.monotonic() + 10
        while expected_cmd not in b"".join(succ_ws_inputs) and time.monotonic() < deadline:
            page.wait_for_timeout(20)

        assert expected_cmd in b"".join(succ_ws_inputs)
        assert pred_terminal_posts == []
        assert pred_ws_attaches == []
        assert len(succ_terminal_posts) == 1
        assert succ_terminal_posts[0].get("terminal") == "zsh"
        assert any(succ.session_id in url for url in health_urls)
        assert len(succ_ws_attaches) == 1
        assert urlparse(page.url).path == f"/c/{pred.session_id}"

        # Code-block send action also targets the live successor, not the URL predecessor.
        succ_block.get_by_role("button", name="Send as message", exact=True).click()
        deadline = time.monotonic() + 10
        while not succ.event_posts and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert pred.event_posts == []
        assert len(succ.event_posts) == 1
        assert succ.event_posts[0]["body"]["data"]["content"] == [
            {"type": "input_text", "text": "echo hello-successor"}
        ]
