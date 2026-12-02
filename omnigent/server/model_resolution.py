"""Shared catalog evidence for saved model reference resolution."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from omnigent.calling_defaults import CallingResolution, _catalog_model_ids
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.member_snapshot import (
    MEMBER_LABEL_PREFIX,
    MEMBER_LABEL_VALUE_MAX_CHARS,
    MEMBER_UNAVAILABLE_MODEL_MISSING,
    encode_member_entry,
    parse_member_entry,
)
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.models.model_reference import (
    ALIASES_NAMESPACE,
    ModelResolution,
    ProviderGroups,
    alias_pairs,
    canonical_model,
    equivalent_ids,
    provider_groups,
    resolve_saved_model,
)
from omnigent.server.json_labels import decode_json_labels, encode_json_labels

RESOLUTION_LABEL = "omnigent.model_resolution"
LAUNCHED_MODEL_LABEL = "omnigent.launched_model"
_logger = logging.getLogger(__name__)


def resolution_labels(notes: Sequence[dict[str, str]]) -> dict[str, str]:
    return encode_json_labels(RESOLUTION_LABEL, list(notes)) if notes else {}


def _is_member_setting(note: Mapping[str, Any]) -> bool:
    setting = note.get("setting")
    return isinstance(setting, str) and setting.startswith("member:")


def _resolution_label_keys(labels: Mapping[str, str]) -> list[str]:
    return [
        key for key in labels if key == RESOLUTION_LABEL or key.startswith(f"{RESOLUTION_LABEL}.")
    ]


def clear_session_resolution_labels(
    labels: Mapping[str, str] | None,
) -> tuple[dict[str, str], list[str]]:
    """Drop session-level resolution notes while preserving member:* notes.

    :returns: ``(labels_to_set, keys_to_delete)`` to persist the cleaned notes.
    """
    if not labels:
        return {}, []
    existing_keys = _resolution_label_keys(labels)
    if not existing_keys:
        return {}, []
    existing_notes = notes_from_labels(labels)
    remaining = [note for note in existing_notes if _is_member_setting(note)]
    if len(remaining) == len(existing_notes) and existing_notes:
        return {}, []
    encoded = resolution_labels(remaining)
    to_delete = [key for key in existing_keys if key not in encoded]
    return encoded, to_delete


def mutate_session_resolution_notes(
    conversations: Any,
    session_id: str,
    transform: Callable[[list[dict[str, str]]], list[dict[str, str]]],
) -> dict[str, str]:
    """Atomically rewrite the ``omnigent.model_resolution*`` label group.

    Uses ``conversations.mutate_label_group`` so chunk deletes and upserts land
    in one serialized transaction against live member:* notes, preventing half-
    deleted chunk manifests or clobbered concurrent member updates.
    """
    from omnigent.stores.conversation_store import LabelGroupChange

    mutate_group = getattr(conversations, "mutate_label_group", None)
    if callable(mutate_group):

        def _change(current: dict[str, str]) -> LabelGroupChange:
            existing_keys = _resolution_label_keys(current)
            existing_notes = notes_from_labels(current)
            next_notes = transform(list(existing_notes))
            if next_notes == existing_notes and (bool(existing_notes) or not existing_keys):
                return LabelGroupChange(upserts={}, deletes=set())
            encoded = resolution_labels(next_notes)
            deletes = {key for key in existing_keys if key not in encoded}
            return LabelGroupChange(upserts=encoded, deletes=deletes)

        result = mutate_group(session_id, RESOLUTION_LABEL, _change)
        return dict(result) if isinstance(result, Mapping) else {}
    return {}


def usable_catalog(record: Mapping[str, Any] | None) -> frozenset[str] | None:
    """An absent, empty or failed catalog cannot establish a model's absence."""
    if not record or record.get("error"):
        return None
    rows = record.get("models")
    if not isinstance(rows, list) or not rows:
        return None
    ids = frozenset(_catalog_model_ids([row for row in rows if isinstance(row, Mapping)]))
    return ids or None


