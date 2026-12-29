"""Shared owner-continuation receipts, first-real-turn verification, and digest batching."""

from __future__ import annotations

import hashlib
import json
import ntpath
import posixpath
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, cast

from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.utils import now_epoch, strip_nul_bytes
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.session_wait import (
    WAIT_LABEL_PREFIX,
    WaitMeta,
    WaitSpec,
    WaitState,
    decode_wait_spec,
    sanitize_wait_probe_detail,
)
from omnigent.stores.conversation_store import ConversationStore, LabelGroupChange
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.host.test_results import RunResult

WAIT_OWNER_WAKE_KEY: str = f"{WAIT_LABEL_PREFIX}owner_wake"
WAIT_SEND_KEY: str = f"{WAIT_LABEL_PREFIX}send_sid"
WAIT_REVIEWING_KEY: str = f"{CHECKIN_LABEL_PREFIX}reviewing"
CHILD_IDLE_REVIEW_LABEL: str = f"{CHECKIN_LABEL_PREFIX}inf_review"
CHECKIN_DIGEST_PREFIX: str = f"{CHECKIN_LABEL_PREFIX}dg."
CHECKIN_DIGEST_DUE_KEY: str = f"{CHECKIN_DIGEST_PREFIX}due"
CHECKIN_DIGEST_SEQ_KEY: str = f"{CHECKIN_DIGEST_PREFIX}seq"
CHECKIN_DIGEST_ITEM_PREFIX: str = f"{CHECKIN_DIGEST_PREFIX}i."
TRN_VERIFY_PREFIX: str = f"{CHECKIN_LABEL_PREFIX}trn."
# Only an opaque per-input disposition follows a successor. A pending attempt
# carries a '?' until its exact runner event confirms the turn.
TRN_DISPOSITION_PREFIX = f"{CHECKIN_LABEL_PREFIX}notice_seen."

WAIT_TURN_VERIFY_TIMEOUT_S: int = 120
WAIT_UNCLAIMED_FALLBACK_S: int = 120
WAIT_OWNER_CLAIM_LEASE_S: int = 60
CHECKIN_DIGEST_MAX_ITEMS_PER_SCOPE: int = 50
CHECKIN_DIGEST_MAX_TOTAL_ITEMS: int = 100
TRN_VERIFY_MAX_PER_SESSION: int = 10
TRN_PENDING_INDEX_KEY: str = f"{CHECKIN_LABEL_PREFIX}trn_pending"
INTERNAL_CHECKIN_VIEWER_HIDDEN_KEYS: frozenset[str] = frozenset(
    {
        WAIT_REVIEWING_KEY,
        WAIT_SEND_KEY,
        CHILD_IDLE_REVIEW_LABEL,
    }
)
INTERNAL_CHECKIN_VIEWER_HIDDEN_PREFIXES: tuple[str, ...] = (
    CHECKIN_DIGEST_PREFIX,
    TRN_VERIFY_PREFIX,
    TRN_PENDING_INDEX_KEY,
    TRN_DISPOSITION_PREFIX,
)


def is_internal_checkin_label_key(key: str) -> bool:
    """Return whether ``key`` is an internal checkin/notice key hidden from API viewers."""
    return key in INTERNAL_CHECKIN_VIEWER_HIDDEN_KEYS or key.startswith(
        INTERNAL_CHECKIN_VIEWER_HIDDEN_PREFIXES
    )


TRN_UNVERIFIED_TTL_S: int = 86400
DIGEST_FAST_TICK_MIN_S: int = 5

OwnerWakeStatus = Literal["claimed", "dispatched", "verified", "uncertain", "fallback"]
OwnerWakeSource = Literal["wait", "test_run"]
TestRunVerifyStatus = Literal["awaiting_turn_verify", "verified", "unverified"]
DigestSettleOutcome = Literal["accepted", "deferred", "rejected", "uncertain"]

_OWNER_WAKE_STATUSES = frozenset({"claimed", "dispatched", "verified", "uncertain", "fallback"})
_OWNER_WAKE_SOURCES = frozenset({"wait", "test_run"})
_TRN_VERIFY_STATUSES = frozenset({"awaiting_turn_verify", "verified", "unverified"})
_CANONICAL_STABLE_ID_RE = re.compile(r"[0-9a-f]{32}")


def owner_wake_stable_id(attempt_id: str) -> str:
    """Canonical 32-hex ``input_stable_id`` matching ``input_diagnostics`` rules."""
    return hashlib.sha256(f"owner-wake:{attempt_id}".encode()).hexdigest()[:32]


def trn_notice_stable_id(run: str, environment_id: str) -> str:
    """Canonical 32-hex ``input_stable_id`` for one ``(env, run)`` test-run notice."""
    return hashlib.sha256(f"test-run-notice:{environment_id}:{run}".encode()).hexdigest()[:32]


