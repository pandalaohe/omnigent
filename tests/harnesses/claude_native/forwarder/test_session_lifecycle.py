"""Session lifecycle tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import queue
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_ID_LABEL_KEY,
    prepare_bridge_dir,
    read_active_session_id,
    read_claude_session_id,
    record_hook_event,
    write_active_session_id,
)
from omnigent.harnesses.claude_native.forwarder import (
    forward_claude_transcript_to_session,
)
from tests._helpers.polling import poll_until_async
from tests.harnesses.claude_native.forwarder._support import (
    _get_recorded_request,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [True, False, "bound", "unknown"])
async def test_clear_relay_follows_confirmed_terminal_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reject: bool | str
) -> None:
    from omnigent.harnesses.claude_native import bridge

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    directory = prepare_bridge_dir("conv_old", bridge_id="shared", workspace=tmp_path)
    relays = []
    archived = False
    during_binding = []
    bind_budgets = []
    notices = []

    def start(session_id: str) -> None:
        async def execute(name: str, arguments: dict[str, Any]) -> object:
            if session_id == "conv_new" and archived:
                return {"error": "No runner bound for session 'conv_new'"}
            return {"session_id": session_id}

        relays.append(
            bridge.start_tool_relay(
                bridge_dir=directory,
                tools=[{"name": "sys_session_get_info", "parameters": {}}],
                tool_executor=execute,
                loop=asyncio.get_running_loop(),
                session_id=session_id,
            )
        )

    async def call() -> str:
        result: Any = await asyncio.to_thread(
            bridge._call_relay_tool, directory, "sys_session_get_info", {}
        )
        return result["content"][0]["text"]

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal archived
        path = request.url.path
        if request.method == "GET" and path == "/v1/sessions/conv_old":
            return httpx.Response(
                200, json={"agent_id": "agent", "runner_id": "runner", "labels": {}}
            )
        if request.method == "GET" and path == "/v1/sessions/conv_new":
            if reject == "unknown":
                raise httpx.ReadTimeout("snapshot unavailable", request=request)
            return httpx.Response(
                200, json={"runner_id": "runner" if reject == "bound" else "", "archived": False}
            )
        if path.endswith("/events"):
            notices.append(json.loads(request.content))
            return httpx.Response(202, json={})
        if path.endswith("/successor"):
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and path.endswith("/conv_new"):
            body = json.loads(request.content)
            if body.get("archived"):
                archived = True
            elif body.get("runner_id"):
                bind_budgets.append(request.extensions["timeout"]["read"])
                start("conv_new")
                during_binding.append(json.loads(await call()))
                if reject:
                    raise httpx.ReadTimeout("binding reply lost", request=request)
        if request.method == "GET" and "/terminals/" in path:
            return httpx.Response(200 if "/conv_old/" in path else 404, json={})
        return httpx.Response(200, json={})

    start("conv_old")
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            if reject is True or reject == "unknown":
                with pytest.raises((httpx.ReadTimeout, RuntimeError)):
                    await forwarder._create_clear_replacement_session(
                        client=client, old_session_id="conv_old", bridge_dir=directory
                    )
            else:
                await forwarder._create_clear_replacement_session(
                    client=client, old_session_id="conv_old", bridge_dir=directory
                )
        assert archived is (reject is True)
        assert json.loads(await call()) == {
            "session_id": "conv_old" if reject is True or reject == "unknown" else "conv_new"
        }
        assert during_binding == [{"session_id": "conv_old"}]
        assert bind_budgets == [180.0]
    finally:
        for relay in reversed(relays):
            await asyncio.to_thread(relay.close)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_reply", [False, "transport", "proxy"])
@pytest.mark.parametrize("status_reads_first", [False, True])
@pytest.mark.parametrize("with_handover_note", [False, True])
async def test_clear_hook_rotates_active_session_without_reprocessing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost_reply: bool | str,
    status_reads_first: bool,
    with_handover_note: bool,
) -> None:
    """
    Claude ``/clear`` creates a fresh Omnigent session and consumes the hook.

    This exercises the rotation transaction directly: create the new
    session with the old title and project, bind the same runner,
    transfer the terminal, rewrite the active bridge session, clear the
    old runner binding, and keep the hook cursor past the clear record
    so the next poll does not fork again from the same hook line. A
    project the server reports as not found (deleted, or owned by another
    user) gets one unfiled retry and the same transaction.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    (bridge_dir / "transcript_forwarder.json").write_text("{}", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
        },
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock the Omnigent session-rotation endpoints.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "title": "续接状态检查",
                    "runner_id": "runner_one",
                    "project_id": "project_alpha",
                    "workspace": "/opt/work/claude-project",
                    "labels": {
                        "omnigent.ui": "terminal",
                        BRIDGE_ID_LABEL_KEY: "bridge_shared",
                        "omnigent.codex_native.permission_observation": "old observation",
                        "omnigent.archived_at": "123",
                        "omnigent.mcp_service.old": "1",
                        **({"omnigent.handover_item": "note_one"} if with_handover_note else {}),
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/successor":
            assert body is None
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            assert body in (
                {"runner_id": "runner_one"},
                {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}},
            )
            return httpx.Response(200, json={"id": "conv_new"})
        if request.method == "GET" and request.url.path.endswith(
            "/terminals/terminal_claude_main"
        ):
            status = 200 if "/conv_new/" in request.url.path else 404
            return httpx.Response(status, json={"id": "terminal_claude_main"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_new"}
            if lost_reply == "proxy":
                return httpx.Response(502, json={"error": {"message": "Runner reply lost"}})
            if lost_reply:
                raise httpx.ReadTimeout("transfer reply lost", request=request)
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {
                "runner_id": "",
                "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"},
            }
            return httpx.Response(200, json={"id": "conv_old"})
        if request.url.path == "/v1/sessions/conv_old/succession":
            assert body == {"target_session_id": "conv_new", "allow_empty": True}
            return httpx.Response(200, json={"status": "done"})
        if request.url.path == "/v1/sessions/conv_new/events":
            return httpx.Response(202, json={})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        if status_reads_first:
            # A clear can arrive after the rotation check but before status forwarding.
            hook_state = await forwarder._forward_available_status_events(
                client=client,
                session_id="conv_old",
                bridge_dir=bridge_dir,
                state=hook_state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=forwarder._ForwardDedupeState(),
                task_subjects={},
                task_statuses={},
                task_order=[],
            )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_new"
    assert not (bridge_dir / "transcript_forwarder.json").exists()
    assert (bridge_dir / "hook_forwarder.json").exists()
    notices = [
        body for method, path, body in calls if method == "POST" and path.endswith("/events")
    ]
    assert len(notices) == 1
    assert "sys_session_get_history" in str(notices[0]) and "conv_old" in str(notices[0])
    assert [
        call
        for call in calls
        if (call[0] != "GET" or call[1] == "/v1/sessions/conv_old")
        and not call[1].endswith("/events")
    ] == [
        ("GET", "/v1/sessions/conv_old", None),
        ("POST", "/v1/sessions/conv_old/successor", None),
        ("PATCH", "/v1/sessions/conv_new", {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}}),
        ("PATCH", "/v1/sessions/conv_new", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_new"},
        ),
        (
            "PATCH",
            "/v1/sessions/conv_old",
            {"runner_id": "", "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"}},
        ),
        (
            "POST",
            "/v1/sessions/conv_old/succession",
            {"target_session_id": "conv_new", "allow_empty": True},
        ),
    ]
    if lost_reply:
        assert [path for method, path, _body in calls if method == "GET"][1:] == [
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main",
            "/v1/sessions/conv_new/resources/terminals/terminal_claude_main",
        ]