def read_provider_groups(store: Any, owner: str) -> ProviderGroups:
    if store is None:
        return {}
    try:
        envelope = store.get(owner)
        value = (envelope or {}).get("settings", {}).get(ALIASES_NAMESPACE, {"pairs": []})
        return provider_groups(alias_pairs(value))
    except Exception:
        _logger.warning("Could not read model provider aliases for %s", owner, exc_info=True)
        return {}


def resolve_catalog_model(
    saved: str,
    catalog: frozenset[str] | None,
    groups: ProviderGroups,
    harness: str | None,
    *,
    allow_substitution: bool = False,
    agent_controls: Mapping[str, Any] | None = None,
) -> ModelResolution:
    mapped = saved
    if harness:
        from omnigent.agent_controls import effective_controls

        mapped = effective_controls(harness, agent_controls, provider_groups=groups).map_model(
            saved
        )
    result = resolve_saved_model(
        mapped,
        catalog,
        groups,
        allow_substitution=allow_substitution,
    )
    if mapped != saved:
        if result.outcome == "missing":
            # A stale rule must not replace a usable selection with a model the
            # agent cannot start. Keep the original request and its provenance
            # so a later resume does not immediately apply the same rule again.
            original = resolve_saved_model(
                saved,
                catalog,
                groups,
                allow_substitution=allow_substitution,
            )
            return replace(original, saved=saved, outcome="fallback", attempted=mapped)
        return replace(result, saved=saved, outcome="mapped", target=mapped)
    return replace(result, saved=saved)


def _fallback_reason(attempted: str | None, reason: str | None) -> str | None:
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    if attempted:
        return f"{attempted} is not in this host's model catalog."
    return None


@dataclass(frozen=True)
class ResolutionNote:
    setting: str
    saved: str
    model: str
    outcome: str
    host: str
    attempted: str | None = None
    reason: str | None = None
    target: str | None = None

    def payload(self) -> dict[str, str]:
        data = {
            "setting": self.setting,
            "saved": self.saved,
            "model": self.model,
            "outcome": self.outcome,
            "host": self.host,
        }
        if self.target and self.target != self.model:
            data["target"] = self.target
        if self.attempted:
            data["attempted"] = self.attempted
        if self.reason:
            data["reason"] = self.reason
        return data

    def warning(self) -> str:
        if self.outcome == "missing":
            return (
                f"{self.saved} is not in this host's model catalog; "
                "passing it to the host unchanged."
            )
        if self.outcome == "fallback":
            target = f" to {self.attempted}" if self.attempted else ""
            suffix = (
                f" ({self.reason})"
                if self.reason
                else " because the mapped model is not available on this host"
            )
            return f"Mapping {self.saved}{target} failed{suffix}; keeping {self.model}."
        return f"{self.saved} resolved to {self.model} on this host."