def digest_stable_id(delivery_id: str) -> str:
    """Canonical 32-hex ``input_stable_id`` for one parent digest delivery."""
    return hashlib.sha256(f"checkin-digest:{delivery_id}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class WaitOwnerWakeReceipt:
    """Durable single-claim receipt guarding owner wake per wait generation."""

    id: str
    a: str
    st: OwnerWakeStatus
    at: int
    cl: int
    rs: str | None
    sp: int
    src: OwnerWakeSource = "wait"
    why: str = ""
    sid: str = ""


def expected_owner_wake_sid(receipt: WaitOwnerWakeReceipt) -> str:
    """Return the exact 32-hex ``input_stable_id`` bound to ``receipt``."""
    if _CANONICAL_STABLE_ID_RE.fullmatch(receipt.sid):
        return receipt.sid
    return owner_wake_stable_id(receipt.a)


def encode_owner_wake_receipt(receipt: WaitOwnerWakeReceipt) -> str:
    """Encode an owner-wake receipt within ``LABEL_VALUE_MAX_LEN`` characters."""
    if not receipt.id or not receipt.a or receipt.st not in _OWNER_WAKE_STATUSES:
        raise ValueError("invalid owner-wake receipt")
    if receipt.src not in _OWNER_WAKE_SOURCES:
        raise ValueError("invalid owner-wake source")
    why = strip_nul_bytes(receipt.why)[:64]
    sid = receipt.sid if _CANONICAL_STABLE_ID_RE.fullmatch(receipt.sid) else ""

    def _dump(reason: str) -> str:
        payload: dict[str, Any] = {
            "id": receipt.id,
            "a": receipt.a,
            "st": receipt.st,
            "at": receipt.at,
            "cl": receipt.cl,
            "rs": receipt.rs,
            "sp": receipt.sp,
            "src": receipt.src,
        }
        if sid:
            payload["sid"] = sid
        if reason:
            payload["why"] = reason
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    raw = _dump(why)
    while len(raw) > LABEL_VALUE_MAX_LEN and why:
        why = why[:-1]
        raw = _dump(why)
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("owner-wake receipt exceeds storage limit")
    return raw


def decode_owner_wake_receipt(
    labels_or_raw: Mapping[str, str] | str,
) -> WaitOwnerWakeReceipt | None:
    """Decode an owner-wake receipt from labels or raw JSON; ``None`` if invalid."""
    raw = (
        labels_or_raw
        if isinstance(labels_or_raw, str)
        else labels_or_raw.get(WAIT_OWNER_WAKE_KEY, "")
    )
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    wait_id = data.get("id")
    attempt_id = data.get("a")
    st = data.get("st")
    at = data.get("at")
    cl = data.get("cl")
    rs = data.get("rs")
    sp = data.get("sp")
    src = data.get("src", "wait")
    why = data.get("why", "")
    sid = data.get("sid", "")
    if (
        not isinstance(wait_id, str)
        or not wait_id
        or not isinstance(attempt_id, str)
        or not attempt_id
        or st not in _OWNER_WAKE_STATUSES
        or type(at) is not int
        or type(cl) is not int
        or (rs is not None and not isinstance(rs, str))
        or type(sp) is not int
        or sp < 0
        or src not in _OWNER_WAKE_SOURCES
        or not isinstance(why, str)
        or not isinstance(sid, str)
    ):
        return None
    return WaitOwnerWakeReceipt(
        id=wait_id,
        a=attempt_id,
        st=cast(OwnerWakeStatus, st),
        at=at,
        cl=cl,
        rs=rs,
        sp=sp,
        src=cast(OwnerWakeSource, src),
        why=strip_nul_bytes(why),
        sid=sid if _CANONICAL_STABLE_ID_RE.fullmatch(sid) else "",
    )


@dataclass(frozen=True)
class TestRunVerifyReceipt:
    """Durable verification marker for one dispatched host test-run notice."""

    run: str
    env: str
    st: TestRunVerifyStatus
    at: int
    rs: str | None
    sp: int
    rec: str = ""
    con: str = ""
    why: str = ""
    sid: str = ""


def expected_trn_sid(receipt: TestRunVerifyReceipt) -> str:
    """Return the exact 32-hex ``input_stable_id`` bound to ``receipt``."""
    if _CANONICAL_STABLE_ID_RE.fullmatch(receipt.sid):
        return receipt.sid
    return trn_notice_stable_id(receipt.run, receipt.env)


def trn_verify_key(run: str, env: str) -> str:
    """Compact deterministic label key for one ``(env, run)`` test-run receipt."""
    digest = hashlib.sha256(f"{env}:{run}".encode()).hexdigest()[:8]
    return f"{TRN_VERIFY_PREFIX}{digest}"


def encode_trn_verify_receipt(receipt: TestRunVerifyReceipt) -> str:
    """Encode a test-run verification marker inside ``LABEL_VALUE_MAX_LEN``."""
    if receipt.st not in _TRN_VERIFY_STATUSES:
        raise ValueError("invalid test-run verification status")
    rec = strip_nul_bytes(receipt.rec)[:64]
    why = strip_nul_bytes(receipt.why)[:40]
    run = strip_nul_bytes(receipt.run)[:48]
    env = strip_nul_bytes(receipt.env)[:24]
    con = strip_nul_bytes(receipt.con)[:16]
    sid = receipt.sid if _CANONICAL_STABLE_ID_RE.fullmatch(receipt.sid) else ""

    def _dump(record_val: str, reason_val: str) -> str:
        payload: dict[str, Any] = {
            "run": run,
            "env": env,
            "st": receipt.st,
            "at": receipt.at,
            "rs": receipt.rs,
            "sp": receipt.sp,
        }
        if sid:
            payload["sid"] = sid
        if record_val:
            payload["rec"] = record_val
        if con:
            payload["con"] = con
        if reason_val:
            payload["why"] = reason_val
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    raw = _dump(rec, why)
    while len(raw) > LABEL_VALUE_MAX_LEN and rec:
        rec = rec[:-1]
        raw = _dump(rec, why)
    while len(raw) > LABEL_VALUE_MAX_LEN and why:
        why = why[:-1]
        raw = _dump(rec, why)
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("test-run verification receipt exceeds storage limit")
    return raw


def decode_trn_verify_receipt(raw: str) -> TestRunVerifyReceipt | None:
    """Decode a stored test-run verification marker; ``None`` if invalid."""
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    run = data.get("run")
    env = data.get("env")
    st = data.get("st")
    at = data.get("at")
    rs = data.get("rs")
    sp = data.get("sp")
    rec = data.get("rec", "")
    con = data.get("con", "")
    why = data.get("why", "")
    sid = data.get("sid", "")
    if (
        not isinstance(run, str)
        or not isinstance(env, str)
        or st not in _TRN_VERIFY_STATUSES
        or type(at) is not int
        or (rs is not None and not isinstance(rs, str))
        or type(sp) is not int
        or sp < 0
        or not isinstance(rec, str)
        or not isinstance(con, str)
        or not isinstance(why, str)
        or not isinstance(sid, str)
    ):
        return None
    return TestRunVerifyReceipt(
        run=strip_nul_bytes(run),
        env=strip_nul_bytes(env),
        st=cast(TestRunVerifyStatus, st),
        at=at,
        rs=rs,
        sp=sp,
        rec=strip_nul_bytes(rec),
        con=strip_nul_bytes(con),
        why=strip_nul_bytes(why),
        sid=sid if _CANONICAL_STABLE_ID_RE.fullmatch(sid) else "",
    )


@dataclass(frozen=True)
class DigestItem:
    """One per-child pending digest entry retaining full source identity."""

    q: int
    c: str
    k: str
    a: str
    t: int
    o: str
    r: str
    g: int
    s: str
    u: bool = False
    d: str | None = None

    def as_notice_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "seq": self.q,
            "session_id": self.c,
            "task_id": self.k,
            "attempt_id": self.a,
            "occurred_at": self.t,
            "outcome": self.o,
            "detail_ref": self.r,
        }
        if self.u:
            entry["uncertain_prior_delivery"] = True
        return entry