@pytest.mark.asyncio
async def test_requested_handover_keeps_empty_succession_default(
    tmp_path: Path,
) -> None:
    """The empty-retirement request is confined to user /clear."""
    from omnigent.stores.conversation_store import ROTATE_REQUESTED_LABEL_KEY

    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    paths: list[str] = []
    notices: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v1/sessions/conv_new/events":
            notices.append(json.loads(request.content))
            return httpx.Response(202, json={})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {
                        BRIDGE_ID_LABEL_KEY: "stale",
                        ROTATE_REQUESTED_LABEL_KEY: "0",
                    },
                },
            )
        if request.url.path == "/v1/sessions/conv_old/successor":
            assert not request.content
            return httpx.Response(201, json={"id": "conv_new"})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        assert (
            await forwarder._create_clear_replacement_session(
                client=client, old_session_id="conv_old", bridge_dir=bridge_dir
            )
            == "conv_new"
        )
    assert not any(path.endswith("/succession") for path in paths)
    assert len(notices) == 1
    text = notices[0]["data"]["content"][0]["text"]
    assert "Clear accepted" in text and "sys_session_get_history" in text and "conv_old" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("measured_resume_prefix", [False, True])
@pytest.mark.parametrize("transcript_delayed", [False, True])
@pytest.mark.parametrize("transfer_rejected", [False, True])
async def test_clear_after_resume_preserves_input_recorded_before_cursor_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured_resume_prefix: bool,
    transcript_delayed: bool,
    transfer_rejected: bool,
) -> None:
    """A fresh cleared transcript must not inherit its parent's skip-prefix policy."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    old_transcript = tmp_path / "old.jsonl"
    old_transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "old-input",
                "message": {"role": "user", "content": "old history"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    old_content = old_transcript.read_text(encoding="utf-8")
    parent_prefix = old_transcript.stat().st_size
    forwarder._write_forward_state(
        bridge_dir,
        forwarder.TranscriptForwardState(
            transcript_path=old_transcript,
            line_cursor=0,
            byte_offset=parent_prefix,
            cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(old_transcript, parent_prefix),
        ),
    )
    transcript = tmp_path / "new.jsonl"
    native_record = (
        json.dumps(
            {
                "type": "user",
                "uuid": "after-clear",
                "message": {"role": "user", "content": "new input"},
            }
        )
        + "\n"
    )
    if not transcript_delayed:
        transcript.write_text(native_record, encoding="utf-8")
    target_session = "conv_old" if transfer_rejected else "conv_new"
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "source": "clear", "transcript_path": str(transcript)},
    )
    mirrored: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "agent",
                    "runner_id": "runner",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/successor":
            return httpx.Response(201, json={"id": "conv_new"})
        if request.url.path.endswith("/transfer") and transfer_rejected:
            return httpx.Response(400, json={"detail": "terminal transfer rejected"})
        if (
            request.method == "POST"
            and request.url.path == f"/v1/sessions/{target_session}/events"
            and body["type"] == "external_conversation_item"
        ):
            mirrored.append(body)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://ap"
    ) as client:
        hooks = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client, session_id="conv_old", bridge_dir=bridge_dir, state=hooks
        )
        assert rotated_to == (None if transfer_rejected else "conv_new")
        assert read_active_session_id(bridge_dir) == target_session
        if transcript_delayed:
            transcript.write_text(native_record, encoding="utf-8")
        state = await forwarder._ensure_state_for_transcript(
            bridge_dir=bridge_dir,
            state=None,
            transcript_path=transcript,
            start_at_end=True,
            start_at_offset=parent_prefix if measured_resume_prefix else None,
            session_id=target_session,
        )
        assert state.byte_offset == 0
        for _ in range(2):
            state = await forwarder._forward_available_items(
                client=client,
                session_id=target_session,
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=forwarder._ForwardDedupeState(),
            )
    assert [event["data"]["source_id"] for event in mirrored] == ["after-clear:0:message"]
    assert transcript.read_text(encoding="utf-8") == native_record

    assert old_transcript.read_text(encoding="utf-8") == old_content


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_transport_error", [False, True])
async def test_clear_hook_rotation_survives_old_runner_clear_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_transport_error: bool,
) -> None:
    """
    Old runner-binding cleanup failure must not retry the fork.

    Once the terminal transfer succeeds and the bridge active session is
    updated, retrying the whole rotation would create duplicate fresh
    sessions from the same ``/clear`` hook. The stale old runner binding
    is cleanup only; the executor active-session guard prevents stale
    old-session writes from reaching tmux.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
        },
    )
    create_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock Omnigent rotation endpoints with a failing old-session cleanup.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        nonlocal create_count
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/successor":
            create_count += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            assert body in (
                {"runner_id": "runner_one"},
                {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}},
            )
            return httpx.Response(200, json={"id": "conv_new"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_new"}
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {
                "runner_id": "",
                "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"},
            }
            if cleanup_transport_error:
                raise httpx.ReadTimeout("cleanup reply lost", request=request)
            return httpx.Response(503, json={"error": {"message": "temporary failure"}})
        if request.url.path == "/v1/sessions/conv_old/succession":
            return httpx.Response(200, json={"status": "done"})
        if request.url.path == "/v1/sessions/conv_new/events":
            return httpx.Response(202, json={})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert create_count == 1
    assert read_active_session_id(bridge_dir) == "conv_new"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_has_terminal", [False, True])
async def test_clear_hook_transfer_failure_does_not_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_has_terminal: bool,
) -> None:
    """
    A terminal-transfer failure during /clear must NOT spin into a session loop.

    Regression guard for the unbounded-session-creation bug: when the terminal
    transfer fails (e.g. 400 because the target already owns a terminal), the
    rotation must still consume the clear hook so the forwarder's next poll does
    not re-rotate and create another replacement session every tick.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "source": "clear"},
    )
    create_count = 0
    archived: list[str] = []
    closed: list[str] = []
    notices: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Mock rotation endpoints with a failing terminal transfer."""
        nonlocal create_count
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/events":
            notices.append(json.loads(request.content))
            return httpx.Response(202, json={})
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/successor":
            create_count += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            body = json.loads(request.content)
            if body.get("archived"):
                assert body == {
                    "archived": True,
                    "runner_id": "",
                    "labels": {BRIDGE_ID_LABEL_KEY: "conv_new-cleared"},
                }
                archived.append("conv_new")
            return httpx.Response(200, json={"id": "conv_new"})
        if request.method == "DELETE" and "/conv_new/" in request.url.path:
            closed.append("conv_new")
            return httpx.Response(200, json={"deleted": True})
        if request.method == "GET" and request.url.path.endswith(
            "/terminals/terminal_claude_main"
        ):
            if target_has_terminal:
                return httpx.Response(200, json={"id": "terminal_claude_main"})
            return httpx.Response(404, json={"error": {"message": "No terminal"}})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            # The failure that triggered the production loop.
            return httpx.Response(400, json={"error": {"message": "Terminal already exists"}})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        # The transfer 400 is swallowed: rotation reports no new session...
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        # ...and a second poll must NOT re-rotate (the clear hook was consumed).
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to is None
    assert rotated_again is None
    # Exactly one replacement-session create — not one per poll.
    assert create_count == 1
    assert archived == ["conv_new"]
    assert closed == (["conv_new"] if target_has_terminal else [])
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert len(notices) == 1
    assert notices[0]["type"] == "message"
    assert notices[0]["data"]["role"] == "user"
    text = notices[0]["data"]["content"][0]["text"]
    assert "Clear accepted" in text
    assert "continues here" in text
    assert "sys_session_get_history" in text
    assert "conv_old" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_error", "safe_reason"),
    [
        ({"code": "source_changed"}, "Source session changed."),
        (
            {"code": "conflict", "reason": "host_admission_busy"},
            "Another operation is using the host admission lease.",
        ),
        ({"code": "unknown"}, "Successor rejection reason unavailable."),
    ],
)
async def test_clear_successor_refusal_preserves_reason_and_handover_recovery(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    response_error: dict[str, str],
    safe_reason: str,
) -> None:
    directory = prepare_bridge_dir("conv_old", bridge_id="shared", workspace=tmp_path)
    record_hook_event(directory, {"hook_event_name": "SessionStart", "source": "clear"})
    notices = []
    synthetic = (
        "https://example.test/private?token=sample "
        "postgresql://user:sample@example.test/db Bearer sample-bearer-token"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agent",
                    "runner_id": "runner",
                    "labels": {"omnigent.handover_item": "note_one"},
                },
            )
        if request.url.path.endswith("/successor"):
            return httpx.Response(409, json={"error": {**response_error, "message": synthetic}})
        assert request.url.path == "/v1/sessions/conv_old/events"
        notices.append(json.loads(request.content))
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(2):
            state = await forwarder._ensure_hook_state(
                directory, start_at_end=False, session_id="conv_old"
            )
            assert (
                await forwarder._maybe_rotate_session_on_clear(
                    client=client, session_id="conv_old", bridge_dir=directory, state=state
                )
                is None
            )
    assert len(notices) == 1
    text = notices[0]["data"]["content"][0]["text"]
    assert "Clear accepted" in text
    assert "successor creation was refused" in text
    assert "HTTP 409" in text and safe_reason in text
    assert "sys_session_get_history" in text and "conv_old" in text
    assert "HTTP 409" in caplog.text and safe_reason in caplog.text
    for private_fragment in (
        "https://example.test/private",
        "postgresql://",
        "Bearer",
        "sample-bearer-token",
        synthetic,
    ):
        assert private_fragment not in text
        assert private_fragment not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("permanently_refused", [False, True])
