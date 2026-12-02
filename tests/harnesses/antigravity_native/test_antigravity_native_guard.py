"""Tests for the neutral legacy Antigravity guard hook stub."""

from __future__ import annotations

import ast
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native import guard


def test_guard_stub_uses_stdlib_only() -> None:
    """The legacy hook stub must not import omnigent or third-party modules."""
    tree = ast.parse(Path(guard.__file__).read_text(encoding="utf-8"))
    allowed = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] in allowed
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module.split(".", 1)[0] in allowed


@pytest.mark.parametrize(
    ("hook_event", "extra_args"),
    [
        ("PreToolUse", []),
        ("PostToolUse", ["--finish"]),
    ],
)
def test_guard_stub_runs_legacy_hook_command_and_allows(
    tmp_path: Path, hook_event: str, extra_args: list[str]
) -> None:
    """Legacy PreToolUse/PostToolUse hook entries get {} and exit 0 under python -I."""
    del hook_event
    tier_file = tmp_path / "permission_tier"
    tier_file.write_text("ask\n", encoding="utf-8")
    command = shlex.join(
        [
            sys.executable,
            "-I",
            str(Path(guard.__file__).resolve()),
            "--tier-file",
            str(tier_file.absolute()),
        ]
    )
    if extra_args:
        command = f"{command} {shlex.join(extra_args)}"
    payload = {
        "conversationId": "conv_legacy",
        "stepIdx": 0,
        "toolCall": {"name": "run_command", "args": {"CommandLine": "echo safe"}},
    }
    result = subprocess.run(
        shlex.split(command),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {}