def sync_trn_pending_index(
    current: Mapping[str, str],
    upserts: dict[str, str],
    deletes: set[str],
    *,
    now: int | None = None,
) -> None:
    """Maintain ``trn_pending`` index and prune stale terminal ``unverified`` markers."""
    remaining = {key: value for key, value in current.items() if key not in deletes} | upserts
    earliest: int | None = None
    for key, raw in list(remaining.items()):
        if not key.startswith(TRN_VERIFY_PREFIX):
            continue
        dec = decode_trn_verify_receipt(raw)
        if dec is None:
            upserts.pop(key, None)
            deletes.add(key)
            continue
        if dec.st == "unverified" and now is not None and dec.at + TRN_UNVERIFIED_TTL_S <= now:
            upserts.pop(key, None)
            deletes.add(key)
            continue
        if dec.st == "awaiting_turn_verify":
            earliest = dec.at if earliest is None else min(earliest, dec.at)
    if earliest is None:
        upserts.pop(TRN_PENDING_INDEX_KEY, None)
        deletes.add(TRN_PENDING_INDEX_KEY)
    else:
        deletes.discard(TRN_PENDING_INDEX_KEY)
        upserts[TRN_PENDING_INDEX_KEY] = str(earliest)


def encode_digest_item(item: DigestItem) -> str:
    """Encode one digest item within ``LABEL_VALUE_MAX_LEN`` characters."""
    child = strip_nul_bytes(item.c)[:40]
    task = strip_nul_bytes(item.k)[:36]
    attempt = strip_nul_bytes(item.a)[:36]
    outcome = strip_nul_bytes(item.o)[:20]
    ref = strip_nul_bytes(item.r)[:40]
    scope = strip_nul_bytes(item.s)[:24]

    def _dump(ref_val: str, attempt_val: str) -> str:
        payload: dict[str, Any] = {
            "q": item.q,
            "c": child,
            "k": task,
            "a": attempt_val,
            "t": item.t,
            "o": outcome,
            "r": ref_val,
            "g": item.g,
            "s": scope,
        }
        if item.u:
            payload["u"] = 1
        if item.d:
            payload["d"] = item.d[:24]
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    raw = _dump(ref, attempt)
    while len(raw) > LABEL_VALUE_MAX_LEN and len(ref) > 8:
        ref = ref[:-1]
        raw = _dump(ref, attempt)
    while len(raw) > LABEL_VALUE_MAX_LEN and len(attempt) > 8:
        attempt = attempt[:-1]
        raw = _dump(ref, attempt)
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("digest item exceeds storage limit")
    return raw


def decode_digest_item(raw: str) -> DigestItem | None:
    """Decode one digest item; ``None`` if malformed."""
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    q = data.get("q")
    c = data.get("c")
    k = data.get("k")
    a = data.get("a")
    t = data.get("t")
    o = data.get("o")
    r = data.get("r")
    g = data.get("g")
    s = data.get("s")
    u = data.get("u", 0)
    d = data.get("d")
    if (
        type(q) is not int
        or q <= 0
        or not isinstance(c, str)
        or not isinstance(k, str)
        or not isinstance(a, str)
        or type(t) is not int
        or not isinstance(o, str)
        or not isinstance(r, str)
        or type(g) is not int
        or g < 0
        or not isinstance(s, str)
        or not s
        or u not in (0, 1)
        or (d is not None and not isinstance(d, str))
    ):
        return None
    return DigestItem(q=q, c=c, k=k, a=a, t=t, o=o, r=r, g=g, s=s, u=bool(u), d=d)


@dataclass(frozen=True)
class DigestHeader:
    """Indexed summary header storing the earliest due boundary and per-scope overflow."""

    due: int
    off: int
    n: int
    ov: dict[str, int]
    unc: bool = False


def encode_digest_header(header: DigestHeader) -> str:
    """Encode the indexed digest header within ``LABEL_VALUE_MAX_LEN``."""
    payload: dict[str, Any] = {"due": header.due, "off": header.off, "n": header.n}
    ov = {key: count for key, count in header.ov.items() if count > 0}
    if ov:
        payload["ov"] = ov
    if header.unc:
        payload["unc"] = True
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > LABEL_VALUE_MAX_LEN:
        payload["ov"] = {"_total": sum(ov.values())}
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return raw


def decode_digest_header(raw: str | None) -> DigestHeader | None:
    """Decode the indexed digest header; ``None`` if absent or malformed."""
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    due = data.get("due")
    off = data.get("off", 0)
    n = data.get("n", 0)
    ov_raw = data.get("ov", {})
    unc = data.get("unc", False)
    if (
        type(due) is not int
        or type(off) is not int
        or type(n) is not int
        or n < 0
        or not isinstance(ov_raw, dict)
        or not isinstance(unc, bool)
    ):
        return None
    ov: dict[str, int] = {}
    for key, count in ov_raw.items():
        if isinstance(key, str) and type(count) is int and count > 0:
            ov[key] = count
    return DigestHeader(due=due, off=off, n=n, ov=ov, unc=unc)