@dataclass
class ResolutionContext:
    host: str
    records: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    groups: ProviderGroups = field(default_factory=dict)
    notes: list[ResolutionNote] = field(default_factory=list)
    controls: Mapping[str, Any] | None = None
    prior_fallback_notes: Mapping[tuple[str, str, str], tuple[str | None, str | None]] = field(
        default_factory=dict
    )
    prior_mapped_notes: Mapping[tuple[str, str, str], Mapping[str, str]] = field(
        default_factory=dict
    )

    def _lookup_prior_mapped(
        self, normalized_setting: str, saved: str
    ) -> Mapping[str, str] | None:
        if not self.prior_mapped_notes:
            return None
        candidates: list[str] = list(equivalent_ids(saved, self.groups))
        if self.groups:
            canon = canonical_model(saved, self.groups)
            if canon not in candidates:
                candidates.append(canon)
        for cand in candidates:
            hit = self.prior_mapped_notes.get((normalized_setting, self.host, cand))
            if hit is not None:
                return hit
        if normalized_setting == "session":
            candidate_set = set(candidates)
            for (setting, _host, key_model), note in self.prior_mapped_notes.items():
                if setting == "session" and key_model in candidate_set:
                    return note
        return None

    def is_prior_selection(self, setting: str, saved: str) -> bool:
        normalized_setting = setting if setting.startswith("member:") else "session"
        return (
            normalized_setting,
            self.host,
            saved,
        ) in self.prior_fallback_notes or self._lookup_prior_mapped(
            normalized_setting, saved
        ) is not None

    def keep_original(
        self,
        harness: str | None,
        saved: str,
        setting: str,
        *,
        attempted: str | None = None,
        reason: str | None = None,
    ) -> ModelResolution:
        """Keep one unmapped selection and replace any contradictory note."""
        result = resolve_saved_model(
            saved,
            usable_catalog(self.records.get(harness or "")),
            self.groups,
        )
        self.notes = [
            note for note in self.notes if not (note.setting == setting and note.host == self.host)
        ]
        note = ResolutionNote(
            setting,
            saved,
            result.model,
            "fallback",
            self.host,
            attempted=attempted,
            reason=_fallback_reason(attempted, reason),
        )
        self.notes.append(note)
        return replace(result, saved=saved, outcome="fallback", attempted=attempted)

    def resolve(self, harness: str | None, saved: str, setting: str) -> ModelResolution:
        normalized_setting = setting if setting.startswith("member:") else "session"
        prior_fallback = self.prior_fallback_notes.get((normalized_setting, self.host, saved))
        if prior_fallback is not None:
            prior_attempted, prior_reason = prior_fallback
            current_target = saved
            if harness:
                from omnigent.agent_controls import effective_controls

                current_target = effective_controls(
                    harness, self.controls, provider_groups=self.groups
                ).map_model(saved)
            if (prior_attempted is None and current_target != saved) or (
                prior_attempted is not None and current_target == prior_attempted
            ):
                return self.keep_original(
                    harness,
                    saved,
                    setting,
                    attempted=prior_attempted
                    or (current_target if current_target != saved else None),
                    reason=prior_reason,
                )
        prior_mapped = self._lookup_prior_mapped(normalized_setting, saved)
        if prior_mapped is not None:
            prior_saved = str(prior_mapped.get("saved") or saved)
            prior_target = str(prior_mapped.get("target") or prior_mapped.get("model") or saved)
            result = resolve_saved_model(
                saved,
                usable_catalog(self.records.get(harness or "")),
                self.groups,
            )
            if result.model != saved:
                note = ResolutionNote(
                    setting,
                    prior_saved,
                    result.model,
                    "mapped",
                    self.host,
                    target=prior_target,
                )
                if note not in self.notes:
                    self.notes.append(note)
            return replace(result, saved=prior_saved, outcome="mapped", target=prior_target)
        result = resolve_catalog_model(
            saved,
            usable_catalog(self.records.get(harness or "")),
            self.groups,
            harness,
            agent_controls=self.controls,
        )
        if result.model != saved or result.outcome in {"missing", "fallback"}:
            note = ResolutionNote(
                setting,
                saved,
                result.model,
                result.outcome,
                self.host,
                attempted=result.attempted,
                reason=_fallback_reason(result.attempted, None)
                if result.outcome == "fallback"
                else None,
                target=result.target,
            )
            if note not in self.notes:
                self.notes.append(note)
        return result

    def labels(self) -> dict[str, str]:
        return resolution_labels([note.payload() for note in self.notes])

    def apply_default(self, resolution: CallingResolution, saved: str | None) -> CallingResolution:
        if resolution.model is None and saved:
            evidence = self.resolve(resolution.harness, saved, "agent_default")
            resolution = replace(
                resolution,
                model=evidence.model if evidence.model != saved else None,
                model_resolution=evidence,
            )
        return replace(resolution, notes=tuple(note.payload() for note in self.notes))

    def warnings(self) -> list[str]:
        return [
            note.warning()
            for note in self.notes
            if note.outcome in {"substituted", "missing", "fallback"}
        ]


