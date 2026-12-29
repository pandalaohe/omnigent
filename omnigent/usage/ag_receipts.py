"""Correlate a single pinned wrapper invocation with the local router journal."""

from __future__ import annotations

import errno
import json
import logging
import os
import secrets
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnigent.usage.ag_router import _collab, member_id

LAUNCH_ENV = "COLLAB_AG_LAUNCH_ID"
_READ_ATTEMPTS = 5
_READ_BACKOFF_S = 0.01
_retry_sleep = time.sleep
_log = logging.getLogger(__name__)


class _TransientJournalChange(ValueError):
    """Raised when a journal mutates or rotates mid-read."""


def _router_dir() -> Path:
    override = os.environ.get("COLLAB_STATE_DIR")
    home = Path.home()
    if override:
        return Path(override).expanduser().absolute() / "router"
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or home / ".local" / "state").expanduser()
    return base / "collab" / "router"


def _is_transient_windows_permission_error(
    exc: PermissionError, *, allow_crt_eacces: bool = False
) -> bool:
    # lstat preserves winerror (32 sharing, 33 lock, 5 denied); CPython Path.open
    # goes through CRT _wopen, which can drop winerror into bare errno.EACCES.
    if os.name != "nt":
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror in (32, 33):
        return True
    return allow_crt_eacces and winerror is None and exc.errno == errno.EACCES


def _journal_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        if _is_transient_windows_permission_error(exc):
            raise _TransientJournalChange("journal temporarily locked") from exc
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid journal")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _records(path: Path, launch_id: str) -> list[dict[str, Any]]:
    records = []
    needle = launch_id.encode()
    for journal in (path.with_suffix(".jsonl.1"), path):
        try:
            info = journal.lstat()
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            if _is_transient_windows_permission_error(exc):
                raise _TransientJournalChange("journal temporarily locked") from exc
            raise
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid journal")
        try:
            stream = journal.open("rb")
        except FileNotFoundError as exc:
            raise _TransientJournalChange("journal rotated during open") from exc
        except PermissionError as exc:
            if _is_transient_windows_permission_error(exc, allow_crt_eacces=True):
                raise _TransientJournalChange("journal temporarily locked") from exc
            raise
        with stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise _TransientJournalChange("journal changed during open")
            for line in stream:
                if not line.endswith(b"\n"):
                    raise _TransientJournalChange("incomplete router record")
                if needle not in line:
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("invalid router record")
                if row.get("launch_id") == launch_id:
                    records.append(row)
    return records


@dataclass
class Launch:
    account: str
    pool: str
    host: str
    directory: Path
    launch_id: str = field(default_factory=lambda: secrets.token_hex(16), init=False)
    initial: str | None = field(default=None, init=False)

    @classmethod
    def prepare(cls, account: str, binding: str) -> Launch:
        data = json.loads(binding)
        if member_id(account, data["pool"]) != data["id"]:
            raise RuntimeError("AG launch account does not match admission")
        host = _collab("router", "status", "--engine", "ag", "--json").get("host")
        return cls(account, data["pool"], host if isinstance(host, str) else "", _router_dir())

    def _read(self) -> tuple[list[str], list[dict[str, Any]]]:
        attempt = 0
        while True:
            try:
                return self._read_once()
            except _TransientJournalChange:
                attempt += 1
                if attempt >= _READ_ATTEMPTS:
                    raise
                _retry_sleep(_READ_BACKOFF_S * attempt)

    def _read_once(self) -> tuple[list[str], list[dict[str, Any]]]:
        if not self.host or self.host == "UNKNOWN":
            raise ValueError("unresolved router host")
        decisions = self.directory / "decisions.jsonl"
        results = self.directory / "ag-outcomes.jsonl"
        paths = (
            decisions,
            results,
            decisions.with_suffix(".jsonl.1"),
            results.with_suffix(".jsonl.1"),
        )
        before = [_journal_identity(path) for path in paths]
        admissions = _records(decisions, self.launch_id)
        outcomes = _records(results, self.launch_id)
        if before != [_journal_identity(path) for path in paths]:
            raise _TransientJournalChange("router journals changed during observation")
        leases = []
        for rows, event, key in (
            (admissions, "admit", "selected"),
            (outcomes, "ag_outcome", "account"),
        ):
            for row in rows:
                lease = row.get("lease_id")
                if (
                    row.get("event") != event
                    or row.get(key) != self.account
                    or row.get("engine") != "ag"
                    or row.get("pool") != self.pool
                    or row.get("host") != self.host
                    or row.get("zone") != "omnigent"
                    or row.get("pinned") is not True
                    or not isinstance(lease, str)
                    or not 0 < len(lease) <= 128
                    or not lease.strip()
                ):
                    raise ValueError("ambiguous router scope")
                if event == "admit":
                    if lease in leases:
                        raise ValueError("duplicate admission")
                    leases.append(lease)
        return leases, outcomes

    def ready(self) -> str | None:
        """A successful protocol handshake can attest to a live, pinned admission."""
        try:
            leases, outcomes = self._read()
        except (OSError, ValueError):
            return None
        if not leases or outcomes:
            return None
        # A rebind after log rotation must never rewrite the original admission.
        if self.initial is None:
            if len(leases) != 1:
                return None
            self.initial = leases[0]
        elif self.initial != leases[0]:
            return None
        return leases[-1]

    def outcome(self, exit_code: int | None) -> str:
        try:
            leases, outcomes = self._read()
        except (OSError, ValueError):
            return "unknown"
        if len(outcomes) != 1 or type(exit_code) is not int:
            return "unknown"
        row = outcomes[0]
        final = row["lease_id"]
        initial = row.get("initial_lease_id", final)
        if (
            not isinstance(initial, str)
            or not 0 < len(initial) <= 128
            or not initial.strip()
            or type(row.get("returncode")) is not int
            or row["returncode"] != exit_code
            or (self.initial is not None and self.initial != initial)
            or (self.initial is None and (not leases or leases[0] != initial))
            or (leases and leases[-1] != final)
            or (not leases and final != self.initial)
            or (initial in leases and leases[0] != initial)
        ):
            return "unknown"
        outcome = row.get("outcome")
        succeeded = row.get("succeeded")
        if type(succeeded) is not bool:
            return "unknown"
        if row.get("auth_verified") is False and "child_pid" not in row and exit_code:
            if not succeeded and outcome in (
                "preflight_failed",
                "session_auth_failed",
                "launch_failed",
                "terminated",
            ):
                return str(outcome)
        child = row.get("child_pid")
        if row.get("auth_verified") is True and type(child) is int and child > 0:
            if outcome == "succeeded" and exit_code == 0 and succeeded:
                return "succeeded"
            if outcome == "exited_nonzero" and exit_code != 0 and not succeeded:
                return "exited_nonzero"
            if outcome == "terminated" and not succeeded:
                return "terminated"
        return "unknown"

    def finish(self, exit_code: int | None) -> None:
        _log.info("AG wrapper exit=%s receipt=%s", exit_code, self.outcome(exit_code))