def compute_auth_scope_key(
    acting_user_id: str | None,
    privilege_scope: str = "standard",
    *,
    workspace_id: int = 0,
) -> str:
    """Hash ``(workspace_id, acting_user_id, privilege_scope)`` so scopes never coalesce."""
    actor = acting_user_id if acting_user_id is not None else "__local__"
    return hashlib.sha256(f"{workspace_id}:{actor}:{privilege_scope}".encode()).hexdigest()[:16]


def compute_digest_due_at(
    workspace_id: int, mother_id: str, now: int, window_s: int
) -> tuple[int, int]:
    """Return ``(due_at, offset_s)`` on a stable per-mother staggered grid."""
    if window_s <= 0:
        return now, 0
    digest = hashlib.blake2b(f"{workspace_id}:{mother_id}".encode(), digest_size=4).digest()
    offset_s = int.from_bytes(digest, "big") % window_s
    delta = (offset_s - (now % window_s)) % window_s
    if delta == 0:
        delta = window_s
    return now + delta, offset_s


@dataclass(frozen=True)
class WaitReviewingMarker:
    """Compact server-owned marker recording a confirmed wait/test-run owner turn."""

    cid: str
    id: str
    sid: str
    at: int
    rs: str | None = None
    src: OwnerWakeSource = "wait"


def encode_wait_reviewing_marker(marker: WaitReviewingMarker) -> str:
    """Encode a confirmed-turn marker within ``LABEL_VALUE_MAX_LEN`` characters."""
    if not marker.cid or not marker.id or not _CANONICAL_STABLE_ID_RE.fullmatch(marker.sid):
        raise ValueError("invalid wait-reviewing marker")
    if marker.src not in _OWNER_WAKE_SOURCES:
        raise ValueError("invalid wait-reviewing source")
    payload: dict[str, Any] = {
        "cid": marker.cid,
        "id": strip_nul_bytes(marker.id)[:64],
        "sid": marker.sid,
        "at": marker.at,
        "src": marker.src,
    }
    if marker.rs:
        payload["rs"] = marker.rs[:64]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("wait-reviewing marker exceeds storage limit")
    return raw


def decode_wait_reviewing_marker(
    labels_or_raw: Mapping[str, str] | str,
    *,
    expected_session_id: str | None = None,
) -> WaitReviewingMarker | None:
    """Decode a confirmed-turn marker; returns ``None`` if malformed or session-mismatched."""
    raw = (
        labels_or_raw
        if isinstance(labels_or_raw, str)
        else labels_or_raw.get(WAIT_REVIEWING_KEY, "")
    )
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cid = data.get("cid")
    item_id = data.get("id")
    sid = data.get("sid")
    at = data.get("at")
    rs = data.get("rs")
    src = data.get("src", "wait")
    if (
        not isinstance(cid, str)
        or not cid
        or not isinstance(item_id, str)
        or not item_id
        or not isinstance(sid, str)
        or not _CANONICAL_STABLE_ID_RE.fullmatch(sid)
        or type(at) is not int
        or at < 0
        or (rs is not None and not isinstance(rs, str))
        or src not in _OWNER_WAKE_SOURCES
    ):
        return None
    if expected_session_id is not None and cid != expected_session_id:
        return None
    return WaitReviewingMarker(
        cid=cid,
        id=strip_nul_bytes(item_id),
        sid=sid,
        at=at,
        rs=rs,
        src=cast(OwnerWakeSource, src),
    )


def _associated_runs(current: dict[str, str], sid: str) -> dict[str, str]:
    """Return the expiries of pending notices bound to exactly this wait attempt."""
    matches = {}
    for key, value in current.items():
        if key.startswith(TRN_DISPOSITION_PREFIX) and value.startswith("?"):
            expiry, _, binding = value[1:].partition(":")
            if expiry.isdecimal() and binding.partition(":")[0] == sid:
                matches[key] = expiry
    return matches


def begin_wait_send(store: ConversationStore, owner: Conversation, attempt: str) -> bool:
    """Fence this send against a second sender, replacement and succession."""
    sid = owner_wake_stable_id(attempt)
    admitted = False

    def begin(current: dict[str, str]) -> LabelGroupChange:
        nonlocal admitted
        wake = decode_owner_wake_receipt(current)
        spec = decode_wait_spec(current)
        admitted = (
            wake is not None
            and wake.src == "wait"
            and wake.st == "claimed"
            and wake.a == attempt
            and expected_owner_wake_sid(wake) == sid
            and spec is not None
            and spec.id == wake.id
            and spec.session_id == owner.id
            and spec.cancel_gen == owner.cancel_generation
            and spec.archive_rev == owner.archive_revision
            and current.get(WAIT_SEND_KEY) != sid
        )
        if not admitted:
            return LabelGroupChange({}, set())
        # A move drops the wait, but retains these dispositions. Remove the
        # proof of non-delivery in the same locked write that admits the send.
        updates = {k: f"?{expiry}:{sid}" for k, expiry in _associated_runs(current, sid).items()}
        updates[WAIT_SEND_KEY] = sid
        return LabelGroupChange(updates, set())

    store.mutate_label_group(owner.id, CHECKIN_LABEL_PREFIX, begin)
    return admitted


def release_rejected_wait_send(
    store: ConversationStore, session_id: str, sid: str, origin: str
) -> None:
    """Release only on explicit rejection before events admission, never on timeout."""

    def release(current: dict[str, str]) -> LabelGroupChange:
        updates = {
            key: f"?{expiry}:{sid}:{origin}"
            for key, expiry in _associated_runs(current, sid).items()
        }
        return LabelGroupChange(updates, set())

    store.mutate_label_group(session_id, CHECKIN_LABEL_PREFIX, release)