async def resolution_context(
    *,
    host: str | None,
    owner: str,
    preferences: Any = None,
    catalogs: Any = None,
    prior_fallback_notes: Mapping[tuple[str, str, str], tuple[str | None, str | None]]
    | None = None,
    prior_mapped_notes: Mapping[tuple[str, str, str], Mapping[str, str]] | None = None,
    prior_labels: Mapping[str, str] | None = None,
) -> ResolutionContext:
    groups = await asyncio.to_thread(read_provider_groups, preferences, owner)
    records = await asyncio.to_thread(catalogs.list, [host]) if host and catalogs else []
    controls_doc: Mapping[str, Any] | None = None
    read_controls = getattr(preferences, "read_agent_controls", None)
    if callable(read_controls):
        loaded = await asyncio.to_thread(read_controls, owner)
        if isinstance(loaded, tuple) and len(loaded) == 2:
            raw_controls, unreadable = loaded
            if not unreadable and isinstance(raw_controls, Mapping):
                controls_doc = raw_controls
    resolved_fallbacks = (
        prior_fallback_notes
        if prior_fallback_notes is not None
        else (prior_fallback_selections(prior_labels) if prior_labels else {})
    )
    resolved_mapped = (
        prior_mapped_notes
        if prior_mapped_notes is not None
        else (prior_mapped_selections(prior_labels, groups) if prior_labels else {})
    )
    return ResolutionContext(
        host or "",
        {row["harness"]: row for row in records},
        groups,
        controls=controls_doc,
        prior_fallback_notes=resolved_fallbacks,
        prior_mapped_notes=resolved_mapped,
    )


def prior_mapped_selections(
    labels: Mapping[str, str],
    groups: ProviderGroups | None = None,
) -> dict[tuple[str, str, str], dict[str, str]]:
    """Index prior mapped selections (including target and alias forms) to prevent chains."""
    mapped: dict[tuple[str, str, str], dict[str, str]] = {}
    for note in notes_from_labels(labels):
        if (
            note.get("outcome") != "mapped"
            or not isinstance(note.get("model"), str)
            or not isinstance(note.get("saved"), str)
            or not isinstance(note.get("host"), str)
            or not isinstance(note.get("setting"), str)
        ):
            continue
        setting = note["setting"] if note["setting"].startswith("member:") else "session"
        host = note["host"]
        candidates: list[str] = []
        for raw in (note["model"], note.get("target")):
            if isinstance(raw, str) and raw.strip():
                stripped = raw.strip()
                if stripped not in candidates:
                    candidates.append(stripped)
                if groups:
                    canon = canonical_model(stripped, groups)
                    if canon not in candidates:
                        candidates.append(canon)
        for key_model in candidates:
            mapped[(setting, host, key_model)] = dict(note)
    return mapped


def prior_fallback_selections(
    labels: Mapping[str, str],
) -> dict[tuple[str, str, str], tuple[str | None, str | None]]:
    """Index prior failed mappings so stale rules do not re-apply to the restored model."""
    fallbacks: dict[tuple[str, str, str], tuple[str | None, str | None]] = {}
    for note in notes_from_labels(labels):
        if (
            note.get("outcome") != "fallback"
            or not isinstance(note.get("model"), str)
            or not isinstance(note.get("saved"), str)
            or not isinstance(note.get("host"), str)
            or not isinstance(note.get("setting"), str)
        ):
            continue
        setting = note["setting"] if note["setting"].startswith("member:") else "session"
        raw_attempted = note.get("attempted")
        attempted = (
            raw_attempted.strip()
            if isinstance(raw_attempted, str) and raw_attempted.strip()
            else None
        )
        raw_reason = note.get("reason")
        reason = raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
        fallbacks[(setting, note["host"], note["model"])] = (attempted, reason)
    return fallbacks


