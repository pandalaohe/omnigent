"""A configured launcher admission command reports which launch models it admits now."""

import json
import sys

import pytest

from omnigent.harness_startup_config import resolve_harness_admission_commands
from omnigent.host import harness_admission
from omnigent.host.frames import (
    ADMISSION_MAX_HARNESSES,
    HarnessAdmission,
    HostHarnessAdmissionFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.harness_admission import probe_harness_admission

_REPORT = {"default": False, "models": {"gemini-": False, "claude-": True}}


def _python(code: str) -> dict[str, object]:
    return {"command": sys.executable, "args": ["-c", code]}


def test_admission_commands_come_from_each_harness_entry() -> None:
    cfg = {
        "harness": {
            "default": "codex",
            "ag-acp": {"command": "agy", "admission": {"command": "launcher", "args": ["now"]}},
            "codex": {"command": "codex"},
            "pi": {"admission": {"args": ["missing-command"]}},
        }
    }
    assert resolve_harness_admission_commands(cfg) == {"ag-acp": ("launcher", "now")}
    assert resolve_harness_admission_commands({}) == {}


def test_probe_keeps_only_valid_reports() -> None:
    cfg = {
        "harness": {
            "ag-acp": {"admission": _python(f"print({json.dumps(json.dumps(_REPORT))})")},
            "codex": {"admission": _python("import sys; sys.exit(3)")},
            "pi": {"admission": _python("print('not json')")},
            "goose": {"admission": {"command": "omnigent-test-missing-launcher"}},
        }
    }
    assert probe_harness_admission(cfg) == {"ag-acp": HarnessAdmission.from_payload(_REPORT)}


def test_probe_polls_no_more_harnesses_than_a_frame_carries(monkeypatch) -> None:
    commands = {f"harness-{index:02d}": ("launcher",) for index in range(20)}
    monkeypatch.setattr(
        harness_admission, "resolve_harness_admission_commands", lambda _: commands
    )
    monkeypatch.setattr(
        harness_admission, "_probe", lambda *_: HarnessAdmission.from_payload(_REPORT)
    )
    reports = probe_harness_admission({})
    assert sorted(reports) == sorted(commands)[:ADMISSION_MAX_HARNESSES]
    frame = HostHarnessAdmissionFrame(reports)
    assert decode_host_frame(encode_host_frame(frame)) == frame


@pytest.mark.parametrize(
    ("model", "admitted"),
    [
        ("gemini-3-pro", False),
        ("claude-opus", True),
        ("gpt-5", False),
        (None, False),
    ],
)
def test_longest_matching_prefix_decides(model: str | None, admitted: bool) -> None:
    admission = HarnessAdmission(default=False, models={"claude-": True, "gemini-": False})
    assert admission.admits(model) is admitted
    narrower = HarnessAdmission(default=True, models={"gemini-": True, "gemini-3-": False})
    assert narrower.admits("gemini-3-pro") is False
    assert narrower.admits("gemini-2") is True


def test_admission_frame_round_trips_and_rejects_malformed_reports() -> None:
    frame = HostHarnessAdmissionFrame({"ag-acp": HarnessAdmission.from_payload(_REPORT)})
    assert decode_host_frame(encode_host_frame(frame)) == frame
    assert decode_host_frame(encode_host_frame(HostHarnessAdmissionFrame({}))) == (
        HostHarnessAdmissionFrame({})
    )
    for report in ({"models": {}}, {"default": "yes"}, {"default": True, "models": {"": True}}):
        raw = json.dumps({"kind": "host.harness_admission", "admission": {"ag-acp": report}})
        with pytest.raises(ValueError):
            decode_host_frame(raw)