def confirm_wake_turn_started(
    store: ConversationStore,
    session_id: str,
    input_stable_id: str,
    *,
    response_id: str | None = None,
    now: int | None = None,
) -> bool:
    """Confirm an owner-wake or test-run receipt only for its exact ``input_stable_id``."""
    _ = response_id
    if not isinstance(input_stable_id, str) or not _CANONICAL_STABLE_ID_RE.fullmatch(
        input_stable_id
    ):
        return False
    conv = store.get_conversation(session_id)
    if conv is None:
        return False
    labels = conv.labels
    has_wait = WAIT_OWNER_WAKE_KEY in labels
    trn_keys = [key for key in labels if key.startswith(TRN_VERIFY_PREFIX)]
    if not has_wait and not trn_keys:
        return False
    confirmed = False
    confirmed_ts = now if now is not None else now_epoch()
    review_marker: WaitReviewingMarker | None = None
    if has_wait:
        raw_wake = labels.get(WAIT_OWNER_WAKE_KEY)
        receipt = decode_owner_wake_receipt(raw_wake or "")
        if (
            receipt is not None
            and receipt.st in ("claimed", "dispatched", "uncertain")
            and expected_owner_wake_sid(receipt) == input_stable_id
        ):
            spec = decode_wait_spec(labels)
            if spec is not None and spec.id == receipt.id:
                res = store.mutate_wait_owner_wake_fenced(
                    session_id,
                    expected_spec_id=spec.id,
                    expected_cancel_gen=spec.cancel_gen,
                    expected_archive_rev=spec.archive_rev,
                    expected_settled_pos=None,
                    expected_owner_wake_raw=raw_wake,
                    new_owner_wake_raw=None,
                    clear_wait=True,
                )
                if res == "ok":
                    confirmed = True
                    review_marker = WaitReviewingMarker(
                        cid=session_id,
                        id=spec.id,
                        sid=input_stable_id,
                        at=confirmed_ts,
                        rs=labels.get(RUNNING_SINCE_LABEL_KEY),
                        src=receipt.src,
                    )
    matched_trn_keys: set[str] = set()
    first_trn_run: str | None = None
    for key in trn_keys:
        trec = decode_trn_verify_receipt(labels[key])
        if (
            trec is not None
            and trec.st == "awaiting_turn_verify"
            and expected_trn_sid(trec) == input_stable_id
        ):
            matched_trn_keys.add(key)
            if first_trn_run is None and trec.run:
                first_trn_run = trec.run
    if matched_trn_keys:

        def _clear_matched(current: dict[str, str]) -> LabelGroupChange:
            upserts: dict[str, str] = {}
            deletes: set[str] = set()
            for mk in matched_trn_keys:
                raw_marker = current.get(mk)
                dec = decode_trn_verify_receipt(raw_marker) if raw_marker else None
                if (
                    dec is not None
                    and dec.st == "awaiting_turn_verify"
                    and expected_trn_sid(dec) == input_stable_id
                ):
                    deletes.add(mk)
            if deletes:
                disposition = TRN_DISPOSITION_PREFIX + input_stable_id
                if current.get(disposition, "").startswith("?"):
                    upserts[disposition] = current[disposition][1:]
                sync_trn_pending_index(current, upserts, deletes, now=now)
            return LabelGroupChange(upserts, deletes)

        store.mutate_label_group(session_id, CHECKIN_LABEL_PREFIX, _clear_matched)
        confirmed = True
        if review_marker is None and first_trn_run is not None:
            review_marker = WaitReviewingMarker(
                cid=session_id,
                id=first_trn_run,
                sid=input_stable_id,
                at=confirmed_ts,
                rs=labels.get(RUNNING_SINCE_LABEL_KEY),
                src="test_run",
            )
    if review_marker is not None:
        encoded_review = encode_wait_reviewing_marker(review_marker)

        def record_review(current: dict[str, str]) -> LabelGroupChange:
            # A later turn can replace the single reviewing label before the
            # host sees its ACK. Settle each associated run independently.
            updates = _associated_runs(current, input_stable_id)
            updates[WAIT_REVIEWING_KEY] = encoded_review
            return LabelGroupChange(updates, set())

        store.mutate_label_group(session_id, CHECKIN_LABEL_PREFIX, record_review)
    return confirmed


_WIN_ABS_RE = re.compile(r"^[a-zA-Z]:[\\/]|^\\\\[^\\]+\\[^\\]+")
_WIN_DRIVE_REL_RE = re.compile(r"^[a-zA-Z]:(?![\\/])")


def _is_win_path(raw: str) -> bool:
    return bool(_WIN_ABS_RE.match(raw.strip()))


def _is_abs_any(raw: str) -> bool:
    stripped = raw.strip()
    return stripped.startswith("/") or bool(_WIN_ABS_RE.match(stripped))


def _norm_any(raw: str) -> str:
    stripped = raw.strip()
    if _is_win_path(stripped):
        return ntpath.normpath(stripped).replace("/", "\\").lower()
    return posixpath.normpath(stripped).lower()


def _resolve_spec_path(raw_path: str | None, cwd: str | None) -> str | None:
    if not isinstance(raw_path, str):
        return None
    stripped = raw_path.strip()
    if not stripped:
        return None
    if _is_abs_any(stripped):
        return _norm_any(stripped)
    if not isinstance(cwd, str):
        return None
    cwd_stripped = cwd.strip()
    if not _is_abs_any(cwd_stripped):
        return None
    if _WIN_DRIVE_REL_RE.match(stripped):
        return None
    if _is_win_path(cwd_stripped):
        base = ntpath.normpath(cwd_stripped).replace("/", "\\").lower()
        joined = ntpath.normpath(ntpath.join(cwd_stripped, stripped)).replace("/", "\\").lower()
        try:
            common = ntpath.commonpath([base, joined])
        except ValueError:
            return None
        if common != base or joined == base:
            return None
        return joined
    if "\\" in stripped:
        return None
    base = posixpath.normpath(cwd_stripped).lower()
    joined = posixpath.normpath(posixpath.join(cwd_stripped, stripped)).lower()
    try:
        common = posixpath.commonpath([base, joined])
    except ValueError:
        return None
    if common != base or joined == base:
        return None
    return joined


