"""Host-local AG launcher observations. Only pool-scoped member ids cross the wire."""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from omnigent.inner._proc import run_isolated

POOLS = ("gemini", "claude-gpt")
MEMBER = re.compile(r"gw-[0-9a-f]{28}")
ACCOUNT_ENV = "COLLAB_AG_ACCOUNT"
BINDING_ENV = "HARNESS_ACP_AG_BINDING"
SESSION_CONTINUATION_POLICIES = ("always", "quota", "new_session")


class AgSessionChangeRefused(RuntimeError):
    """The host requires a new session instead of a warm existing-session change."""


class AgSessionPolicyUnavailable(RuntimeError):
    """The host's AG session continuation policy could not be verified."""


def member_id(account: str, pool: str) -> str:
    """The report-v2 destination of one canonical account in one pool."""
    raw = json.dumps([account, "group", pool], separators=(",", ":"))
    return "gw-" + hashlib.sha256(raw.encode()).hexdigest()[:28]


def _collab(*args: str) -> dict[str, Any]:
    try:
        result = run_isolated(
            ["collab", *args],
            timeout=5,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if (
                isinstance(data, dict)
                and data.get("ok") is True
                and isinstance(data.get("result"), dict)
            ):
                return data["result"]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {}


def _router(*args: str) -> dict[str, Any]:
    return _collab("router", "ag", *args, "--json")


def is_router_entry(executable: str) -> bool:
    actual = shutil.which(executable)
    if not actual:
        return False
    try:
        if os.name == "nt":
            # Kit installs a copy of this console script. Its full PATH audit can
            # fail on unrelated Windows reparse points in the same directory.
            package = _collab("version").get("install_path")
            if not isinstance(package, str) or len(Path(package).parents) < 3:
                return False
            target = Path(package).parents[2] / "Scripts" / "collab-agy.exe"
            return filecmp.cmp(actual, target, shallow=False)
        target_path = shutil.which("collab-agy")
        return target_path is not None and os.path.samefile(actual, target_path)
    except OSError:
        return False


def ordered_accounts(report: Mapping[str, Any], pool: str) -> list[str]:
    """Prefer the router's current (including drain) then its ordered admissible chain."""
    rows = report.get("candidates")
    if (
        report.get("pool") != pool
        or report.get("eligible") is not True
        or not isinstance(rows, list)
    ):
        return []
    accounts = []
    for row in rows:
        if not isinstance(row, dict) or row.get("admitted") is not True:
            continue
        account = row.get("candidate")
        if (
            not isinstance(account, str)
            or not re.fullmatch(r"antigravity-[a-z0-9_.-]{1,100}", account)
            or account in accounts
        ):
            return []
        accounts.append(account)
    selected = report.get("selected")
    if not isinstance(selected, str) or selected not in accounts or len(accounts) > 16:
        return []
    if report.get("pinned") or report.get("requested_account"):
        return (
            [selected]
            if selected == report.get("requested_account") and report.get("pinned") is True
            else []
        )
    return [selected, *(a for a in accounts if a != selected)]


def host_session_continuation() -> str | None:
    """Return the host router's effective AG continuation policy, if Kit reports one.

    Legacy hosts report an effective mapping without ``session_continuation``;
    ``None`` preserves their existing behavior. A missing or malformed effective
    mapping is unavailable, which fails closed rather than silently bypassing the
    host's decision. An explicit but unrecognized policy also fails closed.
    """
    result = _router("host", "show")
    if not isinstance(result, Mapping):
        raise AgSessionPolicyUnavailable("AG host did not return a host configuration")
    if "effective" not in result:
        raise AgSessionPolicyUnavailable("AG host did not report an effective configuration")
    effective = result.get("effective")
    if not isinstance(effective, Mapping):
        raise AgSessionPolicyUnavailable("AG host returned a malformed effective configuration")
    if "session_continuation" not in effective:
        return None
    policy = effective.get("session_continuation")
    if policy not in SESSION_CONTINUATION_POLICIES:
        raise AgSessionPolicyUnavailable(
            "AG host returned an unsupported session continuation policy"
        )
    return policy


def require_ag_session_change_allowed() -> None:
    """Refuse a warm existing-session change when the host requires a new session."""
    if host_session_continuation() != "new_session":
        return
    raise AgSessionChangeRefused(
        "Antigravity host policy requires a new session (session_continuation=new_session) "
        "to change models in an existing session. Start a new session; no model change "
        "was applied."
    )


def host_members() -> tuple[float, dict[str, list[str]]]:
    if not shutil.which("collab"):
        return 0, {}
    observed = time.time()
    pin = os.environ.get(ACCOUNT_ENV)
    options = ("--account", pin) if pin else ()
    orders = {}
    for pool in POOLS:
        report = _router("eligible", "--pool", pool, "--zone", "omnigent", *options)
        if report.get("pool") == pool:
            accounts = ordered_accounts(report, pool)
            if pin and report.get("pinned") is not True:
                accounts = []
            orders[pool] = [member_id(a, pool) for a in accounts]
    return (observed, orders) if orders else (0, {})


def session_binding(labels: Mapping[str, str] | None) -> str | None:
    from omnigent.server.json_labels import decode_json_labels

    record = decode_json_labels(labels or {}, "omnigent.session_choice")
    if not isinstance(record, dict) or record.get("outcome") != "pick":
        return None
    checks = record.get("legacyChecks") or {}
    binding = checks.get("agMember") if isinstance(checks, dict) else None
    return json.dumps(binding) if binding is not None else None


def binding_model(binding: str | None) -> str | None:
    """Return the admitted model recorded in a session binding, if parseable."""
    if not binding:
        return None
    try:
        record = json.loads(binding)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    model = record.get("model")
    return model if isinstance(model, str) and model.strip() else None


def launch_account(binding: str, model: str | None, executable: str) -> str:
    """Resolve the admitted id again, never substitute another account on a race."""
    data = json.loads(binding)
    if (
        not isinstance(data, dict)
        or not model
        or data.get("model") != model
        or data.get("pool") not in POOLS
    ):
        raise RuntimeError("AG admission does not match the launch model")
    pool = data["pool"]
    if not is_router_entry(executable):
        raise RuntimeError("AG router launcher is unavailable")
    options = ("--model", model, "--zone", "omnigent")
    explicit = os.environ.get(ACCOUNT_ENV)
    report = _router("eligible", *options, *(("--account", explicit) if explicit else ()))
    accounts = ordered_accounts(report, pool)
    matches = [a for a in accounts if member_id(a, pool) == data.get("id")]
    if len(matches) != 1:
        raise RuntimeError("AG admitted member is no longer eligible")
    account = matches[0]
    if explicit and explicit not in (account, account.removeprefix("antigravity-")):
        raise RuntimeError("AG admission conflicts with the explicit account")
    pinned = _router("eligible", *options, "--account", account)
    if not (
        pinned.get("pool") == pool
        and pinned.get("eligible") is True
        and pinned.get("pinned") is True
        and pinned.get("requested_account") == pinned.get("selected") == account
    ):
        raise RuntimeError("AG admitted account refused the launch")
    return account
