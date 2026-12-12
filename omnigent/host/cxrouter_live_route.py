"""Read the relay's host-local, non-secret live-route publication."""

from __future__ import annotations

import json
import logging
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

_logger = logging.getLogger(__name__)

LIVE_ROUTE_PATH = Path(".cxrouter") / "live-route.json"
# The relay rewrites the file on start and on each switch, so a record this old
# cannot describe the relay serving now (a week without a restart or switch).
LIVE_ROUTE_STALE_SECONDS = 7 * 86400
# A switch stamped in the future cannot be read; allow a little clock skew.
LIVE_ROUTE_CLOCK_SKEW_SECONDS = 120
_MAX_CHAIN_LENGTH = 8
_MAX_REPORT_BYTES = 4096
_ROUTE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
# A host code is an installation label (e.g. "TMB"), not a relay route name.
_HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


@dataclass(frozen=True)
class LiveRoute:
    """One relay's live route as published by the kit."""

    route: str
    chain: tuple[str, ...]
    at: float
    host: str | None = None


def _route_name(value: object) -> str | None:
    if isinstance(value, str) and _ROUTE_NAME.fullmatch(value):
        return value
    return None


def _host_name(value: object) -> str | None:
    if isinstance(value, str) and _HOST_NAME.fullmatch(value):
        return value
    return None


def parse_live_route(raw: object, *, now: float) -> LiveRoute | None:
    if not isinstance(raw, dict):
        return None
    route = _route_name(raw.get("route"))
    chain_raw = raw.get("chain")
    at = raw.get("at")
    if route is None or not isinstance(chain_raw, list):
        return None
    if not 1 <= len(chain_raw) <= _MAX_CHAIN_LENGTH:
        return None
    chain = tuple(name for item in chain_raw if (name := _route_name(item)) is not None)
    if len(chain) != len(chain_raw) or route not in chain:
        return None
    if (
        isinstance(at, bool)
        or not isinstance(at, (int, float))
        or not (now - LIVE_ROUTE_STALE_SECONDS <= at <= now + LIVE_ROUTE_CLOCK_SKEW_SECONDS)
    ):
        return None
    host = raw.get("host")
    host_name = _host_name(host)
    if host is not None and host_name is None:
        return None
    return LiveRoute(route, chain, float(at), host_name)


def read_live_route(path: Path | None = None, *, now: float | None = None) -> LiveRoute | None:
    """Read and validate the relay's live route; ``None`` when unusable."""
    try:
        target = path if path is not None else Path.home() / LIVE_ROUTE_PATH
        info = target.lstat()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError):
        _logger.debug("cxrouter live route unavailable", exc_info=True)
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_REPORT_BYTES:
        return None
    try:
        with target.open("rb") as source:
            contents = source.read(_MAX_REPORT_BYTES + 1)
        if len(contents) > _MAX_REPORT_BYTES:
            return None
        raw = json.loads(contents)
    except (OSError, ValueError, RecursionError):
        _logger.debug("cxrouter live route unreadable", exc_info=True)
        return None
    return parse_live_route(raw, now=time.time() if now is None else now)