def wait_binding_intact(
    conv: Conversation,
    spec: WaitSpec,
    *,
    eff_host_id: str | None,
    state: WaitState | None = None,
) -> bool:
    """Return ``True`` only while ``conv`` still satisfies ``spec``'s original binding fence."""
    if (
        spec.session_id != conv.id
        or conv.archived
        or is_session_closed(conv.labels, conv.title)
        or conv.cancel_generation != spec.cancel_gen
        or conv.archive_revision != spec.archive_rev
        or eff_host_id != spec.host_id
    ):
        return False
    receipt = decode_owner_wake_receipt(conv.labels)
    if (
        receipt is not None
        and receipt.id == spec.id
        and receipt.st in ("claimed", "dispatched", "uncertain")
    ):
        return True
    declared_running_since = spec.declared_running_since
    if (
        declared_running_since is not None
        and conv.labels.get(RUNNING_SINCE_LABEL_KEY) != declared_running_since
    ):
        return False
    if state is not None and state.id == spec.id and state.settled_pos is not None:
        return conv.next_position == state.settled_pos
    return not (
        state is None
        and declared_running_since is None
        and spec.declared_pos is not None
        and conv.live_status not in ("running", "waiting")
        and conv.next_position != spec.declared_pos
    )


def wait_matches_test_run(spec: WaitSpec, meta: WaitMeta | None, result: RunResult) -> bool:
    """Strict correlation between a declared wait and a host test-run result.

    Shared ``cwd`` never matches on its own; ambiguous or short tokens fail open
    (return ``False``) so legitimate notices are never silently suppressed.
    """
    record_raw = (result.record or "").strip()
    if record_raw and _is_abs_any(record_raw):
        record_is_win = _is_win_path(record_raw)
        norm_record = _norm_any(record_raw)
        path_candidates: list[str | None] = [
            getattr(spec, "path", None),
            getattr(spec, "exit_file", None),
        ]
        for value in path_candidates:
            resolved = _resolve_spec_path(value, spec.cwd)
            if resolved is not None and resolved == norm_record:
                return True
        if len(norm_record) >= 12:
            boundary = re.compile(
                rf"(?<![a-z0-9_./\\:-]){re.escape(norm_record)}(?![a-z0-9_/\\:-]|\.[a-z0-9_/-])"
            )
            for field_val in (
                spec.summary,
                spec.result_hint,
                meta.summary if meta is not None else None,
                meta.result_hint if meta is not None else None,
            ):
                if not isinstance(field_val, str):
                    continue
                haystack = (
                    field_val.replace("/", "\\").lower() if record_is_win else field_val.lower()
                )
                if boundary.search(haystack):
                    return True

    run_token = (result.run or "").strip().lower()
    if len(run_token) >= 6:
        candidates: list[str] = [spec.summary]
        if spec.result_hint:
            candidates.append(spec.result_hint)
        if meta is not None:
            candidates.append(meta.summary)
            if meta.result_hint:
                candidates.append(meta.result_hint)
        for field_name in ("path", "exit_file"):
            value = getattr(spec, field_name, None)
            if isinstance(value, str) and value:
                candidates.append(value)
        pattern = re.compile(rf"(?<![a-z0-9_-]){re.escape(run_token)}(?![a-z0-9_-])")
        for candidate in candidates:
            if pattern.search(candidate.lower()):
                return True
    return False


def build_owner_wait_wake_text(spec: WaitSpec, state: WaitState, meta: WaitMeta | None) -> str:
    """Render the owner-continuation runtime notice; failed waits stay diagnostic-only."""
    summary = strip_nul_bytes(meta.summary if meta is not None else spec.summary)
    hint = meta.result_hint if meta is not None else spec.result_hint
    detail = sanitize_wait_probe_detail(state.status, state.detail)
    lines = [
        f"[System: declared wait {spec.id} ({spec.kind}) {state.status}]",
        f"Summary: {summary}",
        f"Detail: {detail}",
    ]
    if hint:
        lines.append(f"Result hint: {strip_nul_bytes(hint)}")
    if state.status == "failed":
        lines.append(
            "Diagnostic notice only: inspect the failure evidence and decide next steps. "
            "Do not blindly retry the failed command."
        )
    elif state.status == "overdue":
        lines.append("Wait deadline passed; inspect current state before retrying or escalating.")
    else:
        lines.append("The waited-on condition ended; inspect the output and continue your task.")
    return "\n".join(lines)


def build_digest_text(
    items: list[DigestItem],
    *,
    delivery_id: str,
    overflow_count: int = 0,
    escalation_header: str | None = None,
    has_inbox_items: bool = True,
) -> str:
    """Render one structured parent digest keeping every child identity field."""
    lines: list[str] = []
    if escalation_header:
        lines.append(escalation_header.rstrip())
        lines.append("Also completed in same authorization scope:")
    else:
        noun = "item" if len(items) == 1 else "items"
        header = f"[System: child completion digest — {len(items)} {noun} (batch {delivery_id})"
        if has_inbox_items:
            header += ". Call sys_read_inbox to collect.]"
        else:
            header += "]"
        lines.append(header)
    for item in sorted(items, key=lambda row: row.q):
        lines.append(json.dumps(item.as_notice_dict(), ensure_ascii=False, separators=(",", ":")))
    if overflow_count > 0:
        lines.append(
            f"Overflow: {overflow_count} older ordinary completion(s) omitted from this summary; "
            "call sys_read_inbox to collect all stored results."
        )
    return "\n".join(lines)


