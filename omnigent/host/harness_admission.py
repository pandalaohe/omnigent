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

from omnigent._platform import resolve_cli_binary
from omnigent.harness_startup_config import resolve_harness_admission_commands
from omnigent.host.frames import HarnessAdmission
from omnigent.inner._proc import no_window_kwargs

_logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 10.0


def probe_harness_admission(cfg: Mapping[str, object]) -> dict[str, HarnessAdmission]:
    """Run each configured admission command once; blocking, call off the event loop.

    :param cfg: Effective config dict.
    :returns: Canonical harness id → its launcher's current admission, for the
        commands that answered with a valid report.
    """
    reports: dict[str, HarnessAdmission] = {}
    for harness, (command, *args) in resolve_harness_admission_commands(cfg).items():
        executable = resolve_cli_binary(command)
        if executable is None:
            _logger.debug("admission command for %s not found: %s", harness, command)
            continue
        try:
            result = subprocess.run(
                [executable, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=_PROBE_TIMEOUT_S,
                check=False,
                **no_window_kwargs(),
            )
            if result.returncode != 0:
                _logger.debug("admission command for %s exited %d", harness, result.returncode)
                continue
            reports[harness] = HarnessAdmission.from_payload(json.loads(result.stdout))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            _logger.debug("admission command for %s gave no report", harness, exc_info=True)
    return reports