async def test_clear_successor_conflict_retries_receipt_without_creating_another_successor(
    tmp_path: Path,
    permanently_refused: bool,
) -> None:
    directory = prepare_bridge_dir("conv_old", bridge_id="shared", workspace=tmp_path)
    record_hook_event(
        directory, {"hook_event_name": "SessionStart", "source": "clear", "session_id": "cleared"}
    )
    successor_calls = 0
    receipts = []
    notices = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal successor_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agent",
                    "archive_revision": 0,
                    "labels": {
                        "omnigent.rotate_requested": "0",
                        "omnigent.auto_rotation_state.attempt": "active",
                    },
                },
            )
        if request.url.path.endswith("/successor"):
            successor_calls += 1
            return httpx.Response(409, json={"error": {"code": "conflict"}})
        if request.url.path.endswith("/handover/injection"):
            assert request.url.path == "/v1/sessions/conv_old/handover/injection"
            receipts.append(json.loads(request.content))
            if permanently_refused:
                return httpx.Response(403)
            if len(receipts) == 1:
                raise httpx.ReadTimeout("reply lost")
            return httpx.Response(200, json={"status": "reconciled"})
        assert request.url.path == "/v1/sessions/conv_old/events"
        notices.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        state = forwarder.HookForwardState(event_cursor=0)
        if permanently_refused:
            assert (
                await forwarder._maybe_rotate_session_on_clear(
                    client=client, session_id="conv_old", bridge_dir=directory, state=state
                )
                is None
            )
        else:
            with pytest.raises(httpx.ReadTimeout):
                await forwarder._maybe_rotate_session_on_clear(
                    client=client, session_id="conv_old", bridge_dir=directory, state=state
                )
        for _ in range(2):
            state = forwarder._read_hook_state(directory)
            assert state is not None
            assert (
                await forwarder._maybe_rotate_session_on_clear(
                    client=client, session_id="conv_old", bridge_dir=directory, state=state
                )
                is None
            )
            record_hook_event(
                directory,
                {"hook_event_name": "SessionStart", "source": "clear", "session_id": "cleared"},
            )
    assert successor_calls == 1
    assert len(receipts) == (1 if permanently_refused else 2)
    assert all(receipt == receipts[0] for receipt in receipts)
    assert receipts[0]["attempt"] == "active" and receipts[0]["archive_revision"] == "0"
    assert int(receipts[0]["clear_observed_at"]) > 0
    assert len(notices) == 1
    assert ("fresh compaction count" in notices[0]["data"]["content"][0]["text"]) is (
        not permanently_refused
    )


