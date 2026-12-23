"""Shared catalog evidence for saved model reference resolution."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from omnigent.calling_defaults import CallingResolution, _catalog_model_ids, catalog_age_expired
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


def read_provider_groups(store: Any, owner: str, *, strict: bool = False) -> ProviderGroups:
    if store is None:
        return {}
    try:
        envelope = store.get(owner)
    except Exception:
        if strict:
            raise
        _logger.warning("Could not read model provider aliases for %s", owner, exc_info=True)
        return {}
    if envelope is None:
        return {}
    try:
        if not isinstance(envelope, Mapping):
            raise ValueError("Preferences envelope must be an object")
        settings = envelope.get("settings")
        if settings is None:
            return {}
        if not isinstance(settings, Mapping):
            raise ValueError("Preferences settings must be an object")
        value = settings.get(ALIASES_NAMESPACE, {"pairs": []})
        if value is None:
            return {}
        return provider_groups(alias_pairs(value))
    except Exception:
        if strict:
            raise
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
    is_mapped = mapped != saved
    result = resolve_saved_model(
        mapped,
        catalog,
        groups,
        allow_substitution=False if is_mapped else allow_substitution,
    )
    if is_mapped:
        if result.outcome in {"missing", "unverified"}:
            return replace(result, saved=saved, target=mapped)
        return replace(result, saved=saved, outcome="mapped", target=mapped)
    return replace(result, saved=saved)


@dataclass(frozen=True)
class ResolutionNote:
    setting: str
    saved: str
    model: str
    outcome: str
    host: str
    target: str | None = None
    reason: str | None = None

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
        if self.reason:
            data["reason"] = self.reason
        return data

    def warning(self) -> str:
        if self.reason:
            rule = f"Model {self.target!r} (from mapping {self.saved} \u2192 {self.target})"
            return f"{rule}: {self.reason}."
        if self.outcome in {"missing", "unverified"}:
            if self.target:
                if self.outcome == "unverified":
                    return (
                        f"Model {self.target!r} (from mapping {self.saved} \u2192 {self.target}) "
                        f"could not be verified because host {self.host!r} has no model catalog."
                    )
                return (
                    f"Model {self.target!r} (from mapping {self.saved} \u2192 {self.target}) "
                    f"is not offered by host {self.host!r}."
                )
            return (
                f"{self.saved} is not in this host's model catalog; "
                "passing it to the host unchanged."
            )
        return f"{self.saved} resolved to {self.model} on this host."


def member_size_fallback_note(setting: str, saved: str, target: str, host: str) -> ResolutionNote:
    return ResolutionNote(
        setting,
        saved,
        saved,
        "unverified",
        host,
        target=target,
        reason=(
            "the mapped member model does not fit the shared member snapshot; "
            "the member keeps its saved model"
        ),
    )


@dataclass
class ResolutionContext:
    host: str
    records: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    groups: ProviderGroups = field(default_factory=dict)
    notes: list[ResolutionNote] = field(default_factory=list)
    controls: Mapping[str, Any] | None = None
    # A stored model that an earlier rule already produced, keyed by the id as
    # stored: (setting, host, model) -> the note that produced it. Resolution
    # returns the id unchanged instead of applying a rule that names it, so a
    # rule added after the switch cannot chain old -> new -> newer.
    prior_mapped: Mapping[tuple[str, str, str], Mapping[str, str]] = field(default_factory=dict)

    def resolve(self, harness: str | None, saved: str, setting: str) -> ModelResolution:
        # Prior provenance applies only when the id IS what an earlier rule
        # produced, and only on the resume boundary (a stored session model).
        # A create-side pick gets the current rules applied to it, so the index
        # is only consulted for a stored ``session`` model there.
        prior = (
            self._prior_selection(setting, saved)
            if setting in {"session", "member"} or setting.startswith("member:")
            else None
        )
        if prior is not None:
            # This id is what an earlier rule produced; keep it and its provenance.
            result = resolve_saved_model(
                saved, usable_catalog(self.records.get(harness or "")), self.groups
            )
            prior_setting = prior.get("setting")
            note = ResolutionNote(
                prior_setting if isinstance(prior_setting, str) else setting,
                str(prior.get("saved") or saved),
                result.model,
                "mapped",
                str(prior.get("host") or ""),
                target=str(prior.get("target") or prior.get("model") or saved),
            )
            if note not in self.notes:
                self.notes.append(note)
            return replace(
                result,
                saved=str(prior.get("saved") or saved),
                outcome="mapped",
                target=note.target,
            )
        record = self.records.get(harness or "")
        result = resolve_catalog_model(
            saved,
            usable_catalog(record),
            self.groups,
            harness,
            agent_controls=self.controls,
        )
        if (
            result.target is None
            and setting.startswith(("project_", "master", "agent_default"))
            and record
            and (record.get("stale") or catalog_age_expired(record))
        ):
            return ModelResolution(saved, saved, None, "unverified")
        if (
            result.model != saved
            or result.outcome == "missing"
            or (result.target is not None and result.outcome == "unverified")
        ):
            note = ResolutionNote(
                setting,
                saved,
                result.model,
                result.outcome,
                self.host,
                target=result.target,
            )
            if note not in self.notes:
                self.notes.append(note)
        return result

    def _prior_selection(self, setting: str, saved: str) -> Mapping[str, str] | None:
        """The note that produced ``saved``, including its alias-equivalent forms."""
        if not self.prior_mapped:
            return None
        normalized = setting if setting.startswith("member:") else "session"
        for candidate in equivalent_ids(saved, self.groups):
            hit = self.prior_mapped.get((normalized, self.host, candidate))
            if hit is not None:
                return hit
            for (prior_setting, _prior_host, prior_model), note in self.prior_mapped.items():
                if prior_setting == normalized and prior_model == candidate:
                    return note
            hit = self.prior_mapped.get(("session", self.host, candidate))
            if hit is not None and normalized == "session":
                return hit
        return None

    def resolve_required(self, harness: str | None, saved: str, setting: str) -> ModelResolution:
        """Resolve one pick whose mapped target must be proven on this host.

        Unlike :meth:`resolve`, a mapped pick whose target is absent from a
        usable catalog (``missing``) or whose catalog cannot prove it
        (``unverified``) is a hard ``OmnigentError``: create, live PATCH and
        fork share this one rule, so a stale rule never silently substitutes
        a model or reaches a runner that cannot start it.

        :param harness: The launching agent's harness, whose rules apply.
        :param saved: The id as saved or picked, before any rule.
        :param setting: Provenance label for the note, e.g. ``"patch"``.
        :returns: The resolution; its ``model`` is what to launch.
        :raises OmnigentError: ``INVALID_INPUT`` for a mapped target this host
            does not offer or cannot verify, naming ``saved \u2192 target``.
        """
        result = self.resolve(harness, saved, setting)
        if result.target is not None and result.outcome in {"missing", "unverified"}:
            raise OmnigentError(
                ResolutionNote(
                    setting,
                    saved,
                    result.model,
                    result.outcome,
                    self.host,
                    target=result.target,
                ).warning(),
                code=ErrorCode.INVALID_INPUT,
            )
        return result

    def labels(self) -> dict[str, str]:
        return resolution_labels([note.payload() for note in self.notes])

    def apply_default(self, resolution: CallingResolution, saved: str | None) -> CallingResolution:
        if resolution.model is None and saved:
            evidence = self.resolve(resolution.harness, saved, "agent_default")
            resolution = replace(
                resolution,
                model=evidence.model
                if evidence.target is not None or evidence.model != saved
                else None,
                sources={**resolution.sources, "model": "agent_default"},
                model_resolution=evidence,
            )
        return replace(resolution, notes=tuple(note.payload() for note in self.notes))

    def warnings(self) -> list[str]:
        return [
            note.warning()
            for note in self.notes
            if note.outcome in {"substituted", "missing"}
            or (note.target is not None and note.outcome == "unverified")
        ]


def agent_controls_document(preferences: Any, owner: str) -> Mapping[str, Any] | None:
    """Read the owner's ``agent_controls`` document, or ``None`` when unusable.

    An unreadable or absent document means no rule layer, never a hard failure:
    the caller resolves exactly as it would with an empty table.

    :param preferences: The preference store, or ``None``.
    :param owner: Account whose rules apply, e.g. a session owner's user id.
    :returns: The stored document, or ``None``.
    """
    read = getattr(preferences, "read_agent_controls", None)
    if not callable(read):
        return None
    try:
        loaded = read(owner)
    except Exception:  # a preference fault must not fail a create or model switch
        _logger.warning("Could not read agent controls for %s", owner, exc_info=True)
        return None
    if isinstance(loaded, tuple) and len(loaded) == 2:
        document, unreadable = loaded
        if not unreadable and isinstance(document, Mapping):
            return document
        return None
    return loaded if isinstance(loaded, Mapping) else None


async def resolution_context(
    *,
    host: str | None,
    owner: str,
    preferences: Any = None,
    catalogs: Any = None,
    load_controls: bool = True,
    prior_labels: Mapping[str, str] | None = None,
) -> ResolutionContext:
    """Read one host's catalogs and the owner's model rules for a resolution.

    :param prior_labels: The session's labels when resolving an existing row;
        their mapped notes index what an earlier rule already produced.
    """
    groups = await asyncio.to_thread(read_provider_groups, preferences, owner)
    records = await asyncio.to_thread(catalogs.list, [host]) if host and catalogs else []
    controls = await asyncio.to_thread(agent_controls_document, preferences, owner)
    return ResolutionContext(
        host or "",
        {row["harness"]: row for row in records},
        groups,
        notes=[],
        controls=controls if load_controls else None,
        prior_mapped=prior_mapped_selections(prior_labels, groups) if prior_labels else {},
    )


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

    has_members = any(key.startswith(MEMBER_LABEL_PREFIX) for key in conversation.labels)
    if not conversation.agent_id or (
        not conversation.host_id and not has_members and not conversation.model_override
    ):
        return conversation
    # A child row often carries no host of its own: its launch host is the
    # nearest host-bound ancestor's, and the catalog of THAT host is what
    # decides its model. Reading only the raw column would leave such a child
    # unresolved while the same id resolves at create.
    session_host = conversation.host_id or await asyncio.to_thread(
        effective_host_id, conversations, conversation
    )
    if not session_host and not has_members:
        return conversation
    owner = await asyncio.to_thread(collab_owner_for, conversation, conversations, permissions)
    context = await resolution_context(
        host=session_host,
        owner=owner,
        preferences=preferences,
        catalogs=catalogs,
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
    resolved_override = conversation.model_override
    if saved and session_host:
        result = context.resolve(harness, saved, "session")
        session_resolved_model = result.model
        # Resume never rewrites to a target it cannot prove: a mapped pick whose
        # destination lacks the model keeps the saved id (with the evidence note)
        # so the session stays startable; create and live PATCH refuse instead.
        if result.model != saved and not (
            result.target is not None and result.outcome in {"missing", "unverified"}
        ):
            resolved_override = result.model
        if result.target is not None and result.outcome in {"missing", "unverified"}:
            session_resolved_model = saved

    contexts: dict[str, ResolutionContext] = {session_host: context} if session_host else {}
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
                prior_labels=conversation.labels,
            )
        original_model = entry["model"]
        member_context = contexts[host]
        evidence = member_context.resolve(
            entry["harness"], entry["model"], f"member:{key[len(MEMBER_LABEL_PREFIX) :]}"
        )
        unproven_target = evidence.target is not None and evidence.outcome in {
            "missing",
            "unverified",
        }
        changed = evidence.model != entry["model"] and not unproven_target
        entry["model"] = entry["model"] if unproven_target else evidence.model
        if entry.get("unavailable") == MEMBER_UNAVAILABLE_MODEL_MISSING:
            entry.pop("unavailable")
            changed = True
        if changed:
            encoded = encode_member_entry(entry)
            if len(encoded) > MEMBER_LABEL_VALUE_MAX_CHARS:
                if evidence.target is None:
                    raise OmnigentError(
                        "Resolved member model exceeds the saved size; shorten the provider name",
                        code=ErrorCode.INVALID_INPUT,
                    )
                setting = f"member:{key[len(MEMBER_LABEL_PREFIX) :]}"
                member_context.notes = [n for n in member_context.notes if n.setting != setting]
                member_context.notes.append(
                    member_size_fallback_note(setting, original_model, evidence.model, host)
                )
                entry["model"] = original_model
                encoded = encode_member_entry(entry)
            labels[key] = encoded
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

    atomic = getattr(conversations, "compare_and_set_model_resolution", None)
    if callable(atomic):
        existing_notes = notes_from_labels(conversation.labels)
        encoded_notes = resolution_labels(_merge_notes(existing_notes))
        note_keys = _resolution_label_keys(conversation.labels)
        expected_labels = {
            key: value
            for key, value in conversation.labels.items()
            if key.startswith(MEMBER_LABEL_PREFIX) or key in note_keys
        }
        if (
            resolved_override != conversation.model_override
            or any(expected_labels.get(key) != value for key, value in labels.items())
            or encoded_notes != {key: expected_labels[key] for key in note_keys}
        ):
            await asyncio.to_thread(
                atomic,
                conversation.id,
                conversation.model_override,
                resolved_override,
                expected_labels,
                {**labels, **encoded_notes},
            )
        return await asyncio.to_thread(conversations.get_conversation, conversation.id)
    if resolved_override != conversation.model_override:
        await asyncio.to_thread(
            conversations.update_conversation, conversation.id, model_override=resolved_override
        )
        conversation.model_override = resolved_override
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


# Failures that carry no information about the model: naming a mapping rule in
# them would blame the rule for an unrelated fault.
_UNRELATED_FAILURE_CODES = frozenset(
    {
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


def mapped_session_note(
    labels: Mapping[str, str] | None,
    model_override: str | None = None,
) -> dict[str, str] | None:
    """The mapped rule currently in effect for one session, if any.

    A note counts only when it produced the session's *current* model, so a
    rule that was switched away from cannot be blamed for a later failure.

    :param labels: The session's labels, read for ``omnigent.model_resolution``.
    :param model_override: The session's stored model; when given, only a note
        whose ``model`` equals it qualifies.
    :returns: The matching note, or ``None``.
    """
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


def mapped_rule_text(note: Mapping[str, str]) -> str:
    """Render ``A \u2192 B`` (with the launched id when it differs) for a note."""
    saved = str(note.get("saved") or "").strip()
    target = str(note.get("target") or note.get("model") or "").strip()
    resolved = str(note.get("model") or "").strip()
    rule = f"{saved} \u2192 {target}"
    return f"{rule} ({resolved})" if resolved and resolved != target else rule


def annotate_mapped_model_error(
    message: str,
    labels: Mapping[str, str] | None,
    model_override: str | None = None,
    *,
    code: str | None = None,
) -> str:
    """Name the active mapping rule in a model-related failure message.

    A user whose pick was mapped sees ``A \u2192 B`` in the failure itself, so a
    refused or unsupported model is traceable to the rule that chose it. Codes
    that say nothing about the model are left alone.

    :param message: The failure text a user will read.
    :param labels: The session's labels, read for the active rule.
    :param model_override: The session's stored model, to match the rule.
    :param code: The failure's error code, when the caller has one.
    :returns: The message, with `` (model mapping: A \u2192 B)`` appended when a
        rule applies and the marker is not already present.
    """
    if not isinstance(message, str) or not message.strip():
        return message
    if code and code in _UNRELATED_FAILURE_CODES:
        return message
    note = mapped_session_note(labels, model_override)
    if note is None:
        return message
    marker = f"model mapping: {mapped_rule_text(note)}"
    if marker in message:
        return message
    return f"{message} ({marker})"


def prior_mapped_selections(
    labels: Mapping[str, str], groups: ProviderGroups | None = None
) -> dict[tuple[str, str, str], dict[str, str]]:
    """Index the stored models an earlier rule produced, for single-pass resolution.

    A switch stores the rule's *target*, so on the next resume the stored id is
    the rule's output, not its input. Indexing those ids (plus their
    provider-alias equivalents) lets resolution keep them instead of applying a
    rule that now names them, which would chain ``A \u2192 B`` into
    ``B \u2192 C`` one resume at a time.

    :param labels: The session's labels, read for ``omnigent.model_resolution``.
    :param groups: Provider-alias groups, so an alias spelling of a target also
        counts as that target.
    :returns: ``(setting, host, model)`` to the note that produced it.
    """
    prior: dict[tuple[str, str, str], dict[str, str]] = {}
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
        candidates: list[str] = []
        for raw in (note["model"], note.get("target")):
            if isinstance(raw, str) and raw.strip() and raw.strip() not in candidates:
                candidates.append(raw.strip())
                if groups:
                    for equivalent in equivalent_ids(raw.strip(), groups):
                        if equivalent not in candidates:
                            candidates.append(equivalent)
        for candidate in candidates:
            prior[(setting, note["host"], candidate)] = dict(note)
    return prior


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