async def resolve_session_model(
    conversation: Any,
    *,
    conversations: Any,
    permissions: Any = None,
    agents: Any = None,
    agent_cache: Any = None,
    preferences: Any = None,
    catalogs: Any = None,
) -> Any:
    """Resolve effective model ids at the shared create/resume boundary."""
    from omnigent.server.routes._sessions.helpers import (
        _resolve_harness_impl,
        _resolve_llm_model,
        effective_host_id,
    )
    from omnigent.server.session_collab import collab_owner_for

    if not conversation.agent_id:
        return conversation
    session_host = conversation.host_id
    if (
        session_host is None
        and getattr(conversation, "parent_conversation_id", None) is not None
        and callable(getattr(conversations, "get_conversation", None))
    ):
        session_host = await asyncio.to_thread(effective_host_id, conversations, conversation)
    has_members = any(key.startswith(MEMBER_LABEL_PREFIX) for key in conversation.labels)
    if not session_host and not has_members and not conversation.model_override:
        return conversation
    owner = await asyncio.to_thread(collab_owner_for, conversation, conversations, permissions)
    prior_fallbacks = prior_fallback_selections(conversation.labels)

    context = await resolution_context(
        host=session_host,
        owner=owner,
        preferences=preferences,
        catalogs=catalogs,
        prior_fallback_notes=prior_fallbacks,
        prior_labels=conversation.labels,
    )
    harness = await asyncio.to_thread(
        _resolve_harness_impl,
        conversation,
        agent_store=agents,
        agent_cache=agent_cache,
        preserve_acp_namespace=True,
    )
    saved = conversation.model_override or await asyncio.to_thread(
        _resolve_llm_model, conversation, agent_store=agents, agent_cache=agent_cache
    )
    session_resolved_model: str | None = None
    if saved and (session_host or conversation.model_override):
        result = context.resolve(harness, saved, "session")
        session_resolved_model = result.model
        if result.model != saved:
            await asyncio.to_thread(
                conversations.update_conversation, conversation.id, model_override=result.model
            )
            conversation.model_override = result.model

    contexts: dict[str, ResolutionContext] = {session_host: context} if session_host else {}
    if not session_host and context.notes:
        contexts[""] = context
    labels = {}
    for key, raw in conversation.labels.items():
        if not key.startswith(MEMBER_LABEL_PREFIX):
            continue
        entry = parse_member_entry(raw)
        if (
            entry is None
            or not isinstance(entry.get("model"), str)
            or not isinstance(entry.get("harness"), str)
        ):
            continue
        host = entry.get("host") or session_host
        if not isinstance(host, str) or not host:
            continue
        if host not in contexts:
            contexts[host] = await resolution_context(
                host=host,
                owner=owner,
                preferences=preferences,
                catalogs=catalogs,
                prior_fallback_notes=prior_fallbacks,
                prior_labels=conversation.labels,
            )
        member_setting = f"member:{key[len(MEMBER_LABEL_PREFIX) :]}"
        original_model = entry["model"]
        evidence = contexts[host].resolve(entry["harness"], original_model, member_setting)
        if evidence.model != original_model:
            candidate = {**entry, "model": evidence.model}
            if candidate.get("unavailable") == MEMBER_UNAVAILABLE_MODEL_MISSING:
                candidate.pop("unavailable")
            encoded = encode_member_entry(candidate)
            if len(encoded) > MEMBER_LABEL_VALUE_MAX_CHARS:
                if evidence.outcome == "mapped":
                    # The label cap is a persistence boundary, not a reason to break
                    # the joint launch. Retain the already-valid original snapshot.
                    contexts[host].keep_original(
                        entry["harness"],
                        original_model,
                        member_setting,
                        attempted=evidence.model,
                        reason="mapped snapshot exceeded the member label limit",
                    )
                else:
                    raise OmnigentError(
                        "Resolved member model exceeds the saved size; shorten the provider name",
                        code=ErrorCode.INVALID_INPUT,
                    )
            else:
                entry = candidate
                labels[key] = encoded
        elif entry.get("unavailable") == MEMBER_UNAVAILABLE_MODEL_MISSING:
            entry.pop("unavailable")
            labels[key] = encode_member_entry(entry)
    new_session_notes = [
        note.payload() for note in context.notes if not note.setting.startswith("member:")
    ]
    new_member_notes = [
        note.payload()
        for current in contexts.values()
        for note in current.notes
        if note.setting.startswith("member:")
    ]
    has_session_rewrite = any(
        note.get("saved", "").strip() != note.get("model", "").strip()
        for note in new_session_notes
    )

    def _merge_notes(existing_notes: list[dict[str, str]]) -> list[dict[str, str]]:
        member_notes = [note for note in existing_notes if _is_member_setting(note)]
        for note_payload in new_member_notes:
            if note_payload not in member_notes:
                member_notes.append(note_payload)
        existing_session = [note for note in existing_notes if not _is_member_setting(note)]
        if has_session_rewrite:
            session_notes = list(new_session_notes)
        elif session_resolved_model is not None:
            # Keep rename and calling-default provenance for the same selection.
            session_notes = [
                note
                for note in existing_session
                if isinstance(note.get("model"), str)
                and note["model"].strip() == session_resolved_model
                and (
                    not new_session_notes
                    or str(note.get("setting", "")).startswith("project_")
                    or (
                        isinstance(note.get("saved"), str)
                        and note["saved"].strip() != session_resolved_model
                    )
                )
            ]
            for note_payload in new_session_notes:
                if note_payload not in session_notes:
                    session_notes.append(note_payload)
        else:
            session_notes = list(existing_session)
            for note_payload in new_session_notes:
                if note_payload not in session_notes:
                    session_notes.append(note_payload)
        return [*session_notes, *member_notes]

    if labels:
        await asyncio.to_thread(conversations.set_labels, conversation.id, labels)
        conversation.labels.update(labels)
    if callable(getattr(conversations, "mutate_label_group", None)):
        updated_group = await asyncio.to_thread(
            mutate_session_resolution_notes, conversations, conversation.id, _merge_notes
        )
        for stale_key in _resolution_label_keys(conversation.labels):
            if stale_key not in updated_group:
                conversation.labels.pop(stale_key, None)
        conversation.labels.update(updated_group)
    else:
        existing_notes = notes_from_labels(conversation.labels)
        merged = _merge_notes(existing_notes)
        if merged != existing_notes or any(current.notes for current in contexts.values()):
            encoded_notes = resolution_labels(merged)
            fallback_labels: dict[str, str] = dict(encoded_notes)
            stale_keys = [
                key
                for key in _resolution_label_keys(conversation.labels)
                if key not in encoded_notes
            ]
            delete_label = getattr(conversations, "delete_label", None)
            for stale_key in stale_keys:
                if callable(delete_label):
                    await asyncio.to_thread(delete_label, conversation.id, stale_key)
                    conversation.labels.pop(stale_key, None)
                else:
                    fallback_labels[stale_key] = ""
            if fallback_labels:
                await asyncio.to_thread(conversations.set_labels, conversation.id, fallback_labels)
                conversation.labels.update(fallback_labels)
    return conversation