@pytest.mark.asyncio
async def test_forwarder_keeps_clear_checkpoint_when_a_prior_hook_is_in_the_same_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = prepare_bridge_dir("conv_old", bridge_id="shared", workspace=tmp_path)
    transcript = tmp_path / "cleared.jsonl"
    transcript.touch()
    record_hook_event(
        directory, {"hook_event_name": "SessionStart", "source": "startup", "session_id": "old"}
    )
    record_hook_event(
        directory,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "session_id": "cleared",
            "transcript_path": str(transcript),
        },
    )
    successor_calls = []
    receipt_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_old" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agent",
                    "archive_revision": 0,
                    "labels": {"omnigent.rotate_requested": "0"},
                },
            )
        if request.url.path.endswith("/successor"):
            successor_calls.append(request.url.path)
            return httpx.Response(409, json={"error": {"reason": "host_admission_busy"}})
        if request.url.path.endswith("/handover/injection"):
            receipt_calls.append(request.url.path)
            if len(receipt_calls) == 1:
                record_hook_event(
                    directory,
                    {
                        "hook_event_name": "Stop",
                        "session_id": "cleared",
                        "transcript_path": str(transcript),
                    },
                )
            return httpx.Response(403)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        "omnigent.cli_auth.open_server_client",
        lambda base_url, **_: httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        ),
    )

    def after_stop() -> bool:
        state = forwarder._read_hook_state(directory)
        return state is not None and state.event_cursor >= 3

    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url="http://ap",
            headers={},
            session_id="conv_old",
            bridge_dir=directory,
            agent_name="claude",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        await poll_until_async(after_stop, timeout_s=5)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert len(successor_calls) == len(receipt_calls) == 1
    state = forwarder._read_hook_state(directory)
    assert state is not None and state.last_clear is not None and state.last_clear[0] == "cleared"


@pytest.mark.asyncio
@pytest.mark.parametrize("notice_fails", [False, True])
async def test_clear_uncertain_then_success_keeps_one_recovery_notice(
    tmp_path: Path, notice_fails: bool
) -> None:
    directory = prepare_bridge_dir("conv_old", bridge_id="shared", workspace=tmp_path)
    record_hook_event(directory, {"hook_event_name": "SessionStart", "source": "clear"})
    binds = 0
    creates = 0
    notices = []
    snapshot_failed = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal binds, creates, snapshot_failed
        path = request.url.path
        if request.method == "GET" and path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agent",
                    "runner_id": "runner",
                    "archive_revision": 0,
                    "labels": {
                        "omnigent.rotate_requested": "0",
                        "omnigent.auto_rotation_state.attempt": "attempt_one",
                    },
                },
            )
        if request.method == "POST" and path.endswith("/successor"):
            creates += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "GET" and path == "/v1/sessions/conv_new":
            if not snapshot_failed:
                snapshot_failed = True
                raise httpx.ReadTimeout("snapshot unavailable", request=request)
            return httpx.Response(
                200, json={"archived": False, "runner_id": "runner", "labels": {}}
            )
        if request.method == "PATCH":
            body = json.loads(request.content)
            assert not body.get("archived")
            if path.endswith("/conv_new") and body.get("runner_id"):
                binds += 1
                if binds == 1:
                    raise httpx.ReadTimeout("bind reply lost", request=request)
        if request.method == "GET" and "/terminals/" in path:
            return httpx.Response(200 if "/conv_old/" in path else 404, json={})
        if path.endswith("/events"):
            notices.append(json.loads(request.content))
            return httpx.Response(503 if notice_fails else 202, json={})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        state = await forwarder._ensure_hook_state(
            directory, start_at_end=False, session_id="conv_old"
        )
        with pytest.raises(RuntimeError, match="binding is unconfirmed"):
            await forwarder._maybe_rotate_session_on_clear(
                client=client, session_id="conv_old", bridge_dir=directory, state=state
            )
        state = await forwarder._ensure_hook_state(
            directory, start_at_end=False, session_id="conv_old"
        )
        assert (
            await forwarder._maybe_rotate_session_on_clear(
                client=client, session_id="conv_old", bridge_dir=directory, state=state
            )
            == "conv_new"
        )
    assert creates == 1 and binds == 2
    assert len(notices) == 1
    assert "sys_session_get_history" in str(notices[0]) and "conv_old" in str(notices[0])


@pytest.mark.asyncio
async def test_clear_retries_the_same_candidate_after_unavailable_ownership_probe(
    tmp_path: Path,
) -> None:
    """An uncertain transfer survives reload without creating another session."""
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    record_hook_event(bridge_dir, {"hook_event_name": "SessionStart", "source": "clear"})
    creates = 0
    transferred = False
    probe_unavailable = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal creates, transferred, probe_unavailable
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200, json={"agent_id": "ag_claude", "runner_id": "runner_one", "labels": {}}
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/successor":
            creates += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.url.path.endswith("/transfer"):
            transferred = True
            return httpx.Response(502, json={"error": {"message": "Reply lost"}})
        if request.method == "GET" and "/terminals/" in request.url.path:
            if probe_unavailable:
                probe_unavailable = False
                return httpx.Response(503, json={"error": {"message": "Probe unavailable"}})
            present = transferred if "/conv_new/" in request.url.path else not transferred
            return httpx.Response(200 if present else 404, json={})
        if request.method == "PATCH":
            assert not json.loads(request.content).get("archived")
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        state = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        with pytest.raises(httpx.HTTPStatusError):
            await forwarder._maybe_rotate_session_on_clear(
                client=client, session_id="conv_old", bridge_dir=bridge_dir, state=state
            )
        pending = forwarder._read_hook_state(bridge_dir)
        assert pending is not None and pending.pending_clear_new_id == "conv_new"
        forwarder.reset_transcript_forward_state(bridge_dir)
        reloaded = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        rotated = await forwarder._maybe_rotate_session_on_clear(
            client=client, session_id="conv_old", bridge_dir=bridge_dir, state=reloaded
        )
    assert rotated == "conv_new"
    assert creates == 1
    assert read_active_session_id(bridge_dir) == "conv_new"
    completed = forwarder._read_hook_state(bridge_dir)
    assert completed is not None and completed.pending_clear_new_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True])
