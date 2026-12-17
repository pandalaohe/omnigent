"""Parent-session rotation settings and fresh context-round observations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy.exc import SQLAlchemyError

from omnigent.errors import StaleCursorError
from omnigent.server.child_context_pressure import (
    ChildContextSignal,
    is_manageable_child,
    observe_child_context,
)
from omnigent.server.schemas import AutoRotationStatus, RotationRequestState
from omnigent.server.session_collab import collab_owner_for
from omnigent.server.user_preferences_store import SESSION_COLLAB_NAMESPACE, _parse_collab_settings
from omnigent.stores.conversation_store import (
    COMPACTION_COUNT_CAP,
    ROTATE_REQUESTED_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    CompactionStats,
    ConversationNotFoundError,
    LabelGroupChange,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore

logger = logging.getLogger(__name__)
AUTO_ROTATION_LABEL_KEYS = {
    "enabled": "omnigent.auto_rotation",
    "compactions": "omnigent.auto_rotation.compactions",
    "remaining_pct": "omnigent.auto_rotation.remaining_pct",
}
AUTO_ROTATION_STATE_PREFIX = "omnigent.auto_rotation_state."
FRESH_ROUND_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}fresh_round"
NOTICED_COUNT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}noticed_count"
INFERRED_COMPACTIONS_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}inferred_compactions"
INJECTED_REVISION_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}injected_revision"
ATTEMPT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}attempt"
INJECTED_ATTEMPT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}injected_attempt"
INJECTED_AT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}injected_at"
FAILED_ATTEMPT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}failed_attempt"
ATTEMPT_ITEM_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}attempt_item"
ATTEMPT_COMPACTIONS_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}attempt_compactions"
DRAFT_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}draft_may_remain"
COMPACTIONS_AFTER_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}compactions_after"
RECONCILED_CLEAR_LABEL_KEY = f"{AUTO_ROTATION_STATE_PREFIX}reconciled_clear"
STAR_LIST_COMPACTION_MARKER_KEY = "omnigent.attention.star_list_compaction_marker"
_TOKEN_DROP_HARNESSES = frozenset({"antigravity-native", "ag-acp", "pi"})


def rotation_attempt(labels: Mapping[str, str], revision: int | str) -> str:
    """Identify an attempt independently of the session's archive lifecycle."""
    return f"{revision}:{labels.get(ATTEMPT_LABEL_KEY, '')}"


def attempt_failed(conv: Conversation) -> bool:
    return conv.labels.get(FAILED_ATTEMPT_LABEL_KEY) == rotation_attempt(
        conv.labels, conv.archive_revision
    )


def rotation_injected(conv: Conversation) -> bool:
    """An unconfirmed injection must be reconciled before issuing another attempt."""
    if conv.labels.get(INJECTED_ATTEMPT_LABEL_KEY) == rotation_attempt(
        conv.labels, conv.archive_revision
    ):
        return True
    injected = _label_int(conv.labels.get(INJECTED_REVISION_LABEL_KEY))
    return (
        not conv.labels.get(ATTEMPT_LABEL_KEY)
        and injected is not None
        and injected >= conv.archive_revision
    )


def rotation_request_state(conv: Conversation) -> RotationRequestState | None:
    """Describe the current request; failures read as the server's failure notice does."""
    current = conv.labels.get(ROTATE_REQUESTED_LABEL_KEY) == str(conv.archive_revision)
    if not current or conv.labels.get(SUCCEEDED_BY_LABEL_KEY):
        return None
    if not attempt_failed(conv):
        return "requested"
    if conv.labels.get(DRAFT_LABEL_KEY):
        return "draft_may_remain"
    return "unconfirmed" if rotation_injected(conv) else "failed"


def _label_int(value: str | None, minimum: int = 0, maximum: int | None = None) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if number >= minimum and (maximum is None or number <= maximum) else None