async def resolve_app_session_model(app: Any, conversation: Any) -> Any:
    state = app.state
    return await resolve_session_model(
        conversation,
        conversations=state.conversation_store,
        permissions=getattr(state, "permission_store", None),
        agents=getattr(state, "agent_store", None),
        agent_cache=getattr(state, "agent_cache", None),
        preferences=getattr(state, "user_preferences_store", None),
        catalogs=getattr(state, "host_model_catalog_cache_store", None),
    )


def notes_from_labels(labels: Mapping[str, str]) -> list[dict[str, str]]:
    notes = decode_json_labels(labels, RESOLUTION_LABEL)
    return [note for note in notes if isinstance(note, dict)] if isinstance(notes, list) else []


@dataclass(frozen=True)
class SessionModelDisplay:
    """Requested, launched, and running model ids for session and child info."""

    requested: str | None = None
    launched: str | None = None
    running: str | None = None


def session_model_display(
    labels: Mapping[str, str] | None,
    model_override: str | None,
    reported_model: str | None,
    *,
    harness: str | None = None,
) -> SessionModelDisplay:
    """Derive requested, launched, and running models for one session.

    Omits any field whose source is absent or unreliable for *harness*:
    ``launched`` is read only from ``omnigent.launched_model`` (stamped when
    a harness launch or confirmed live apply actually uses that model) and
    remains omitted for ``antigravity-native``; old sessions without
    ``reported_model`` or ``omnigent.launched_model`` omit those fields.
    """
    override = (
        model_override.strip()
        if isinstance(model_override, str) and model_override.strip()
        else None
    )
    running = concrete_reported_model(reported_model)
    requested = override
    if override is not None and labels:
        for note in reversed(notes_from_labels(labels)):
            if _is_member_setting(note):
                continue
            raw_saved = note.get("saved")
            raw_model = note.get("model")
            if (
                isinstance(raw_saved, str)
                and isinstance(raw_model, str)
                and raw_model.strip() == override
                and raw_saved.strip()
                and raw_saved.strip() != override
            ):
                requested = raw_saved.strip()
                break
    raw_launched = labels.get(LAUNCHED_MODEL_LABEL) if labels else None
    launched = (
        None
        if harness == "antigravity-native"
        else (
            raw_launched.strip()
            if isinstance(raw_launched, str) and raw_launched.strip()
            else None
        )
    )
    return SessionModelDisplay(requested=requested, launched=launched, running=running)


