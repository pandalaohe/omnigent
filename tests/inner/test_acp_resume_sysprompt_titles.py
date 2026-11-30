"""Tests for ACP warm resume, native system prompt append, auto titles, and fork preambles."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import (
    ExecutorConfig,
    SessionAutoTitle,
    TextChunk,
    TurnComplete,
)
from omnigent.inner.pi_executor import _build_pi_prompt
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.routes._sessions.helpers import _apply_auto_session_title
from omnigent.server.schemas import (
    CreateResponseRequest,
    SessionAcpSessionIdEvent,
    SessionAutoTitleEvent,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

# Recorded agy acp 1.5.20 initialize capability shape.
_AGY_1520_INIT_RESULT: dict[str, Any] = {
    "protocolVersion": 1,
    "agentCapabilities": {
        "loadSession": True,
        "load_session": True,
        "promptCapabilities": {
            "image": True,
            "audio": False,
            "embeddedContext": True,
        },
        "sessionCapabilities": {
            "resume": {},
            "close": {},
            "load": {},
            "list": {},
            "additionalDirectories": {},
        },
        "session_capabilities": {
            "resume": {},
            "close": {},
            "load": {},
            "list": {},
            "additionalDirectories": {},
        },
        "auth": {"logout": {}},
        "_meta": {
            "antigravity": {
                "tier": True,
                "systemPrompt": {"append": True},
            }
        },
    },
    "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.20"},
}


def _write_fake_acp_agent(
    tmp_path: Path,
    *,
    init_result: dict[str, Any],
    log_file: Path | None = None,
    handlers: str,
) -> str:
    script = tmp_path / "fake_acp_agent.py"
    log_path = str(log_file) if log_file is not None else ""
    body = f"""
import json, sys

INIT = {init_result!r}
LOG = {log_path!r}

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def notify(sid, update):
    params = {{"sessionId": sid, "update": update}}
    send({{"jsonrpc": "2.0", "method": "session/update", "params": params}})

def chunk(kind, text):
    return {{"sessionUpdate": kind, "content": {{"type": "text", "text": text}}}}

for line in sys.stdin:
    req = json.loads(line)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(req) + "\\n")
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        send({{"jsonrpc": "2.0", "id": rid, "result": INIT}})
{handlers}
"""
    script.write_text(body, encoding="utf-8")
    return f"{sys.executable} {script}"


@pytest.mark.asyncio
async def test_warm_resume_prefers_session_resume_over_load(tmp_path: Path) -> None:
    """When both resume and load are advertised, session/resume runs with no cold replay."""
    log_file = tmp_path / "rpc_log.jsonl"
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        log_file=log_file,
        handlers="""
    elif method == "session/resume":
        sid = req["params"]["sessionId"]
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        sid = req["params"]["sessionId"]
        notify(sid, chunk("agent_message_chunk", "Resumed OK"))
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": method}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[
                    {"role": "user", "content": "Remember code 42"},
                    {"role": "assistant", "content": "Remembered 42."},
                    {"role": "user", "content": "What is the code?"},
                ],
                tools=[],
                system_prompt="Follow workspace rules.",
                config=ExecutorConfig(extra={"acp_session_id": "20e04c3e-prev-session"}),
            )
        ]
        bound_session_id = ex.acp_session_id
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == ["initialize", "session/resume", "session/prompt"]
    resume_params = requests[1]["params"]
    assert resume_params["sessionId"] == "20e04c3e-prev-session"
    assert resume_params["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "Follow workspace rules."}}
    }
    prompt_text = requests[2]["params"]["prompt"][0]["text"]
    assert prompt_text == "What is the code?"
    assert "Conversation so far:" not in prompt_text
    assert "Follow workspace rules." not in prompt_text
    assert bound_session_id == "20e04c3e-prev-session"
    assert any(isinstance(ev, TextChunk) and ev.text == "Resumed OK" for ev in events)
    assert any(isinstance(ev, TurnComplete) for ev in events)