async def test_clear_checkpoint_finishes_after_detach_reply_is_lost(
    tmp_path: Path,
    rejected: bool,
) -> None:
    """Accepted transfer and completed rejection survive the detach window."""
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    record_hook_event(bridge_dir, {"hook_event_name": "SessionStart", "source": "clear"})
    creates = 0
    detached = False
    retired = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal creates, detached, retired
        path = request.url.path
        if request.method == "GET" and path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "agent_id": "ag_claude",
                    "runner_id": "" if detached and not rejected else "runner_one",
                    "labels": {},
                },
            )
        if request.method == "GET" and path == "/v1/sessions/conv_new":
            return httpx.Response(
                200,
                json={
                    "archived": detached and rejected,
                    "labels": {
                        BRIDGE_ID_LABEL_KEY: "conv_new-cleared" if detached else "bridge_shared"
                    },
                },
            )
        if request.method == "POST" and path == "/v1/sessions/conv_old/successor":
            creates += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if path.endswith("/transfer"):
            return httpx.Response(400 if rejected else 200, json={})
        if request.method == "GET" and "/terminals/" in path:
            assert not detached, "Do not probe an intentionally unbound session"
            return httpx.Response(200, json={})
        if request.method == "PATCH":
            body = json.loads(request.content)
            if (not rejected and path.endswith("/conv_old")) or (
                rejected and body.get("archived")
            ):
                if not detached:
                    detached = True
                    if rejected:
                        raise httpx.ReadTimeout("archive reply lost", request=request)
                    raise asyncio.CancelledError()
        if path.endswith("/succession"):
            retired = True
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        state = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        expected = httpx.ReadTimeout if rejected else asyncio.CancelledError
        with pytest.raises(expected):
            await forwarder._maybe_rotate_session_on_clear(
                client=client, session_id="conv_old", bridge_dir=bridge_dir, state=state
            )
        reloaded = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        assert reloaded.pending_clear_transferred is not rejected
        result = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new" if not rejected else "conv_old",
            bridge_dir=bridge_dir,
            state=reloaded,
        )
    assert creates == 1
    assert result == (None if rejected else "conv_new")
    assert retired is not rejected
    completed = forwarder._read_hook_state(bridge_dir)
    assert completed is not None and completed.pending_clear_new_id is None


@pytest.mark.asyncio
async def test_post_clear_supersession_notifies_old_session() -> None:
    """
    A /clear rotation notifies the superseded (old) conversation.

    It POSTs, in order, (1) ``external_session_status: idle`` so the old
    chat's spinner stops once its terminal moves away, (2) a persisted
    assistant ``message`` item linking to the new conversation so a reload
    explains the clear, and (3) a transient ``external_session_superseded``
    redirect event so a live viewer auto-follows. All three are addressed
    to the OLD conversation.
    """
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each POST and return a benign success."""
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"queued": False, "item_id": "item_x"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
            agent_name="claude-native-ui",
        )

    assert len(calls) == 3
    # Every post is addressed to the OLD conversation.
    assert all(
        (method, path) == ("POST", "/v1/sessions/conv_old/events") for method, path, _ in calls
    )

    _, _, status_body = calls[0]
    assert status_body == {
        "type": "external_session_status",
        "data": {"status": "idle"},
    }

    _, _, notice_body = calls[1]
    assert notice_body is not None
    assert notice_body["type"] == "external_conversation_item"
    assert notice_body["data"]["item_type"] == "message"
    item_data = notice_body["data"]["item_data"]
    assert item_data["role"] == "assistant"
    assert item_data["agent"] == "claude-native-ui"
    notice_text = item_data["content"][0]["text"]
    assert "/clear" in notice_text
    assert "/c/conv_new" in notice_text

    _, _, event_body = calls[2]
    assert event_body == {
        "type": "external_session_superseded",
        "data": {"target_conversation_id": "conv_new"},
    }


@pytest.mark.asyncio
async def test_post_clear_supersession_skips_when_old_equals_new() -> None:
    """
    The notify is a no-op when the old and new ids collapse to one.

    A defensive guard: addressing the "you were cleared" banner + redirect
    at the live session id would dump them onto the active chat.
    """
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail loudly — no POST should happen."""
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_same",
            new_session_id="conv_same",
            agent_name="claude-native-ui",
        )

    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redirect_statuses", "redirect_posts"),
    [
        pytest.param([500, 500, 500], 3, id="server keeps failing"),
        pytest.param([500, 200], 2, id="server recovers"),
        pytest.param([404], 1, id="refused"),
        pytest.param([None], 1, id="unreachable"),
    ],
)
async def test_post_clear_supersession_swallows_post_failure(
    monkeypatch: pytest.MonkeyPatch, redirect_statuses: list[int | None], redirect_posts: int
) -> None:
    """
    A failed notice/redirect POST is swallowed, not raised.

    The rotation has already completed and reset forwarder state by the
    time this runs, so a notification error must not break the poll loop.
    A server error is retried a few times; a refusal is not,
    nor is a server that can't be reached, which would stall the poll loop.
    """
    monkeypatch.setattr("omnigent.native._native_supersession._REDIRECT_RETRY_SECONDS", 0)
    redirects: list[int | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the status and notice POSTs; answer the redirect as scripted."""
        if json.loads(request.content)["type"] != "external_session_superseded":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        status = redirect_statuses[len(redirects)]
        redirects.append(status)
        if status is None:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(status, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        # Must not raise despite the failed POSTs.
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
            agent_name="claude-native-ui",
        )

    assert len(redirects) == redirect_posts


@pytest.mark.asyncio
async def test_post_session_succession_posts_old_and_new_ids() -> None:
    """
    Succession is one POST to the old session naming the replacement target.

    The server acts on the old id, so the loop must not substitute the
    already-rotated-to session for it. The shared 180 s timeout is the
    helper's own: the forwarder's shared client timeout is far too short for
    a phased move.
    """
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    timeouts: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the succession POST and return a done receipt."""
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={"status": "done"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder.post_session_succession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
        )

    assert calls == [
        ("POST", "/v1/sessions/conv_old/succession", {"target_session_id": "conv_new"})
    ]
    assert 179.0 < timeouts[0]["read"] <= 180.0


@pytest.mark.asyncio
async def test_post_session_succession_skips_when_old_equals_new() -> None:
    """
    Succession is a no-op when old and new ids collapse to one.

    Posting to the live session would create a bogus self-succession receipt.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail loudly — no POST should happen."""
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder.post_session_succession(
            client,
            old_session_id="conv_same",
            new_session_id="conv_same",
        )


@pytest.mark.asyncio
async def test_post_session_succession_retries_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 5xx is transient: the helper retries and succeeds on a later attempt.

    The server keeps one receipt per (old, new) pair, so re-POSTing after a
    server-side failure cannot double-move the children.
    """
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the first two attempts, then accept."""
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"status": "done"})

    monkeypatch.setattr(
        "omnigent.native._native_post_delivery._SUCCESSION_RETRY_DELAYS_S",
        (0.0, 0.0),
    )
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder.post_session_succession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
        )

    assert attempts == 3


