"""Poll the admission commands configured for harness launchers.

A launcher placed in front of a harness CLI may admit a launch only while it
has capacity for the launch model (for example an account with quota left).
``harness.<id>.admission`` names a command that prints, as JSON on stdout::

    {"default": true, "models": {"gemini-": false, "claude-": true}}

``models`` maps model-id prefixes to whether a launch on a matching model would
be admitted now; ``default`` covers a launch with no model or an unmatched one.
The host relays the latest reports so session choice can pass over a link the
launcher would refuse. A failing or malformed command reports nothing.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from omnigent._platform import IS_WINDOWS, resolve_cli_binary
from omnigent._windows_launcher import merge_shim_env, windows_launch_spec
from omnigent.harness_startup_config import resolve_harness_admission_commands
from omnigent.host.frames import ADMISSION_MAX_HARNESSES, HarnessAdmission
from omnigent.inner._proc import run_isolated

_logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 10.0


def _probe(harness: str, command: tuple[str, ...]) -> HarnessAdmission | None:
    executable = resolve_cli_binary(command[0])
    if executable is None:
        _logger.debug("admission command for %s not found: %s", harness, command[0])
        return None
    try:
        argv, shim_env = windows_launch_spec(executable, is_windows=IS_WINDOWS)
        result = run_isolated(
            [*argv, *command[1:]],
            timeout=_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=merge_shim_env(None, shim_env),
        )
        if result.returncode != 0:
            _logger.debug("admission command for %s exited %d", harness, result.returncode)
            return None
        return HarnessAdmission.from_payload(json.loads(result.stdout))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        _logger.debug("admission command for %s gave no report", harness, exc_info=True)
        return None


def probe_harness_admission(cfg: Mapping[str, object]) -> dict[str, HarnessAdmission]:
    """Run every configured admission command once, side by side; call off the event loop.

    :param cfg: Effective config dict.
    :returns: Canonical harness id → its launcher's current admission, for the
        commands that answered with a valid report.
    """
    commands = sorted(resolve_harness_admission_commands(cfg).items())
    if len(commands) > ADMISSION_MAX_HARNESSES:
        _logger.warning(
            "only the first %d harness admission commands are polled", ADMISSION_MAX_HARNESSES
        )
        commands = commands[:ADMISSION_MAX_HARNESSES]
    if not commands:
        return {}
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        reports = pool.map(lambda item: _probe(*item), commands)
        return {
            harness: report
            for (harness, _), report in zip(commands, reports, strict=True)
            if report is not None
        }