@pytest.mark.asyncio
async def test_warm_resume_falls_back_to_session_load_with_replay_suppression(
    tmp_path: Path,
) -> None:
    """When session/resume fails, session/load runs and suppresses replayed history frames."""
    log_file = tmp_path / "rpc_log.jsonl"
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        log_file=log_file,
        handlers="""
    elif method == "session/resume":
        msg = "Failed to read session; retry, or load it with session/load"
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": msg}})
    elif method == "session/load":
        sid = req["params"]["sessionId"]
        notify(sid, chunk("agent_thought_chunk", "OLD THOUGHT"))
        notify(sid, chunk("agent_message_chunk", "OLD REPLY"))
        notify(
            sid,
            {"sessionUpdate": "tool_call", "toolCallId": "old_call_1", "title": "old_tool"},
        )
        notify(
            sid,
            {"sessionUpdate": "session_info_update", "title": "Stale Replayed Title"},
        )
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        sid = req["params"]["sessionId"]
        notify(sid, chunk("agent_message_chunk", "FRESH REPLY"))
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[
                    {"role": "user", "content": "Old question"},
                    {"role": "assistant", "content": "OLD REPLY"},
                    {"role": "user", "content": "New question"},
                ],
                tools=[],
                system_prompt="Rules.",
                config=ExecutorConfig(extra={"acp_session_id": "20e04c3e-load-sid"}),
            )
        ]
        bound_session_id = ex.acp_session_id
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == [
        "initialize",
        "session/resume",
        "session/load",
        "session/prompt",
    ]
    assert requests[3]["params"]["prompt"][0]["text"] == "New question"
    texts = [ev.text for ev in events if isinstance(ev, TextChunk)]
    assert texts == ["FRESH REPLY"]
    assert not any(isinstance(ev, SessionAutoTitle) for ev in events)
    assert bound_session_id == "20e04c3e-load-sid"


@pytest.mark.asyncio
async def test_warm_resume_cold_fallback_when_resume_and_load_fail(tmp_path: Path) -> None:
    """When resume and load both fail, session/new runs with cold history replay."""
    log_file = tmp_path / "rpc_log.jsonl"
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        log_file=log_file,
        handlers="""
    elif method in ("session/resume", "session/load"):
        err = {"code": -32002, "message": "Session not found"}
        send({"jsonrpc": "2.0", "id": rid, "error": err})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "20e04c3e-fresh-sid"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[
                    {"role": "user", "content": "Earlier turn"},
                    {"role": "assistant", "content": "Earlier answer"},
                    {"role": "user", "content": "Continue please"},
                ],
                tools=[],
                system_prompt="System rules.",
                config=ExecutorConfig(extra={"acp_session_id": "20e04c3e-gone-sid"}),
            )
        ]
        bound_session_id = ex.acp_session_id
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == [
        "initialize",
        "session/resume",
        "session/load",
        "session/new",
        "session/prompt",
    ]
    assert requests[3]["params"]["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "System rules."}}
    }
    prompt_text = requests[4]["params"]["prompt"][0]["text"]
    assert "Conversation so far:" in prompt_text
    assert "user: Earlier turn" in prompt_text
    assert "assistant: Earlier answer" in prompt_text
    assert "user: Continue please" in prompt_text
    assert "System rules." not in prompt_text
    assert bound_session_id == "20e04c3e-fresh-sid"
    assert any(isinstance(ev, TurnComplete) for ev in events)