@pytest.mark.asyncio
async def test_post_session_succession_does_not_retry_4xx(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A 4xx refusal (e.g. a 409 title clash) is permanent: exactly one attempt.

    Retrying a refusal cannot change its outcome, and the rotation must not
    stall waiting on one. The refusal is still logged.
    """
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the succession."""
        nonlocal attempts
        attempts += 1
        return httpx.Response(409, json={"error": {"message": "child title clash"}})

    transport = httpx.MockTransport(handler)
    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
            await forwarder.post_session_succession(
                client,
                old_session_id="conv_old",
                new_session_id="conv_new",
            )

    assert attempts == 1
    assert any(
        "session succession" in record.getMessage() and "409" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_post_session_succession_swallows_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A transport error on every attempt is logged and swallowed, not raised.

    The rotation has already happened by the time this runs, so an
    unreachable server must never break the poll loop.
    """
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the connection on every attempt."""
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(
        "omnigent.native._native_post_delivery._SUCCESSION_RETRY_DELAYS_S",
        (0.0, 0.0),
    )
    transport = httpx.MockTransport(handler)
    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
            await forwarder.post_session_succession(
                client,
                old_session_id="conv_old",
                new_session_id="conv_new",
            )

    assert attempts == 3
    assert any("session succession" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_clear_hook_consumes_hook_rotated_session_without_duplicate_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forwarder does not fork again when the SessionStart hook already did.

    The synchronous hook rotates before printing Claude's welcome URL.
    It annotates the hook record so the background forwarder only
    advances its durable cursor and resets transcript state.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_new")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "omnigent_clear_rotated_to": "conv_new",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another replacement session.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_new"
    assert (bridge_dir / "hook_forwarder.json").exists()


@pytest.mark.asyncio
async def test_fork_hook_creates_omnigent_fork_and_consumes_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Claude ``/fork`` creates an Omnigent fork and consumes the hook.

    This exercises the branch/fork transaction directly: fork the AP
    session, bind the same runner, transfer the terminal, rewrite the
    active bridge session, clear the old runner binding, and advance
    the hook cursor so the same hook line is not processed again.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    (bridge_dir / "transcript_forwarder.json").write_text("{}", encoding="utf-8")
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "attachment",
                "timestamp": "2026-05-27T22:53:13.245Z",
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.time.time", lambda: 1779922393.245
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "session_id": "claude_fork",
            "transcript_path": str(transcript_path),
            "omnigent_previous_claude_session_id": "claude_old",
            "omnigent_claude_session_was_seen": False,
        },
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock the Omnigent fork-rotation endpoints.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {
                        "omnigent.ui": "terminal",
                        BRIDGE_ID_LABEL_KEY: "bridge_shared",
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/fork":
            assert body == {}
            return httpx.Response(201, json={"id": "conv_fork"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_fork":
            assert body in (
                {"runner_id": "runner_one"},
                {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}},
            )
            return httpx.Response(200, json={"id": "conv_fork"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_fork"}
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {"runner_id": ""}
            return httpx.Response(200, json={"id": "conv_old"})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_fork"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_fork"
    transcript_state = json.loads(
        (bridge_dir / "transcript_forwarder.json").read_text(encoding="utf-8")
    )
    assert transcript_state["transcript_path"] == str(transcript_path)
    assert transcript_state["byte_offset"] == transcript_path.stat().st_size
    assert (bridge_dir / "hook_forwarder.json").exists()
    assert calls == [
        ("GET", "/v1/sessions/conv_old", None),
        ("POST", "/v1/sessions/conv_old/fork", {}),
        ("PATCH", "/v1/sessions/conv_fork", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_fork"},
        ),
        ("PATCH", "/v1/sessions/conv_old", {"runner_id": ""}),
    ]


@pytest.mark.asyncio
async def test_fork_hook_consumes_hook_rotated_session_without_duplicate_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forwarder does not fork again when the SessionStart hook already did.

    The synchronous hook annotates the branch record with the forked AP
    session id. The background forwarder only advances its durable
    cursor and seeds transcript state past Claude's copied fork
    history.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_fork")
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": "already copied"},
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "transcript_path": str(transcript_path),
            "omnigent_fork_detected": True,
            "omnigent_fork_rotated_to": "conv_fork",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another fork.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_fork"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_fork"
    transcript_state = json.loads(
        (bridge_dir / "transcript_forwarder.json").read_text(encoding="utf-8")
    )
    assert transcript_state["transcript_path"] == str(transcript_path)
    assert transcript_state["byte_offset"] == transcript_path.stat().st_size
    assert (bridge_dir / "hook_forwarder.json").exists()


@pytest.mark.asyncio
async def test_resume_seen_claude_fork_does_not_create_second_omnigent_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Resuming an already-seen Claude branch does not create another Omnigent fork.

    Claude branch transcripts retain ``forkedFrom`` metadata forever.
    This test fails if the forwarder treats that historical marker
    alone as a fresh `/fork` command after the hook recorded that the
    incoming Claude session had already been seen.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "attachment",
                "timestamp": "2026-05-27T22:53:13.245Z",
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "session_id": "claude_fork",
            "transcript_path": str(transcript_path),
            "omnigent_previous_claude_session_id": "claude_old",
            "omnigent_claude_session_was_seen": True,
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another Omnigent fork.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )

    assert rotated_to is None
    assert read_active_session_id(bridge_dir) == "conv_old"


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_after_hook_event(
    tmp_path: Path,
) -> None:
    """
    Forwarder PATCHes the Omnigent conversation with Claude's session id.

    After the bridge records a hook event carrying ``session_id``
    (every hook from Claude does), the forwarder's first loop pass
    PATCHes ``/v1/sessions/{id}`` with the captured value as
    ``external_session_id``, right after the owner-binding patch that
    precedes it. This is the mirror PR 2's resume flow depends on —
    without it, cold-resume has no way to recover the claude-side
    session that the bridge captured locally.
    """
    bridge_dir = tmp_path / "bridge"
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "a1b2c3d4-1234-5678-9abc-def012345678",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        binding_patch = await _get_recorded_request(server, method="PATCH")
        patch_request = await _get_recorded_request(server, method="PATCH")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # The owner binding is written first; both target this session, so a
    # bug that PATCHed e.g. the agent record would show up here.
    assert binding_patch["path"].split("?")[0] == "/v1/sessions/conv_abc"
    assert json.loads(
        binding_patch["body"]["labels"]["omnigent.claude_native.confirmed_session"]
    ) == {
        "omnigent_session_id": "conv_abc",
        "claude_session_id": "a1b2c3d4-1234-5678-9abc-def012345678",
    }
    assert patch_request["path"].split("?")[0] == "/v1/sessions/conv_abc"
    # Body asserts the captured Claude id flowed through unchanged.
    # If the bridge state read returned the wrong key or the
    # request body construction dropped the field, the assertion
    # against the literal uuid catches it.
    assert patch_request["body"] == {
        "external_session_id": "a1b2c3d4-1234-5678-9abc-def012345678",
    }


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_at_most_once(
    tmp_path: Path,
) -> None:
    """
    The mirror PATCH is one-shot per forwarder process.

    The forwarder loop polls every ``poll_interval_s``. Without the
    in-process latch the bridge state file still says
    ``claude_session_id=...`` on every tick, so the loop would
    PATCH on every iteration — hammering the server and racing the
    store's overwrite-protection on every poll. This test pumps the
    loop through multiple iterations (transcript posts) and asserts
    no second PATCH ever arrives.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    # Two assistant messages so the loop has work to do across at
    # least two ticks (the existing forwarder tests show this is
    # plenty for the loop to run multiple poll iterations).
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "first"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-2",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "second"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # ``StopFailure`` (not ``Stop``) so the hook still produces one status
    # POST — ``Stop`` no longer maps to a status (idle comes from PTY pane
    # activity). Its ``session_id`` is what the mirror PATCH latches onto;
    # the failed status is the third POST the loop-pump below consumes.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "claude-sid-once",
            "transcript_path": str(transcript_path),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_once",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # The owner binding goes first so it never lags the once-only external
        # id; the existing external-id mirror follows in the same poll.
        binding_patch = await _get_recorded_request(server, method="PATCH")
        raw_binding = binding_patch["body"]["labels"]["omnigent.claude_native.confirmed_session"]
        assert json.loads(raw_binding) == {
            "omnigent_session_id": "conv_once",
            "claude_session_id": "claude-sid-once",
        }
        first_patch = await _get_recorded_request(server, method="PATCH")
        assert first_patch["body"]["external_session_id"] == "claude-sid-once"
        # Pump several POST requests through the loop — proves the
        # loop ran multiple iterations after the first PATCH. The
        # bridge state still carries claude_session_id; the only
        # reason no second PATCH arrives is the in-process latch.
        for _ in range(3):
            await _get_recorded_request(server, method="POST")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # Drain whatever is left in the queue and assert no PATCH
    # snuck in. (queue.empty() with FIFO + post-cancel teardown
    # gives a consistent snapshot.)
    leftover_patches: list[dict[str, Any]] = []
    while not server.requests.empty():
        item = server.requests.get_nowait()
        if item.get("method") == "PATCH":
            leftover_patches.append(item)
    # If the latch broke, multiple PATCH requests would accumulate
    # across the ~3 iterations we forced. Asserting on the literal
    # list (not just length) gives a useful diff in failure output.
    assert leftover_patches == []


def _start_failing_patch_server(
    failures: int | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread, str, list[float]]:
    """
    Start a server that answers POSTs with 202 and PATCHes with 503.

    :param failures: How many PATCHes fail before the rest succeed with 200,
        or ``None`` to fail every PATCH.
    :returns: ``(server, thread, base_url, patch_times)``; ``patch_times``
        collects the monotonic arrival time of each PATCH.
    """
    patch_times: list[float] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _reply(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self._reply(202)

        def do_PATCH(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            if "external_session_id" not in body:
                self._reply(200)
                return
            patch_times.append(time.monotonic())
            failing = failures is None or len(patch_times) <= failures
            self._reply(503 if failing else 200)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, f"http://{host}:{port}", patch_times


@pytest.mark.asyncio
async def test_forwarder_backs_off_external_session_id_mirror_after_transient_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A transient mirror failure waits out a backoff instead of retrying every poll.

    The mirror PATCH runs inline before transcript forwarding, so retrying it
    on every poll while the server keeps failing (or timing out) would hold
    live output behind each attempt. The loop still retries after the backoff,
    because cold resume needs the value to land eventually.
    """
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_BASE_S", 0.3)
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_MAX_S", 0.3)
    bridge_dir = tmp_path / "bridge"
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-backoff",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url, patch_times = _start_failing_patch_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_backoff",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # ~1 s of 10 ms polls: every-poll retries would send dozens of PATCHes;
        # a 0.3 s backoff allows about four.
        await asyncio.sleep(1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert 2 <= len(patch_times) <= 5, patch_times
    gaps = [later - earlier for earlier, later in itertools.pairwise(patch_times)]
    assert min(gaps) >= 0.25, gaps


@pytest.mark.asyncio
async def test_forwarder_mirror_lands_once_the_server_recovers_then_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    After transient mirror failures, the PATCH lands once the server answers, then stops.

    Cold resume needs ``external_session_id`` on the row, so failures may delay
    the mirror but never give it up, and a landed mirror is never re-sent.
    """
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_BASE_S", 0.02, raising=False)
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_MAX_S", 0.05, raising=False)
    bridge_dir = tmp_path / "bridge"
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-recovers",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url, patch_times = _start_failing_patch_server(failures=2)
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_recovers",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        deadline = time.monotonic() + 10.0
        while len(patch_times) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert len(patch_times) == 3, patch_times
        # Latched: dozens of polls later, the landed mirror is not sent again.
        await asyncio.sleep(0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert len(patch_times) == 3, patch_times


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_captured_after_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Polls before Claude reports its session id do not delay the mirror.

    The backoff applies only to failed PATCHes; until the bridge captures an
    id there is no request to back off from, so the mirror lands on the first
    poll after the id appears.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "transcript_path": str(transcript_path)},
    )
    observed_empty_polls = asyncio.Event()
    empty_polls = 0
    mirror = forwarder._maybe_mirror_external_session_id

    async def observe_mirror(
        *, client: httpx.AsyncClient, session_id: str, bridge_dir: Path
    ) -> bool | None:
        nonlocal empty_polls
        outcome = await mirror(client=client, session_id=session_id, bridge_dir=bridge_dir)
        if outcome is None:
            empty_polls += 1
            if empty_polls >= 3:
                observed_empty_polls.set()
        return outcome

    monkeypatch.setattr(forwarder, "_maybe_mirror_external_session_id", observe_mirror)
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_late",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(observed_empty_polls.wait(), timeout=2.0)
        record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-sid-late",
                "transcript_path": str(transcript_path),
            },
        )
        binding_request = await _get_recorded_request(server, method="PATCH", timeout_s=1.0)
        assert "labels" in binding_request["body"]
        patch_request = await _get_recorded_request(server, method="PATCH", timeout_s=1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert patch_request["body"] == {"external_session_id": "claude-sid-late"}


@pytest.mark.asyncio
async def test_forwarder_updates_confirmed_binding_after_external_mirror_latches(
    tmp_path: Path,
) -> None:
    """A new confirmed Claude id updates its owner label after the one-shot external mirror."""
    bridge_dir = tmp_path / "bridge"
    first_transcript = tmp_path / "first.jsonl"
    first_transcript.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-a",
            "transcript_path": str(first_transcript),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_binding",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        first_binding = await _get_recorded_request(server, method="PATCH")
        assert json.loads(
            first_binding["body"]["labels"]["omnigent.claude_native.confirmed_session"]
        ) == {
            "omnigent_session_id": "conv_binding",
            "claude_session_id": "claude-sid-a",
        }
        external_patch = await _get_recorded_request(server, method="PATCH")
        assert external_patch["body"]["external_session_id"] == "claude-sid-a"

        second_transcript = tmp_path / "second.jsonl"
        second_transcript.write_text("", encoding="utf-8")
        record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "session_id": "claude-sid-b",
                "transcript_path": str(second_transcript),
            },
        )
        second_binding = await _get_recorded_request(server, method="PATCH")
        assert second_binding["body"].get("external_session_id") is None
        assert json.loads(
            second_binding["body"]["labels"]["omnigent.claude_native.confirmed_session"]
        ) == {
            "omnigent_session_id": "conv_binding",
            "claude_session_id": "claude-sid-b",
        }
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_id_when_owner_label_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed owner-label write must not hold back the once-only external id.

    Retention cleanup cancels the forwarder and deletes the bridge, so the
    server's external id is the only durable trace of the confirmed transcript
    left afterwards. Gating that mirror on the label write loses it.
    """
    bridge_dir = tmp_path / "bridge"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-b",
            "transcript_path": str(transcript),
        },
    )

    async def _failing_label_patch(*_args: Any, **_kwargs: Any) -> None:
        raise httpx.ConnectError("transient label write failure")

    monkeypatch.setattr(forwarder, "patch_confirmed_claude_session", _failing_label_patch)
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_survives",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        external_patch = await _get_recorded_request(server, method="PATCH")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert external_patch["body"] == {"external_session_id": "claude-sid-b"}
    # Retention cleanup deletes the bridge; what the mirror just wrote is what a
    # cold resume reads afterwards.
    shutil.rmtree(bridge_dir)
    assert read_claude_session_id(bridge_dir) is None


@pytest.mark.asyncio
async def test_forwarder_does_not_mirror_when_hook_payload_lacks_session_id(
    tmp_path: Path,
) -> None:
    """
    No PATCH when the bridge has not captured a Claude session id.

    If the hook payload arrives without ``session_id`` (or the
    first poll happens before any hook record exists), the bridge
    state file has no ``claude_session_id`` field and the forwarder
    has nothing to mirror. The PATCH must not fire — otherwise we'd
    send a null/empty external_session_id and the route would 400.
    """
    bridge_dir = tmp_path / "bridge"
    # Hook event WITHOUT session_id so bridge state's
    # ``claude_session_id`` stays unset. The transcript_path field
    # is still present so the rest of the loop has something to
    # poll.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    # Empty transcript file — the loop runs but produces no
    # transcript posts either.
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_nopatch",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    # Let the loop run a few poll cycles. We can't await a request
    # since none should arrive, so sleep just long enough for the
    # loop to have iterated several times — well above the
    # 10 ms poll interval, well below any reasonable test budget.
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.shutdown()
    server.server_close()
    thread.join(timeout=5.0)

    drained: list[dict[str, Any]] = []
    while not server.requests.empty():
        drained.append(server.requests.get_nowait())
    methods = [request["method"] for request in drained]
    # If the forwarder sent ANY PATCH despite missing
    # claude_session_id, the bridge-state-read short-circuit broke
    # — a regression that would route empty/null
    # external_session_id values to the server.
    assert "PATCH" not in methods, f"unexpected PATCH(es): {drained}"


@pytest.mark.asyncio
async def test_forwarder_starts_succession_before_clear_supersession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The /clear poll branch starts succession with the pre-rotation id first.

    A hook-rotated clear has already rewritten the bridge's active session id
    by the time the forwarder sees it, so the old id must come from the loop's
    ``session_id``, not the bridge. The move must also be posted before the
    supersession notice redirects old-session viewers to the replacement.
    """
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_new")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "omnigent_clear_rotated_to": "conv_new",
        },
    )

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_old",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        recorded = [await _get_recorded_request(server) for _ in range(4)]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert (recorded[0]["path"], recorded[0]["body"]) == (
        "/v1/sessions/conv_old/succession",
        {"target_session_id": "conv_new"},
    )
    # The three supersession events follow, and all address the old session.
    assert [request["path"] for request in recorded[1:]] == ["/v1/sessions/conv_old/events"] * 3


@pytest.mark.asyncio
async def test_forwarder_survives_succession_transport_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A succession POST that fails on every attempt does not break the loop.

    The rotation is already complete when the helper runs, so the
    supersession notice must still go out after the helper gives up.
    """
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_new")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "omnigent_clear_rotated_to": "conv_new",
        },
    )
    succession_attempts = 0
    events_finished = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the succession; accept the supersession events."""
        nonlocal succession_attempts
        if request.url.path == "/v1/sessions/conv_old/succession":
            succession_attempts += 1
            raise httpx.ConnectError("refused", request=request)
        if (
            request.url.path == "/v1/sessions/conv_old/events"
            and json.loads(request.content)["type"] == "external_session_superseded"
        ):
            events_finished.set()
        return httpx.Response(202, json={})

    @contextlib.asynccontextmanager
    async def open_mock_client(*_args: Any, **_kwargs: Any) -> Any:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            yield client

    monkeypatch.setattr(
        "omnigent.native._native_post_delivery._SUCCESSION_RETRY_DELAYS_S",
        (0.0, 0.0),
    )
    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_mock_client)
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url="http://ap",
            headers={},
            session_id="conv_old",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(events_finished.wait(), timeout=5.0)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert succession_attempts == 3


@pytest.mark.asyncio
async def test_forwarder_fork_rotation_posts_no_succession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A /fork rotation starts no succession: the forked-from session stays live.

    Only /clear hands children to a replacement; a fork keeps the old session
    running as the parent of the new branch.
    """
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    fork_rotations = 0

    async def fake_rotate_on_clear(**_kwargs: Any) -> None:
        return None

    async def fake_rotate_on_fork(**_kwargs: Any) -> str | None:
        nonlocal fork_rotations
        fork_rotations += 1
        return "conv_fork" if fork_rotations == 1 else None

    fork_branch_finished = asyncio.Event()

    async def fake_mirror_external_session_id(**_kwargs: Any) -> bool:
        fork_branch_finished.set()
        return True

    monkeypatch.setattr(forwarder, "_maybe_rotate_session_on_clear", fake_rotate_on_clear)
    monkeypatch.setattr(forwarder, "_maybe_rotate_session_on_fork", fake_rotate_on_fork)
    monkeypatch.setattr(
        forwarder, "_maybe_mirror_external_session_id", fake_mirror_external_session_id
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_old",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # The next poll after the fork branch proves the branch ran; any
        # succession POST would have been recorded before this point.
        await asyncio.wait_for(fork_branch_finished.wait(), timeout=5.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    drained: list[dict[str, Any]] = []
    while True:
        try:
            drained.append(server.requests.get_nowait())
        except queue.Empty:
            break
    assert not [request for request in drained if request["path"].endswith("/succession")]
