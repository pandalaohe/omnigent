"""Tests for the retired Antigravity native guard hook and ARES signatures."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native import guard
from omnigent.permission_tiers import load_rules


def _payload(name: str, args: dict[str, object]) -> dict[str, object]:
    return {"toolCall": {"name": name, "args": args}}


@pytest.mark.parametrize(
    "name,args",
    [
        ("run_command", {"CommandLine": "echo safe"}),
        ("run_command", {"CommandLine": "git status"}),
        ("read_file", {"Path": "a.py"}),
        ("write_file", {"Path": "a.py", "Content": "x"}),
        ("unknown_tool", {}),
    ],
)
def test_retired_guard_main_allows_without_regating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name, args
) -> None:
    """AG uses its own permission settings; the retired guard hook always emits {}."""
    tier = tmp_path / "permission_tier"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_payload(name, args))))
    assert guard.main(["--tier-file", str(tier)]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_retired_guard_subprocess_allows_even_with_missing_state(tmp_path: Path) -> None:
    """Subprocess invocation returns {} and exits 0 with no state or relay files."""
    tier = tmp_path / "missing_tier"
    result = subprocess.run(
        [sys.executable, "-I", str(Path(guard.__file__)), "--tier-file", str(tier)],
        input=json.dumps(_payload("run_command", {"CommandLine": "echo safe"})),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {}


def test_all_signature_patterns_and_own_cases() -> None:
    signatures = load_rules().signatures["signatures"]
    assert len(signatures) == 214
    for signature in signatures:
        pattern = re.compile(
            signature["pattern"], re.IGNORECASE if signature["ignore_case"] else 0
        )
        for text in signature.get("test_cases", {}).get("positive", []):
            assert pattern.search(text), (signature["id"], text)
        for text in signature.get("test_cases", {}).get("negative", []):
            assert not pattern.search(text), (signature["id"], text)