@pytest.mark.asyncio
async def test_system_prompt_falls_back_to_first_user_prefix_when_not_advertised(
    tmp_path: Path,
) -> None:
    """Generic ACP agents without _meta.antigravity.systemPrompt.append keep FIRST_USER_PREFIX."""
    log_file = tmp_path / "rpc_log.jsonl"
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result={
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": False}},
        },
        log_file=log_file,
        handlers="""
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "generic-sid-1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="Generic ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        _ = [
            ev
            async for ev in ex.run_turn(
                messages=[{"role": "user", "content": "Hello"}],
                tools=[],
                system_prompt="Prefix instructions.",
            )
        ]
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert "_meta" not in requests[1]["params"]
    assert requests[2]["params"]["prompt"][0]["text"] == "Prefix instructions.\n\nHello"


@pytest.mark.asyncio
async def test_session_info_update_title_emits_deduped_auto_title(tmp_path: Path) -> None:
    """Recorded agy 1.5.20 session_info_update frame emits SessionAutoTitle once per change."""
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        handlers="""
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "20e04c3e-title-sid"}})
    elif method == "session/prompt":
        sid = req["params"]["sessionId"]
        notify(sid, {"sessionUpdate": "session_info_update", "title": "Reply OK Command"})
        notify(sid, {"sessionUpdate": "session_info_update", "title": "Reply  OK  Command"})
        notify(sid, {"sessionUpdate": "session_info_update", "title": "Bad\\nMultiline"})
        notify(
            sid,
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OK"}},
        )
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[{"role": "user", "content": "reply OK"}],
                tools=[],
                system_prompt="",
            )
        ]
    finally:
        await ex.close()

    titles = [ev.title for ev in events if isinstance(ev, SessionAutoTitle)]
    assert titles == ["Reply OK Command"]


@pytest.mark.asyncio
async def test_executor_adapter_translates_acp_session_id_and_auto_title() -> None:
    """ExecutorAdapter passes acp_session_id into extra and translates both new events."""
    seen_extra: dict[str, Any] = {}

    class _FakeExecutor:
        def replays_tool_history(self) -> bool:
            return False

        def preserves_message_content_blocks(self) -> bool:
            return False

        def preserves_empty_initiating_message(self) -> bool:
            return True

        def handles_tools_internally(self) -> bool:
            return True

        acp_session_id: str | None = None

        async def close(self) -> None:
            return None

        async def finish_peer_messages(self, session_key: str) -> None:
            del session_key

        async def run_turn(
            self,
            messages: list[Any],
            tools: list[Any],
            system_prompt: str,
            config: ExecutorConfig | None = None,
        ):
            del messages, tools, system_prompt
            if config is not None:
                seen_extra.update(config.extra)
            self.acp_session_id = "acp-sid-99"
            yield SessionAutoTitle(title="Reply OK Command")
            yield TextChunk(text="OK")
            yield TurnComplete(response="OK")

    adapter = ExecutorAdapter(executor_factory=lambda: _FakeExecutor())  # type: ignore[arg-type]
    queue: asyncio.Queue[Any] = asyncio.Queue()
    ctx = TurnContext("resp_1", queue, asyncio.Event(), session_id="conv_1")

    # Verify non-progress invariant directly on TurnContext.emit.
    ctx.emit(SessionAcpSessionIdEvent(conversation_id="conv_1", acp_session_id="acp-sid-0"))
    ctx.emit(SessionAutoTitleEvent(conversation_id="conv_1", title="Draft Title"))
    assert ctx._has_progress is False
    while not queue.empty():
        queue.get_nowait()

    request = CreateResponseRequest(
        model="ag-acp",
        input=[{"type": "message", "role": "user", "content": "reply OK"}],
        acp_session_id="acp-sid-prior",
    )
    await adapter.run_turn(request, ctx)

    assert seen_extra["acp_session_id"] == "acp-sid-prior"
    emitted: list[Any] = []
    while not queue.empty():
        emitted.append(queue.get_nowait())
    assert any(
        isinstance(ev, SessionAcpSessionIdEvent) and ev.acp_session_id == "acp-sid-99"
        for ev in emitted
    )
    assert any(
        isinstance(ev, SessionAutoTitleEvent) and ev.title == "Reply OK Command" for ev in emitted
    )


