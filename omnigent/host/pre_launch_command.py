"""Run the host's own pre-launch command before a runner starts.

The command comes from the host's startup config (``host.pre_launch_command``),
so no server-side value can choose what runs. It runs once per launch in the
launch workspace, shell-free, and is best-effort: a malformed key, a failure
or a timeout is logged and the launch goes ahead. Hosts whose pre-launch
command needs more headroom may set ``host.pre_launch_timeout_s`` (default
10 s, capped at 15 s so readiness check, pre-launch hook, and runner spawn
stay inside the server's 30 s UI launch wait).
"""

from __future__ import annotations

import logging
import math
import subprocess
import tempfile
from pathlib import Path

import yaml

from omnigent.host.post_bind_hook import (
    _CommandConfigError,
    _host_env,
    _parse_command,
    _read_tail,
)

_logger = logging.getLogger(__name__)

# Default and maximum wall-clock cap on one run. Module constants so tests can
# lower them. The server waits 30 s for a UI launch's result, the readiness
# check before this may take up to 10 s, and runner spawn + ack follow, so
# 15 s reserves 5 s for spawn and acknowledgement.
PRE_LAUNCH_TIMEOUT_S: float = 10.0
PRE_LAUNCH_TIMEOUT_MAX_S: float = 15.0


def _parse_pre_launch_timeout(host_section: object) -> float:
    """Parse optional ``host.pre_launch_timeout_s`` with clamping and fallback."""
    if not isinstance(host_section, dict) or "pre_launch_timeout_s" not in host_section:
        return PRE_LAUNCH_TIMEOUT_S
    raw = host_section["pre_launch_timeout_s"]
    try:
        value = (
            float(raw) if not isinstance(raw, bool) and isinstance(raw, int | float) else math.nan
        )
    except OverflowError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        _logger.warning(
            "Invalid host.pre_launch_timeout_s (%s); using %g s",
            type(raw).__name__,
            PRE_LAUNCH_TIMEOUT_S,
        )
        return PRE_LAUNCH_TIMEOUT_S
    if value > PRE_LAUNCH_TIMEOUT_MAX_S:
        _logger.warning(
            "host.pre_launch_timeout_s %g s exceeds %g s max; clamping to %g s",
            value,
            PRE_LAUNCH_TIMEOUT_MAX_S,
            PRE_LAUNCH_TIMEOUT_MAX_S,
        )
        return PRE_LAUNCH_TIMEOUT_MAX_S
    return value


def _load_pre_launch_config(config_path: Path) -> tuple[list[str] | None, float]:
    """Read ``host.pre_launch_command`` and ``pre_launch_timeout_s`` from one YAML snapshot."""
    if not config_path.exists():
        return None, PRE_LAUNCH_TIMEOUT_S
    try:
        with open(config_path) as fh:
            cfg = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as exc:
        raise _CommandConfigError(
            f"could not read host.pre_launch_command ({type(exc).__name__})"
        ) from exc
    if not isinstance(cfg, dict):
        return None, PRE_LAUNCH_TIMEOUT_S
    host_section = cfg.get("host")
    argv = _parse_command(host_section, "pre_launch_command")
    if argv is None:
        return None, PRE_LAUNCH_TIMEOUT_S
    return argv, _parse_pre_launch_timeout(host_section)


def run_pre_launch_command(config_path: Path, workspace: Path) -> None:
    """Run ``host.pre_launch_command`` in ``workspace`` when it is configured.

    Blocking by design: callers run it off the event loop with the orphan
    reaper paused. Never raises for a command or config failure.

    :param config_path: The config file the host process was started with;
        re-read on every launch so an edit applies without a restart.
    :param workspace: The launch workspace, used as the command's cwd.
    """
    try:
        argv, timeout_s = _load_pre_launch_config(config_path)
    except _CommandConfigError as exc:
        _logger.warning("Pre-launch command not run: %s", exc)
        return
    if argv is None:
        return
    # Output goes to a temp file, never a pipe: no reader can block on a
    # descendant that inherited the write end.
    with tempfile.TemporaryFile() as output:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=workspace,
                env=_host_env(),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                shell=False,
            )
        except OSError as exc:
            _logger.warning("Pre-launch command failed to start in %s: %s", workspace, exc)
            return
        try:
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            _logger.warning(
                "Pre-launch command timed out after %g s in %s: %s",
                timeout_s,
                workspace,
                _read_tail(output),
            )
            return
        if exit_code != 0:
            _logger.warning(
                "Pre-launch command exited %d in %s: %s",
                exit_code,
                workspace,
                _read_tail(output),
            )
            return
        _logger.info("Pre-launch command ran in %s: %s", workspace, _read_tail(output))
