"""Host-configured extra environment variables and PATH prefixes for runners.

Reads ``host.runner_env`` from the host's startup ``config.yaml`` on each launch
so edits take effect without restarting the host daemon. Both fields are
optional and apply to agent session runners (never ``host_terminals``):

.. code-block:: yaml

    host:
      runner_env:
        path_prepend:
          - /opt/tools/bin
        env:
          TOOL_GATE: /opt/tools/bin
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import yaml

from omnigent._platform import IS_WINDOWS
from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS

_logger = logging.getLogger(__name__)

RUNNER_PATH_PREPEND_ENV_VAR = "OMNIGENT_RUNNER_PATH_PREPEND"
RUNNER_EXTRA_ENV_NAMES_ENV_VAR = "OMNIGENT_RUNNER_EXTRA_ENV_NAMES"
_SCOPED_CONFIG_PATH: ContextVar[Path | None] = ContextVar(
    "omnigent_runner_config_path", default=None
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_EXACT = frozenset(
    {
        *(name.upper() for name in RUNNER_AUTH_SECRET_ENV_VARS),
        "PATH",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH",
        RUNNER_PATH_PREPEND_ENV_VAR,
        RUNNER_EXTRA_ENV_NAMES_ENV_VAR,
        "RUNNER_SESSION_ENV_NAMES",
        # Mirrors sandbox SHARED_ENVIRONMENT_VAR / HOST_SANDBOX_BACKEND_ENV
        # without importing omnigent.inner.sandbox at CLI startup.
        "OMNIGENT_COPY_ON_WRITE_ENVIRONMENT",
        "OMNIGENT_HOST_SANDBOX_BACKEND",
    }
)
_RESERVED_PREFIXES = ("RUNNER_", "OMNIGENT_RUNNER_", "OMNIGENT_HOST_")


@dataclass(frozen=True)
class RunnerEnvConfig:
    """Validated ``host.runner_env`` overrides for spawned session runners."""

    path_prepend: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


def _has_control_chars(value: str) -> bool:
    return any(
        ord(char) < 0x20 or ord(char) == 0x7F or 0x80 <= ord(char) <= 0x9F for char in value
    )


def _is_allowed_env_name(name: str) -> bool:
    if _ENV_NAME_RE.fullmatch(name) is None:
        return False
    upper = name.upper()
    return upper not in _RESERVED_EXACT and not upper.startswith(_RESERVED_PREFIXES)


def _parse_path_prepend(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        _logger.warning(
            "Ignoring host.runner_env.path_prepend (expected list, got %s)", type(raw).__name__
        )
        return ()
    entries: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or _has_control_chars(item):
            _logger.warning("Ignoring invalid entry in host.runner_env.path_prepend")
            continue
        expanded = os.path.expanduser(item.strip())
        if os.pathsep in expanded:
            _logger.warning(
                "Ignoring host.runner_env.path_prepend entry containing %r", os.pathsep
            )
            continue
        entries.append(expanded)
    return tuple(entries)


def _parse_extra_env(raw: object) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        _logger.warning(
            "Ignoring host.runner_env.env (expected mapping, got %s)", type(raw).__name__
        )
        return ()
    pairs: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _is_allowed_env_name(key):
            _logger.warning("Ignoring disallowed key %r in host.runner_env.env", key)
            continue
        if not isinstance(value, str) or _has_control_chars(value):
            _logger.warning(
                "Ignoring non-string or unsafe value for %r in host.runner_env.env", key
            )
            continue
        norm_key = key.upper() if IS_WINDOWS else key
        pairs[norm_key] = value
    return tuple(pairs.items())


def load_runner_env_config(config_path: Path | None) -> RunnerEnvConfig:
    """Load ``host.runner_env`` from *config_path*, returning empty on errors."""
    if config_path is None or not config_path.exists():
        return RunnerEnvConfig()
    try:
        with open(config_path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        _logger.warning("Could not read host.runner_env (%s)", type(exc).__name__)
        return RunnerEnvConfig()
    if not isinstance(cfg, Mapping):
        return RunnerEnvConfig()
    host_section = cfg.get("host")
    if not isinstance(host_section, Mapping):
        return RunnerEnvConfig()
    runner_env = host_section.get("runner_env")
    if runner_env is None:
        return RunnerEnvConfig()
    if not isinstance(runner_env, Mapping):
        _logger.warning(
            "Ignoring host.runner_env (expected mapping, got %s)", type(runner_env).__name__
        )
        return RunnerEnvConfig()
    return RunnerEnvConfig(
        path_prepend=_parse_path_prepend(runner_env.get("path_prepend")),
        env=_parse_extra_env(runner_env.get("env")),
    )


def prepend_path_entries(
    existing_path: str | None,
    entries: Sequence[str],
    *,
    path_sep: str = os.pathsep,
    case_insensitive: bool = IS_WINDOWS,
) -> str:
    """Prepend *entries* ahead of *existing_path*, deduplicating while keeping order."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(raw_entry: str) -> None:
        cleaned = raw_entry.strip()
        if not cleaned:
            return
        dedup_key = cleaned.lower() if case_insensitive else cleaned
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        ordered.append(cleaned)

    for entry in entries:
        _add(entry)
    if existing_path:
        for entry in existing_path.split(path_sep):
            _add(entry)
    return path_sep.join(ordered)