def compaction_point(conv: Conversation, harness: str | None) -> int | None:
    """Prefer the reported limit, then the harness's window fallback."""
    limit = _label_int(conv.labels.get("omnigent.last_auto_compact_token_limit"), 1)
    if limit is not None:
        return limit
    window = _label_int(conv.labels.get("omnigent.last_context_window"), 1)
    if window is not None and harness in {"pi", "pi-native"} and window > 32768:
        return window - 16384
    return window


def _round_compaction_stats(conv: Conversation, store: ConversationStore) -> CompactionStats:
    baseline = conv.labels.get(COMPACTIONS_AFTER_LABEL_KEY)
    if not baseline:
        return store.get_compaction_stats(conv.id)
    epoch, _, item_id = baseline.partition(":")
    try:
        items = store.list_items(
            conv.id, before=item_id, order="desc", type="compaction", limit=COMPACTION_COUNT_CAP
        ).data
    except StaleCursorError:
        # A deleted baseline item still marks a round boundary in time.
        boundary = _label_int(epoch) or 0
        items = [
            item
            for item in store.list_items(
                conv.id, order="desc", type="compaction", limit=COMPACTION_COUNT_CAP
            ).data
            if item.created_at > boundary
        ]
    return CompactionStats(len(items), max((item.created_at for item in items), default=None))


def auto_rotation_for(
    conv: Conversation,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    prefs_store: SqlAlchemyUserPreferencesStore | None = None,
) -> AutoRotationStatus:
    """Resolve defaults and overrides; a failed read never makes a session due."""
    from omnigent.server.routes._sessions.helpers import _resolve_harness
    from omnigent.server.routes.sessions.routes_succession import _ROTATION_NATIVE_HARNESSES

    status = AutoRotationStatus(
        eligible=False,
        ineligible_reason="harness",
        harness=None,
        sources=dict.fromkeys(AUTO_ROTATION_LABEL_KEYS, "default"),
        approximate=[],
        rotation_pending=bool(conv.labels.get(ROTATE_REQUESTED_LABEL_KEY)),
        rotation_request=rotation_request_state(conv),
    )
    try:
        harness = _resolve_harness(conv)
        status.harness = harness
        reason: Literal["not_top_level", "archived", "harness"] | None = None
        if conv.parent_conversation_id is not None:
            reason = "not_top_level"
        elif conv.archived:
            reason = "archived"
        elif harness not in _ROTATION_NATIVE_HARNESSES:
            reason = "harness"
        status.ineligible_reason = reason
        status.eligible = reason is None
        raw: dict[str, Any] = {}
        if prefs_store is not None:
            owner = collab_owner_for(conv, conversation_store, permission_store)
            envelope = prefs_store.get(owner)
            settings = envelope.get("settings", {}) if isinstance(envelope, dict) else {}
            namespace = settings.get(SESSION_COLLAB_NAMESPACE, {})
            if isinstance(namespace, dict):
                raw = namespace
        defaults = _parse_collab_settings(raw)
        for key, json_key, field, upper in (
            ("enabled", "autoRotationEnabled", "enabled", None),
            ("compactions", "autoRotationCompactions", "compactions_setting", 20),
            ("remaining_pct", "autoRotationRemainingPct", "remaining_pct_setting", 90),
        ):
            default = getattr(defaults, f"auto_rotation_{key}")
            label = conv.labels.get(AUTO_ROTATION_LABEL_KEYS[key])
            override = (
                (label == "on" if label in {"on", "off"} else None)
                if upper is None
                else _label_int(label, 1, upper)
            )
            user_value = raw.get(json_key)
            valid_user = (
                type(user_value) is bool
                if upper is None
                else type(user_value) is int and 1 <= user_value <= upper
            )
            setattr(status, field, default if override is None else override)
            status.sources[key] = (
                "session" if override is not None else "user" if valid_user else "default"
            )
        point = compaction_point(conv, harness)
        tokens = _label_int(conv.labels.get("omnigent.last_context_tokens"))
        if point is not None and tokens is not None:
            status.remaining_pct = 100 * max(0, point - tokens) // point
        if harness == "pi":
            status.approximate.append("usage")
        if (
            harness == "antigravity-native"
            or _label_int(conv.labels.get("omnigent.last_auto_compact_token_limit"), 1) is None
        ):
            status.approximate.append("compaction_point")
        if (
            harness in {"pi", "antigravity-native", "ag-acp"}
            or "omnigent.import.source" in conv.labels
        ):
            status.approximate.append("compactions")
        if harness == "antigravity-native":
            status.compactions = _label_int(conv.labels.get(INFERRED_COMPACTIONS_LABEL_KEY)) or 0
            status.round_marker = status.compactions
        elif harness == "ag-acp":
            stats = _round_compaction_stats(conv, conversation_store)
            inferred = _label_int(conv.labels.get(INFERRED_COMPACTIONS_LABEL_KEY)) or 0
            if stats.count >= inferred and stats.count > 0:
                status.compactions = stats.count
                status.round_marker = (stats.last_compaction_at or 0) * 1_000_000
            else:
                status.compactions = inferred
                status.round_marker = inferred
        else:
            stats = _round_compaction_stats(conv, conversation_store)
            status.compactions = stats.count
            status.round_marker = (stats.last_compaction_at or 0) * 1_000_000
        status.due = (
            status.eligible
            and status.enabled
            and status.compactions >= status.compactions_setting
            and _label_int(conv.labels.get(FRESH_ROUND_LABEL_KEY)) == status.round_marker
            and status.remaining_pct is not None
            and status.remaining_pct <= status.remaining_pct_setting
            and (not status.rotation_pending or attempt_failed(conv))
            and not conv.labels.get(DRAFT_LABEL_KEY)
            and not rotation_injected(conv)
            and not conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
        )
    except Exception:
        logger.warning("Could not read auto-rotation state for %s", conv.id, exc_info=True)
        status.enabled = False
        status.due = False
    return status