@pytest.mark.asyncio
async def test_apply_auto_session_title_guards_user_and_parent_titles(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-title adopts only untitled or seed-titled top-level sessions."""
    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers.session_stream.publish",
        lambda sid, payload: published.append((sid, payload)),
    )
    store = SqlAlchemyConversationStore(db_uri)

    # 1. Untitled top-level session -> adopted.
    untitled = store.create_conversation(kind="default", title=None)
    ok, title, reason = await _apply_auto_session_title(untitled.id, "Reply OK Command", store)
    assert (ok, title, reason) == (True, "Reply OK Command", None)
    assert store.get_conversation(untitled.id).title == "Reply OK Command"
    assert published[-1][0] == untitled.id
    assert published[-1][1]["type"] == "session.title"
    assert published[-1][1]["title"] == "Reply OK Command"

    # 2. Seed-titled top-level session -> adopted.
    seeded = store.create_conversation(kind="default", title="reply OK")
    store.append(
        seeded.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_seed_1",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "reply OK"}]
                ),
            )
        ],
    )
    ok, title, reason = await _apply_auto_session_title(seeded.id, "Reply OK Command", store)
    assert (ok, title, reason) == (True, "Reply OK Command", None)
    assert store.get_conversation(seeded.id).title == "Reply OK Command"

    # 3. User-supplied title (does not match deterministic seed) -> preserved.
    custom = store.create_conversation(kind="default", title="My Custom Chat")
    store.append(
        custom.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_custom_1",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "reply OK"}]
                ),
            )
        ],
    )
    ok, title, reason = await _apply_auto_session_title(custom.id, "Reply OK Command", store)
    assert (ok, title, reason) == (False, None, "title_changed")
    assert store.get_conversation(custom.id).title == "My Custom Chat"

    # 4. Child session (has parent_conversation_id) -> never overwritten.
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=seeded.id,
        title="worker:audit",
    )
    ok, title, reason = await _apply_auto_session_title(child.id, "Reply OK Command", store)
    assert (ok, title, reason) == (False, None, "not_top_level")
    assert store.get_conversation(child.id).title == "worker:audit"

    # 5. Session with automatic-title opt-out label -> never overwritten.
    from omnigent.sdk_permission_modes import AUTO_TITLE_DISABLED_LABEL_KEY

    opted_out = store.create_conversation(
        kind="default",
        title=None,
        labels={AUTO_TITLE_DISABLED_LABEL_KEY: "1"},
    )
    ok, title, reason = await _apply_auto_session_title(opted_out.id, "Reply OK Command", store)
    assert (ok, title, reason) == (False, None, "auto_title_disabled")
    assert store.get_conversation(opted_out.id).title is None


def test_pi_fork_preamble_carries_prior_history_and_preserves_images() -> None:
    """Pi first-turn preamble carries prior history for text, assistant-only, and image turns."""
    text_prompt = _build_pi_prompt(
        [
            {"role": "user", "content": "Secret token is 42"},
            {"role": "assistant", "content": "Got it."},
            {"role": "user", "content": "Repeat the secret"},
        ],
        is_first_turn=True,
    )
    assert isinstance(text_prompt, str)
    assert "Conversation so far:" in text_prompt
    assert "user: Secret token is 42" in text_prompt
    assert "assistant: Got it." in text_prompt
    assert text_prompt.endswith("user: Repeat the secret")

    assistant_only = _build_pi_prompt(
        [
            {"role": "assistant", "content": "Handover summary from source"},
            {"role": "user", "content": "Proceed"},
        ],
        is_first_turn=True,
    )
    assert isinstance(assistant_only, str)
    assert "assistant: Handover summary from source" in assistant_only
    assert assistant_only.endswith("user: Proceed")

    multimodal = _build_pi_prompt(
        [
            {"role": "user", "content": "Earlier"},
            {"role": "assistant", "content": "Noted"},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect screenshot"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                ],
            },
        ],
        is_first_turn=True,
    )
    assert isinstance(multimodal, list)
    assert "Conversation so far:" in multimodal[0]["text"]
    assert any(block.get("type") == "input_image" for block in multimodal)


@pytest.mark.asyncio
async def test_acp_fork_preamble_with_native_system_prompt(tmp_path: Path) -> None:
    """A forked ag-acp session (no resume id) sends native _meta prompt and fork preamble."""
    log_file = tmp_path / "rpc_log.jsonl"
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        log_file=log_file,
        handlers="""
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "20e04c3e-fork-sid"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        _ = [
            ev
            async for ev in ex.run_turn(
                messages=[
                    {"role": "user", "content": "Source turn 1"},
                    {"role": "assistant", "content": "Source reply 1"},
                    {"role": "user", "content": "Fork follow-up"},
                ],
                tools=[],
                system_prompt="Appended native rules.",
            )
        ]
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == ["initialize", "session/new", "session/prompt"]
    assert requests[1]["params"]["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "Appended native rules."}}
    }
    prompt_text = requests[2]["params"]["prompt"][0]["text"]
    assert "Conversation so far:" in prompt_text
    assert "user: Source turn 1" in prompt_text
    assert "assistant: Source reply 1" in prompt_text
    assert "user: Fork follow-up" in prompt_text
    assert "Appended native rules." not in prompt_text


@pytest.mark.asyncio
async def test_warm_resume_timeout_falls_back_to_cold_session_new(tmp_path: Path) -> None:
    """A stalled session/resume times out within its bounded budget and falls back to new."""
    log_file = tmp_path / "rpc_log.jsonl"
    init_only_resume = {
        "protocolVersion": 1,
        "agentCapabilities": {
            "loadSession": False,
            "sessionCapabilities": {"resume": {}},
        },
    }
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=init_only_resume,
        log_file=log_file,
        handlers="""
    elif method == "session/resume":
        pass  # Simulate stalled reattach RPC without replying.
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "20e04c3e-after-timeout"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False, init_timeout_s=1.2),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[
                    {"role": "user", "content": "Prior turn"},
                    {"role": "assistant", "content": "Prior reply"},
                    {"role": "user", "content": "Current turn"},
                ],
                tools=[],
                system_prompt="Rules.",
                config=ExecutorConfig(extra={"acp_session_id": "20e04c3e-stalled-sid"}),
            )
        ]
        bound_session_id = ex.acp_session_id
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == [
        "initialize",
        "session/resume",
        "session/new",
        "session/prompt",
    ]
    assert bound_session_id == "20e04c3e-after-timeout"
    assert any(isinstance(ev, TurnComplete) for ev in events)


@pytest.mark.asyncio
async def test_acp_session_id_not_exposed_before_prompt_and_oversized_id_skipped() -> None:
    """Oversized vendor IDs (>256 chars) skip persistence instead of failing the turn."""

    class _OversizedIdExecutor:
        acp_session_id = "x" * 300

        def replays_tool_history(self) -> bool:
            return False

        def preserves_message_content_blocks(self) -> bool:
            return False

        def handles_tools_internally(self) -> bool:
            return True

        def preserves_empty_initiating_message(self) -> bool:
            return True

        def resumes_after_interrupt(self) -> bool:
            return False

        async def close(self) -> None:
            return None

        async def finish_peer_messages(self, session_key: str) -> None:
            del session_key

        async def run_turn(self, messages, tools, system_prompt, config=None):
            del messages, tools, system_prompt, config
            yield TextChunk(text="OK")
            yield TurnComplete(response="OK")

    adapter = ExecutorAdapter(executor_factory=lambda: _OversizedIdExecutor())  # type: ignore[arg-type]
    queue: asyncio.Queue[Any] = asyncio.Queue()
    ctx = TurnContext("resp_oversized", queue, asyncio.Event(), session_id="conv_oversized")
    request = CreateResponseRequest(
        model="ag-acp",
        input=[{"type": "message", "role": "user", "content": "hi"}],
    )
    await adapter.run_turn(request, ctx)
    emitted: list[Any] = []
    while not queue.empty():
        emitted.append(queue.get_nowait())
    assert not any(isinstance(ev, SessionAcpSessionIdEvent) for ev in emitted)


def test_store_fork_drops_acp_session_id_and_auto_title_disabled_labels(db_uri: str) -> None:
    """Store-level fork_conversation strips instance-scoped ACP resume and title-opt-out labels."""
    from omnigent.sdk_permission_modes import (
        ACP_SESSION_ID_LABEL_KEY,
        AUTO_TITLE_DISABLED_LABEL_KEY,
    )

    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(
        kind="default",
        title="Original",
        labels={
            ACP_SESSION_ID_LABEL_KEY: "20e04c3e-live-thread",
            AUTO_TITLE_DISABLED_LABEL_KEY: "1",
            "custom.keep": "yes",
        },
    )
    forked = store.fork_conversation(source.id)
    assert forked is not None
    assert ACP_SESSION_ID_LABEL_KEY not in forked.labels
    assert AUTO_TITLE_DISABLED_LABEL_KEY not in forked.labels
    assert forked.labels.get("custom.keep") == "yes"


@pytest.mark.asyncio
async def test_session_info_update_ignores_mismatched_session_id(tmp_path: Path) -> None:
    """Titles from another ACP sessionId are ignored and do not poison deduplication."""
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        handlers="""
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "20e04c3e-bound-sid"}})
    elif method == "session/prompt":
        sid = req["params"]["sessionId"]
        other = "20e04c3e-other-sid"
        notify(other, {"sessionUpdate": "session_info_update", "title": "Spoofed"})
        notify(other, {"sessionUpdate": "session_info_update", "title": "Real Title"})
        notify(sid, {"sessionUpdate": "session_info_update", "title": "Real Title"})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
            )
        ]
    finally:
        await ex.close()

    assert [ev.title for ev in events if isinstance(ev, SessionAutoTitle)] == ["Real Title"]


