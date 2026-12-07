"""The saved Codex auto-review policy reaches the app-server, not the remote TUI."""

from __future__ import annotations

import pytest

from omnigent.harnesses.codex_native import app_server
from omnigent.harnesses.codex_native.app_server import codex_auto_review_overrides
from omnigent.harnesses.codex_native.launch_args import without_codex_auto_review_args
from omnigent.official_permission_rules import codex_auto_review_override

_POLICY = 'Allow pushes to "our" fork.\nNever touch prod-db ✓'
_OVERRIDE = codex_auto_review_override({"auto_review_policy": _POLICY})
assert _OVERRIDE is not None


def test_app_server_receives_the_last_policy_assignment() -> None:
    args = ["-c", 'auto_review.policy="old"', "-m", "gpt-test", "-c", _OVERRIDE]
    assert codex_auto_review_overrides(args) == [_OVERRIDE]
    assert (
        codex_auto_review_overrides(["-c", 'auto_review.policy="old"', "-c", "auto_review={}"])
        == []
    )
    assert codex_auto_review_overrides(["-c", 'model="x"']) == []


@pytest.mark.parametrize(
    "args",
    [
        ("-c", _OVERRIDE),
        (f"--config={_OVERRIDE}",),
        (f"-c{_OVERRIDE}",),
    ],
)
def test_resume_and_start_params_carry_the_policy(args: tuple[str, ...]) -> None:
    params = app_server._codex_resume_permission_params(args)
    assert params["config"] == {"auto_review.policy": _POLICY}
    # The policy is not a permission stance: the default reviewer still applies.
    assert params["approvalsReviewer"] == "auto_review"


@pytest.mark.parametrize("thread_id", [None, "thread-test"])
def test_remote_tui_argv_omits_the_policy(thread_id: str | None) -> None:
    """The TUI does not run reviews, and a long policy would overflow tmux's command cap."""
    args = app_server.build_codex_remote_args(
        codex_args=("-c", _OVERRIDE, "-c", 'model_reasoning_effort="high"'),
        thread_id=thread_id,
        remote_url="ws://127.0.0.1:9876",
        config_overrides=(_OVERRIDE, 'model="gpt-test"'),
        codex_cli_version=(0, 172, 0),
    )
    assert not any("auto_review.policy" in arg for arg in args)
    assert 'model="gpt-test"' in args


def test_strip_keeps_other_config_and_the_prompt_tail() -> None:
    assert without_codex_auto_review_args(
        ["-c", _OVERRIDE, "-c", 'model="x"', "--", "-c", "auto_review.policy=literal prompt"]
    ) == ["-c", 'model="x"', "--", "-c", "auto_review.policy=literal prompt"]