def build_uncertain_reconciliation_text(items: list[DigestItem], *, delivery_id: str) -> str:
    """Render one read-only reconciliation summary without replaying original wakes."""
    lines = [
        f"[System: uncertain child completion digest reconciliation — batch {delivery_id}. "
        "Call sys_read_inbox to verify.]"
    ]
    for item in sorted(items, key=lambda row: row.q):
        lines.append(json.dumps(item.as_notice_dict(), ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def _digest_items_from_labels(labels: Mapping[str, str]) -> list[tuple[str, str, DigestItem]]:
    rows: list[tuple[str, str, DigestItem]] = []
    for key, raw in labels.items():
        if not key.startswith(CHECKIN_DIGEST_ITEM_PREFIX):
            continue
        item = decode_digest_item(raw)
        if item is not None:
            rows.append((key, raw, item))
    rows.sort(key=lambda entry: entry[2].q)
    return rows


digest_items_from_labels = _digest_items_from_labels


def _recompute_digest_header(
    current: Mapping[str, str],
    upserts: dict[str, str],
    deletes: set[str],
    *,
    due_hint: int | None = None,
    offset_s: int = 0,
    ov_override: dict[str, int] | None = None,
) -> None:
    remaining = {key: value for key, value in current.items() if key not in deletes} | upserts
    items = _digest_items_from_labels(remaining)
    existing_header = decode_digest_header(current.get(CHECKIN_DIGEST_DUE_KEY))
    ov = (
        dict(ov_override)
        if ov_override is not None
        else (dict(existing_header.ov) if existing_header else {})
    )
    ov = {key: count for key, count in ov.items() if count > 0}
    eff_off = offset_s if existing_header is None else existing_header.off
    if not items and not ov:
        upserts.pop(CHECKIN_DIGEST_DUE_KEY, None)
        deletes.add(CHECKIN_DIGEST_DUE_KEY)
        return
    if existing_header is not None and due_hint is None:
        due = existing_header.due
    elif existing_header is not None and due_hint is not None:
        due = min(existing_header.due, due_hint)
    else:
        due = due_hint if due_hint is not None else 0
    header = DigestHeader(
        due=due,
        off=eff_off,
        n=len(items),
        ov=ov,
        unc=any(item.u for _, _, item in items),
    )
    deletes.discard(CHECKIN_DIGEST_DUE_KEY)
    upserts[CHECKIN_DIGEST_DUE_KEY] = encode_digest_header(header)


def _next_digest_seq(current: Mapping[str, str]) -> int:
    try:
        seq = int(current.get(CHECKIN_DIGEST_SEQ_KEY, "0"))
    except ValueError:
        seq = 0
    return max(0, seq) + 1


def enqueue_digest_item(
    store: ConversationStore,
    parent_id: str,
    *,
    child_id: str,
    task_id: str,
    attempt_id: str,
    occurred_at: int,
    outcome: str,
    detail_ref: str,
    cancel_gen: int,
    auth_scope_key: str,
    workspace_id: int,
    window_s: int,
    now: int,
) -> tuple[int, int]:
    """Atomically append one Lane 3 ordinary digest entry without sliding ``due_at``."""
    due_at, offset_s = compute_digest_due_at(workspace_id, parent_id, now, window_s)
    assigned_seq = 0
    effective_due = due_at

    def change(current: dict[str, str]) -> LabelGroupChange:
        nonlocal assigned_seq, effective_due
        assigned_seq = _next_digest_seq(current)
        upserts: dict[str, str] = {CHECKIN_DIGEST_SEQ_KEY: str(assigned_seq)}
        deletes: set[str] = set()
        existing_header = decode_digest_header(current.get(CHECKIN_DIGEST_DUE_KEY))
        ov = dict(existing_header.ov) if existing_header else {}
        all_items = _digest_items_from_labels(current)
        scope_items = [row for row in all_items if row[2].s == auth_scope_key]
        early_flush = (
            len(scope_items) >= CHECKIN_DIGEST_MAX_ITEMS_PER_SCOPE - 1
            or len(all_items) >= CHECKIN_DIGEST_MAX_TOTAL_ITEMS
        )
        if len(scope_items) >= CHECKIN_DIGEST_MAX_ITEMS_PER_SCOPE:
            ov[auth_scope_key] = ov.get(auth_scope_key, 0) + 1
        else:
            item = DigestItem(
                q=assigned_seq,
                c=child_id,
                k=task_id,
                a=attempt_id,
                t=occurred_at,
                o=outcome,
                r=detail_ref,
                g=max(0, cancel_gen),
                s=auth_scope_key,
            )
            upserts[f"{CHECKIN_DIGEST_ITEM_PREFIX}{assigned_seq:x}"] = encode_digest_item(item)
        _recompute_digest_header(
            current,
            upserts,
            deletes,
            due_hint=now if early_flush else due_at,
            offset_s=offset_s,
            ov_override=ov,
        )
        new_header = decode_digest_header(upserts.get(CHECKIN_DIGEST_DUE_KEY))
        effective_due = new_header.due if new_header is not None else due_at
        return LabelGroupChange(upserts, deletes)

    store.mutate_label_group(parent_id, CHECKIN_LABEL_PREFIX, change)
    return assigned_seq, effective_due


def claim_digest_batch(
    store: ConversationStore,
    parent_id: str,
    *,
    auth_scope_key: str,
    delivery_id: str,
    max_seq: int | None = None,
    valid_child_ids: set[str] | None = None,
    parent_cancel_gen: int = 0,
    offset_s: int = 0,
) -> tuple[list[tuple[str, str, DigestItem]], int]:
    """Claim pending entries in one ``auth_scope_key``, dropping cancelled/drained rows."""
    claimed: list[tuple[str, str, DigestItem]] = []
    overflow_count = 0

    def change(current: dict[str, str]) -> LabelGroupChange:
        nonlocal overflow_count
        claimed.clear()
        upserts: dict[str, str] = {}
        deletes: set[str] = set()
        header = decode_digest_header(current.get(CHECKIN_DIGEST_DUE_KEY))
        ov = dict(header.ov) if header else {}
        for key, _raw, item in _digest_items_from_labels(current):
            if item.g < parent_cancel_gen:
                deletes.add(key)
                continue
            if item.s != auth_scope_key:
                continue
            if item.u or item.d is not None:
                continue
            if valid_child_ids is not None and item.c not in valid_child_ids:
                deletes.add(key)
                continue
            if max_seq is not None and item.q > max_seq:
                continue
            updated = replace(item, d=delivery_id)
            encoded = encode_digest_item(updated)
            upserts[key] = encoded
            claimed.append((key, encoded, updated))
        if claimed or ov.get(auth_scope_key, 0) > 0:
            overflow_count = ov.pop(auth_scope_key, 0)
        _recompute_digest_header(
            current,
            upserts,
            deletes,
            due_hint=None,
            offset_s=offset_s,
            ov_override=ov,
        )
        return LabelGroupChange(upserts, deletes)

    store.mutate_label_group(parent_id, CHECKIN_LABEL_PREFIX, change)
    return list(claimed), overflow_count


def settle_digest_batch(
    store: ConversationStore,
    parent_id: str,
    delivery_id: str,
    outcome: DigestSettleOutcome,
    *,
    auth_scope_key: str,
    overflow_count: int = 0,
    workspace_id: int = 0,
    window_s: int = 180,
    now: int = 0,
    preserve_boundary_on_retry: bool = False,
) -> None:
    """Finalize claimed rows for ``delivery_id`` without touching concurrent newer arrivals."""
    next_due, offset_s = compute_digest_due_at(workspace_id, parent_id, now, max(1, window_s))

    def change(current: dict[str, str]) -> LabelGroupChange:
        upserts: dict[str, str] = {}
        deletes: set[str] = set()
        header = decode_digest_header(current.get(CHECKIN_DIGEST_DUE_KEY))
        ov = dict(header.ov) if header else {}
        touched_any = False
        for key, _raw, item in _digest_items_from_labels(current):
            if item.d != delivery_id or item.s != auth_scope_key:
                continue
            touched_any = True
            if outcome == "accepted":
                deletes.add(key)
            elif outcome in ("deferred", "rejected"):
                upserts[key] = encode_digest_item(replace(item, d=None))
            else:
                upserts[key] = encode_digest_item(replace(item, u=True))
        if outcome in ("deferred", "rejected") and overflow_count > 0:
            ov[auth_scope_key] = ov.get(auth_scope_key, 0) + overflow_count
        if touched_any or (outcome in ("deferred", "rejected") and overflow_count > 0):
            # Advance due when remaining items already passed the flushed boundary.
            # When preserving the boundary on retry (e.g. Lane 2 early piggyback),
            # keep remaining ordinary completions aligned to the scheduled grid.
            if outcome == "accepted" or preserve_boundary_on_retry:
                remaining_due = next_due
            else:
                remaining_due = now if now > 0 else None
            _recompute_digest_header(
                current,
                upserts,
                deletes,
                due_hint=remaining_due,
                offset_s=offset_s,
                ov_override=ov,
            )
            if (
                outcome == "accepted" or preserve_boundary_on_retry
            ) and CHECKIN_DIGEST_DUE_KEY in upserts:
                hdr = decode_digest_header(upserts[CHECKIN_DIGEST_DUE_KEY])
                if hdr is not None and now > 0 and hdr.due <= now:
                    upserts[CHECKIN_DIGEST_DUE_KEY] = encode_digest_header(
                        replace(hdr, due=next_due)
                    )
        return LabelGroupChange(upserts, deletes)

    store.mutate_label_group(parent_id, CHECKIN_LABEL_PREFIX, change)


def purge_cancelled_digest_items(
    current: Mapping[str, str], min_cancel_gen: int
) -> LabelGroupChange:
    """Build an atomic label-group change deleting cancelled digest rows and TRN markers."""
    upserts: dict[str, str] = {}
    deletes: set[str] = set()
    removed_trn = False
    for key, value in current.items():
        if key.startswith(TRN_VERIFY_PREFIX):
            deletes.add(key)
            removed_trn = True
        elif key.startswith(TRN_DISPOSITION_PREFIX) and value.startswith("?"):
            upserts[key] = value[1:]
    if removed_trn or TRN_PENDING_INDEX_KEY in current:
        sync_trn_pending_index(current, upserts, deletes)
    removed_any = False
    for key, _raw, item in _digest_items_from_labels(current):
        if item.g < min_cancel_gen:
            deletes.add(key)
            removed_any = True
    if removed_any:
        _recompute_digest_header(current, upserts, deletes)
    return LabelGroupChange(upserts, deletes)


def reconcile_uncertain_digest_items(
    store: ConversationStore,
    parent_id: str,
    *,
    transcript_stable_ids: Iterable[str],
    drained_child_ids: set[str] | None = None,
) -> list[DigestItem]:
    """Delete uncertain rows confirmed delivered/drained; return remaining unresolved rows."""
    seen_stable = set(transcript_stable_ids)
    unresolved: list[DigestItem] = []

    def change(current: dict[str, str]) -> LabelGroupChange:
        unresolved.clear()
        upserts: dict[str, str] = {}
        deletes: set[str] = set()
        for key, _raw, item in _digest_items_from_labels(current):
            if not item.u and item.d is None:
                continue
            marker_legacy = f"checkin-digest:{item.d}" if item.d else None
            marker_hex = digest_stable_id(item.d) if item.d else None
            if (
                (marker_legacy and marker_legacy in seen_stable)
                or (marker_hex and marker_hex in seen_stable)
                or (drained_child_ids is not None and item.c in drained_child_ids)
            ):
                deletes.add(key)
            else:
                if not item.u:
                    upserts[key] = encode_digest_item(replace(item, u=True))
                unresolved.append(replace(item, u=True))
        if deletes or upserts:
            _recompute_digest_header(current, upserts, deletes)
        return LabelGroupChange(upserts, deletes)

    store.mutate_label_group(parent_id, CHECKIN_LABEL_PREFIX, change)
    return list(unresolved)


def list_digest_scopes(labels: Mapping[str, str]) -> list[str]:
    """Return sorted distinct ``auth_scope_key`` values currently buffered."""
    header = decode_digest_header(labels.get(CHECKIN_DIGEST_DUE_KEY))
    scopes = {
        item.s for _, _, item in _digest_items_from_labels(labels) if not item.u and item.d is None
    }
    if header is not None:
        scopes.update(key for key in header.ov if key != "_total")
    return sorted(scopes)


def new_attempt_id(prefix: str) -> str:
    """Mint a short unique attempt or delivery identifier."""
    return f"{prefix}:{secrets.token_hex(4)}"