@pytest.mark.asyncio
async def test_fresh_session_id_not_retained_when_first_prompt_fails(tmp_path: Path) -> None:
    """A failed initial prompt never exposes or retains the unseeded fresh session ID."""
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=_AGY_1520_INIT_RESULT,
        handlers="""
    elif method == "session/new":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": "20e04c3e-unseeded",
                "modes": {"currentModeId": "default", "availableModes": [{"id": "default"}]},
            },
        })
    elif method == "session/prompt":
        err = {"code": -32000, "message": "transient error"}
        send({"jsonrpc": "2.0", "id": rid, "error": err})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    observed_ids: list[str | None] = []
    try:
        async for _ in ex.run_turn(
            messages=[{"role": "user", "content": "first"}],
            tools=[],
            system_prompt="Rules.",
        ):
            observed_ids.append(ex.acp_session_id)
        final_id = ex.acp_session_id
        retained_last_id = ex._last_session_id
    finally:
        await ex.close()

    assert all(sid is None for sid in observed_ids)
    assert final_id is None
    assert retained_last_id is None


@pytest.mark.asyncio
async def test_warm_resume_auth_retry_timeout_falls_back_to_cold_session_new(
    tmp_path: Path,
) -> None:
    """A stalled authenticated retry during session/resume falls back to session/new."""
    log_file = tmp_path / "rpc_log.jsonl"
    init_auth_resume = {
        "protocolVersion": 1,
        "agentCapabilities": {
            "loadSession": False,
            "sessionCapabilities": {"resume": {}},
        },
        "authMethods": [{"id": "cached_token"}],
        "_meta": {"defaultAuthMethodId": "cached_token"},
    }
    cmd = _write_fake_acp_agent(
        tmp_path,
        init_result=init_auth_resume,
        log_file=log_file,
        handlers="""
    elif method == "session/resume":
        if not globals().get("authed"):
            err = {"code": -32000, "message": "Authentication required"}
            send({"jsonrpc": "2.0", "id": rid, "error": err})
        # On retry after authenticate, stall to verify the reattach timeout covers auth + retry.
    elif method == "authenticate":
        globals()["authed"] = True
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/new":
        new_sid = "20e04c3e-new-after-auth-timeout"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": new_sid}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=cmd, name="AG ACP", omnigent_mcp=False, init_timeout_s=1.2),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                messages=[{"role": "user", "content": "Hello"}],
                tools=[],
                system_prompt="Rules.",
                config=ExecutorConfig(extra={"acp_session_id": "20e04c3e-stalled-auth-sid"}),
            )
        ]
        bound_session_id = ex.acp_session_id
    finally:
        await ex.close()

    requests = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["method"] for r in requests] == [
        "initialize",
        "session/resume",
        "authenticate",
        "session/resume",
        "session/new",
        "session/prompt",
    ]
    assert bound_session_id == "20e04c3e-new-after-auth-timeout"
    assert any(isinstance(ev, TurnComplete) for ev in events)