def record_auto_rotation_usage(
    session_id: str,
    context_patch: Mapping[str, object],
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    prefs_store: SqlAlchemyUserPreferencesStore | None = None,
    conv: Conversation | None = None,
    *,
    label_updates: dict[str, str] | None = None,
    on_compaction: Callable[[Conversation], Any] | None = None,
    child_signals: list[ChildContextSignal] | None = None,
) -> tuple[dict[str, object], AutoRotationStatus | None]:
    """Persist context and infer the round from the prior reading in one transaction."""
    from omnigent.server.routes._sessions.helpers import _resolve_harness
    from omnigent.server.routes.sessions.routes_succession import _ROTATION_NATIVE_HARNESSES

    if conv is None:
        conv = conversation_store.get_conversation(session_id)
    if conv is None:
        raise ConversationNotFoundError(session_id)
    eligibility_read_failed = False
    rotation_observed = False
    compaction_detected = False
    observed_child_signals: list[ChildContextSignal] = []
    child_compaction_stats: Any = None
    child_tokens = context_patch.get("context_tokens")
    if is_manageable_child(conv) and type(child_tokens) is int and child_tokens >= 0:
        try:
            child_compaction_stats = conversation_store.get_compaction_stats(session_id)
        except Exception:
            logger.warning(
                "Could not read child compaction stats for %s", session_id, exc_info=True
            )

    def observe(current: dict[str, str], context_change: LabelGroupChange) -> LabelGroupChange:
        nonlocal eligibility_read_failed, rotation_observed, compaction_detected
        nonlocal observed_child_signals
        compaction_detected = False
        updates = dict(label_updates or {}) | context_change.upserts
        deletes = set(context_change.deletes)
        labels = {key: value for key, value in current.items() if key not in deletes} | updates
        if conv.archived:
            return LabelGroupChange(updates, deletes)
        if conv.parent_conversation_id is not None:
            child_updates, child_deletes, signals = observe_child_context(
                conv,
                current,
                labels,
                compaction_stats=child_compaction_stats,
                tokens_observed="omnigent.last_context_tokens" in context_change.upserts,
            )
            updates.update(child_updates)
            deletes.update(child_deletes)
            observed_child_signals = signals
            return LabelGroupChange(updates, deletes)
        try:
            harness = _resolve_harness(conv)
        except Exception:
            logger.warning(
                "Could not read auto-rotation harness for %s", session_id, exc_info=True
            )
            return LabelGroupChange(updates, deletes)

        # Lift token-drop / pi round-compaction detection above auto-rotation
        # eligibility and enabled checks so post-compaction star lists still fire
        # even when auto-rotation is off or ineligible.
        latest_for_check = replace(conv, labels=labels)
        token_dropped = False
        if harness in _TOKEN_DROP_HARNESSES:
            point = compaction_point(latest_for_check, harness)
            before = _label_int(current.get("omnigent.last_context_tokens"))
            after = _label_int(labels.get("omnigent.last_context_tokens"))
            if (
                point is not None
                and before is not None
                and after is not None
                and before * 2 >= point
                and after * 2 < before
            ):
                token_dropped = True
                compaction_detected = True
            if harness == "pi" and on_compaction is not None:
                try:
                    stats = _round_compaction_stats(latest_for_check, conversation_store)
                except SQLAlchemyError:
                    stats = None
                if stats is not None and stats.count > 0:
                    marker = f"{stats.count}:{stats.last_compaction_at or 0}"
                    if current.get(STAR_LIST_COMPACTION_MARKER_KEY) != marker:
                        updates[STAR_LIST_COMPACTION_MARKER_KEY] = marker
                        compaction_detected = True

        if harness not in _ROTATION_NATIVE_HARNESSES:
            return LabelGroupChange(updates, deletes)
        status = auto_rotation_for(
            latest_for_check, conversation_store, permission_store, prefs_store
        )
        if not status.eligible or not status.enabled:
            return LabelGroupChange(updates, deletes)
        rotation_observed = True
        try:
            current_conv = conversation_store.get_conversation(session_id)
        except SQLAlchemyError:
            eligibility_read_failed = True
            logger.warning(
                "Could not read auto-rotation eligibility for %s", session_id, exc_info=True
            )
            return LabelGroupChange(updates, deletes)
        if current_conv is None:
            raise ConversationNotFoundError(session_id)
        latest = replace(current_conv, labels=labels)
        status = auto_rotation_for(latest, conversation_store, permission_store, prefs_store)
        if not status.eligible or not status.enabled:
            return LabelGroupChange(updates, deletes)
        if status.harness in {"antigravity-native", "ag-acp"} and token_dropped:
            inferred = (_label_int(current.get(INFERRED_COMPACTIONS_LABEL_KEY)) or 0) + 1
            updates[INFERRED_COMPACTIONS_LABEL_KEY] = str(inferred)
            if status.harness == "antigravity-native" or inferred > status.compactions:
                status.compactions = inferred
                status.round_marker = inferred
        if (
            status.remaining_pct is not None
            and status.remaining_pct > status.remaining_pct_setting
            and _label_int(current.get(FRESH_ROUND_LABEL_KEY)) != status.round_marker
        ):
            updates[FRESH_ROUND_LABEL_KEY] = str(status.round_marker)
        return LabelGroupChange(updates, deletes)

    from omnigent.server.routes._sessions.context_readings import persist_context_reading

    payload = persist_context_reading(
        conversation_store, session_id, context_patch, observer=observe
    )
    if child_signals is not None:
        child_signals.extend(observed_child_signals)
    reloaded: Conversation | None = None
    if compaction_detected and on_compaction is not None:
        try:
            reloaded = conversation_store.get_conversation(session_id)
            target_conv = reloaded or conv
            if target_conv.parent_conversation_id is None and not target_conv.archived:
                on_compaction(target_conv)
        except Exception:
            logger.warning(
                "Could not handle inferred compaction for %s", session_id, exc_info=True
            )
    if eligibility_read_failed or not rotation_observed:
        return payload, None
    try:
        if reloaded is None:
            reloaded = conversation_store.get_conversation(session_id)
        if reloaded is not None:
            return payload, auto_rotation_for(
                reloaded, conversation_store, permission_store, prefs_store
            )
    except Exception:
        logger.warning("Could not observe auto-rotation context for %s", session_id, exc_info=True)
    return payload, None