def apply_runner_env(
    env: MutableMapping[str, str],
    config_path: Path | None,
    *,
    passthrough_var: str = "OMNIGENT_RUNNER_ENV_PASSTHROUGH",
) -> None:
    """Apply ``host.runner_env`` entries and PATH prefixes to *env* in place."""
    config = load_runner_env_config(config_path)
    if not config.path_prepend:
        env.pop(RUNNER_PATH_PREPEND_ENV_VAR, None)
    if not config.env:
        env.pop(RUNNER_EXTRA_ENV_NAMES_ENV_VAR, None)
    if not config.env and not config.path_prepend:
        return
    if config.env:
        added_names: list[str] = []
        for key, value in config.env:
            target_key = key.upper() if IS_WINDOWS else key
            if IS_WINDOWS:
                for existing in [k for k in env if k.upper() == target_key and k != target_key]:
                    env.pop(existing, None)
            env[target_key] = value
            added_names.append(target_key)
        env[RUNNER_EXTRA_ENV_NAMES_ENV_VAR] = ",".join(dict.fromkeys(added_names))
        existing_passthrough = [
            name.strip().upper() if IS_WINDOWS else name.strip()
            for name in env.get(passthrough_var, "").split(",")
            if name.strip()
        ]
        merged_passthrough = list(dict.fromkeys([*existing_passthrough, *added_names]))
        env[passthrough_var] = ",".join(merged_passthrough)
    if config.path_prepend:
        existing_path: str | None = None
        if IS_WINDOWS:
            for key in [k for k in env if k.upper() == "PATH"]:
                existing_path = env.pop(key)
        else:
            existing_path = env.get("PATH")
        env[RUNNER_PATH_PREPEND_ENV_VAR] = os.pathsep.join(config.path_prepend)
        env["PATH"] = prepend_path_entries(existing_path, config.path_prepend)


def build_env_with_runner_env(
    base_env: Mapping[str, str], config_path: Path | None
) -> dict[str, str]:
    """Return a copy of *base_env* with ``host.runner_env`` applied."""
    env = dict(base_env)
    apply_runner_env(env, config_path)
    return env


def current_runner_config_path(config_path: Path | None = None) -> Path | None:
    """Return explicit *config_path*, else the active scoped config path."""
    return config_path if config_path is not None else _SCOPED_CONFIG_PATH.get()


@contextmanager
def scoped_runner_config_path(config_path: Path | None) -> Iterator[None]:
    """Temporarily bind *config_path* for startup diagnostics in this context."""
    if config_path is None:
        yield
        return
    token = _SCOPED_CONFIG_PATH.set(config_path)
    try:
        yield
    finally:
        _SCOPED_CONFIG_PATH.reset(token)
