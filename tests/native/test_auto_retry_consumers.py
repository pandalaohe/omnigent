"""Exercise the native vendor entry points against the shared prompt-generation record."""

import io
import json

import pytest

from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native import hook as claude_hook
from omnigent.harnesses.claude_native.bridge import record_hook_event
from omnigent.harnesses.codex_native import hook as codex_hook
from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
from omnigent.native.auto_retry import get_snapshot, observe_turn


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_real_prompt_hooks_advance_the_generation_and_never_block(
    tmp_path, monkeypatch, capsys, harness
):
    if harness == "claude":
        monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
        monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
        tmp_path = claude_bridge.prepare_bridge_dir("child", workspace=tmp_path)
        record_hook_event(tmp_path, {"hook_event_name": "SessionStart", "session_id": "native"})
    else:
        write_bridge_state(
            tmp_path,
            CodexNativeBridgeState(
                session_id="child",
                thread_id="native",
                socket_path=str(tmp_path / "rpc.sock"),
                codex_home=str(tmp_path / "codex-home"),
            ),
        )

    def submit(text, turn):
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "native",
            "prompt": text,
            "turn_id": turn,
        }
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        entry = claude_hook.main if harness == "claude" else codex_hook.main
        args = ["--bridge-dir", str(tmp_path)]
        assert entry(args if harness == "claude" else ["evaluate-policy", *args]) == 0
        output = capsys.readouterr().out
        return json.loads(output) if output else {}

    for generation, prompt in enumerate(["retry", "please handle the replacement"], start=1):
        assert submit(prompt, f"turn-{generation}").get("decision") != "block"
        assert get_snapshot(tmp_path, "child").generation == generation
    if harness == "claude":
        records = [
            json.loads(line)["payload"]
            for line in (tmp_path / "hooks.jsonl").read_text().splitlines()
        ]
        prompts = [item for item in records if item.get("hook_event_name") == "UserPromptSubmit"]
        assert [item["native_generation"] for item in prompts] == [1, 2]
        assert all("auto_retry" not in item for item in prompts)
        assert len({item["terminal_identity"]["input_id"] for item in prompts}) == 2


def test_pending_record_isolated_from_foreign_codex_child_hook(tmp_path, monkeypatch):
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="child",
            thread_id="native",
            socket_path=str(tmp_path / "rpc.sock"),
            codex_home=str(tmp_path / "codex-home"),
        ),
    )
    before = observe_turn(tmp_path, "child", "failed-turn", idle=True)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "foreign",
        "agent_id": "agent",
        "prompt": "new work",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert codex_hook.main(["evaluate-policy", "--bridge-dir", str(tmp_path)]) == 0
    assert get_snapshot(tmp_path, "child") == before