_UNRELATED_FAILURE_CODES = frozenset(
    {
        ErrorCode.WORKSPACE_MISSING,
        ErrorCode.SESSION_AGENT_MISSING,
        "workspace_missing",
        "session_agent_missing",
        "codex_reauth_required",
        "codex_provider_auth_failed",
        "rate_limit_exceeded",
        "transient_upstream_error",
        "client_update_required",
        "content_policy_refusal",
    }
)


def _mapped_session_note_for_error(
    labels: Mapping[str, str] | None,
    model_override: str | None = None,
) -> dict[str, str] | None:
    if not labels:
        return None
    override = (
        model_override.strip()
        if isinstance(model_override, str) and model_override.strip()
        else None
    )
    for note in reversed(notes_from_labels(labels)):
        if _is_member_setting(note) or note.get("outcome") != "mapped":
            continue
        raw_saved = note.get("saved")
        raw_model = note.get("model")
        if (
            isinstance(raw_saved, str)
            and raw_saved.strip()
            and isinstance(raw_model, str)
            and raw_model.strip()
            and (override is None or raw_model.strip() == override)
        ):
            return note
    return None


def annotate_mapped_model_error(
    message: str,
    labels: Mapping[str, str] | None,
    model_override: str | None = None,
    *,
    code: str | None = None,
) -> str:
    """Append the active ``saved -> target`` model-mapping rule when relevant."""
    if not isinstance(message, str) or not message.strip():
        return message
    if code and code in _UNRELATED_FAILURE_CODES:
        return message
    note = _mapped_session_note_for_error(labels, model_override)
    if note is None:
        return message
    saved = note["saved"].strip()
    target = (note.get("target") or note["model"]).strip()
    resolved = note["model"].strip()
    rule = f"{saved} \u2192 {target}"
    if resolved != target:
        rule = f"{rule} ({resolved})"
    marker = f"model mapping: {rule}"
    if marker in message:
        return message
    return f"{message} ({marker})"
