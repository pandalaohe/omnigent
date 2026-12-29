"""Read-only explanations of exact candidates, including candidates outside tiers."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from contextlib import suppress
from dataclasses import asdict, replace
from typing import Any

from fastapi import HTTPException

from omnigent.server.session_choice import (
    SLOT_LABEL,
    ChoiceState,
    Link,
    RunningSnapshot,
    SessionChoice,
    WorkType,
    _candidate_link,
    _pool_limits_for,
    active_on,
    candidate_lines,
    evaluate_binding_caps,
    evaluate_candidate_link,
    floor_off_active,
    needs_route_model,
    ordered_links,
    parse_session_choice,
    paused_summary,
    peek_state_for,
    pinned_work_links,
    pool_of,
    resolve_binding_caps,
    resolve_work_type,
    revalidate_drain_locks,
    rule_limits,
)
from omnigent.server.session_choice_runtime import (
    authorize_agents,
    codex_relay_route,
    context_request,
    inputs,
    limit_receipt,
    relay_pool_label,
)
from omnigent.server.user_preferences_store import SessionChoiceSnapshot

_UNSET = object()


def read_preview_settings(store, owner, *, draft=None):
    """Bind explanations to the exact revision read, with visible configuration errors."""
    saved = store.session_choice_snapshot(owner) if store is not None else SessionChoiceSnapshot()
    if draft is not None:
        return parse_session_choice(draft), saved
    if error := saved.configuration_error:
        raise HTTPException(409, {"code": "session_choice_configuration", **error})
    return (
        parse_session_choice(saved.document) if saved.document is not None else SessionChoice()
    ), saved


def _reserved_count(ids, sessions, now):
    if ids is None:
        return None
    if not ids:
        return 0
    if sessions is None:
        return None
    reserved = 0
    for sid in ids:
        session = sessions.get(sid)
        if session is None:
            return None
        marker = session.labels.get(SLOT_LABEL, "")
        if marker.startswith(("admitted@", "releasing@")):
            with suppress(ValueError):
                reserved += (now if now is not None else time.time()) - float(
                    marker.rsplit("@", 1)[-1]
                ) < 120
    return reserved


def explain_limits(
    settings,
    link,
    context,
    running,
    *,
    include_running=False,
    sessions=None,
    now=None,
    load_sessions=None,
):
    _, fields = rule_limits(
        settings, link.agent_id, context.host, link.model, context.provider_groups
    )
    result = {name: field.payload() for name, field in fields.items()}
    caps = resolve_binding_caps(
        settings.limit_rules,
        agent=link.agent_id,
        host=context.host,
        model=link.model,
        groups=context.provider_groups,
    )
    evaluated = evaluate_binding_caps(caps, running, context.provider_groups)
    if evaluated:
        all_ids = sorted(
            {sid for item in evaluated if item.running_ids is not None for sid in item.running_ids}
        )
        if all_ids and sessions is None and load_sessions is not None:
            sessions = load_sessions(all_ids)
        binding_rules = []
        for item in evaluated:
            ids = item.running_ids
            entry: dict[str, Any] = {
                "ruleId": item.cap.rule_id,
                "maxRunning": item.cap.max_running,
                "paused": item.paused,
                "members": [scope.model_dump(exclude_none=True) for scope in item.cap.scopes],
                "runningCount": len(ids) if ids is not None else None,
                "reservedCount": _reserved_count(ids, sessions, now),
                "countState": "known" if ids is not None else "unknown",
            }
            if include_running:
                entry["runningSessionIds"] = list(ids) if ids is not None else None
            binding_rules.append(entry)
        tightest = evaluated[0]
        top = binding_rules[0]
        result["maxRunning"] = {
            "defined": True,
            "value": tightest.cap.max_running,
            "paused": tightest.paused,
            "sourceRuleId": tightest.cap.rule_id,
            "specificity": tightest.cap.specificity,
            "scope": None if tightest.cap.is_members_rule else top["members"][0],
            **({"members": top["members"]} if tightest.cap.is_members_rule else {}),
            "runningCount": top["runningCount"],
            "reservedCount": top["reservedCount"],
            "countState": top["countState"],
            **({"runningSessionIds": top["runningSessionIds"]} if include_running else {}),
            "bindingRules": binding_rules,
        }
        return result
    source = fields["maxRunning"]
    ids = (
        running.scoped(source.scope, context.provider_groups)
        if source.scope is not None and isinstance(running, RunningSnapshot)
        else None
    )
    if ids is not None and sessions is None and load_sessions is not None:
        sessions = load_sessions(list(ids))
    result["maxRunning"].update(
        paused=bool(source.defined and source.value == 0),
        runningCount=len(ids) if ids is not None else None,
        reservedCount=_reserved_count(ids, sessions, now),
        countState="known"
        if ids is not None
        else "unknown"
        if source.defined
        else "not_applicable",
        bindingRules=[],
    )
    if include_running:
        result["maxRunning"]["runningSessionIds"] = list(ids) if ids is not None else None
    return result


async def validate_known_windows(app, owner, settings):
    """Check only available metadata; offline and unreported windows remain unknown."""
    if settings.schema_version != 2 or not settings.limit_rules:
        return
    hosts = getattr(app.state, "host_store", None)
    if hosts is None:
        return
    known = await asyncio.to_thread(hosts.list_hosts, owner)
    agents = tuple(
        dict.fromkeys(scope.agent for rule in settings.limit_rules for scope in rule.scopes)
    )
    from omnigent.server.agent_quota import QuotaContext

    service = getattr(app.state, "agent_quota_service", None)
    readings = (
        await asyncio.to_thread(service.pool_readings, QuotaContext(owner, None))
        if service
        else {}
    )
    for host in known:
        context = await context_request(
            app,
            owner,
            host.host_id,
            settings,
            None,
            preview=True,
            load_controls=True,
            additional_agents=agents,
        )
        for agent in agents:
            models = {
                None,
                *context.models.get(agent, ()),
                *(
                    scope.model
                    for rule in settings.limit_rules
                    for scope in rule.scopes
                    if scope.agent == agent
                ),
                *(link.model for link in ordered_links(settings) if link.agent_id == agent),
            }
            for model in models:
                resolved = model or context.effective_models.get(agent)
                limits, fields = rule_limits(
                    settings, agent, host.host_id, resolved, context.provider_groups
                )
                reserve = limits.reserve
                if reserve is None or reserve.mode != "daily":
                    continue
                link = next(
                    (
                        link
                        for link in ordered_links(settings)
                        if link.agent_id == agent
                        and (link.model or context.effective_models.get(agent)) == resolved
                    ),
                    Link(agent=agent, model=resolved),
                ).model_copy(update={"model": resolved})
                reading = readings.get(
                    pool_of(settings, link, context.products.get(agent), context.provider_groups)
                )
                window = (
                    next((w for w in reading.windows if w.id == reserve.window), None)
                    if reading
                    else None
                )
                if window is not None and (
                    (window.window_minutes is not None and window.window_minutes < 1440)
                    or window.resets_at is None
                ):
                    raise HTTPException(
                        422,
                        {
                            "code": "daily_window_unavailable",
                            "agent": agent,
                            "host": host.host_id,
                            "model": resolved,
                            "fields": {
                                key: fields[key].payload()
                                for key in ("reserve.mode", "reserve.window")
                            },
                        },
                    )


def _resolve_link_harness_and_default_model(
    app: Any,
    agent_id: str,
) -> tuple[str | None, str | None, str]:
    """Resolve *(harness, default_model, display_agent)* for a Session Choice link."""
    from omnigent.entities import Conversation
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.harness_plugins import harness_capabilities
    from omnigent.native.native_coding_agents import (
        native_coding_agent_for_agent_name,
        public_agent_name,
    )
    from omnigent.server.routes._session_create_validation import agent_default_model
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    agent_store = getattr(app.state, "agent_store", None)
    agent_cache = getattr(app.state, "agent_cache", None)
    agent_row = None
    if agent_store is not None:
        with suppress(Exception):
            agent_row = agent_store.get(agent_id)
    display_agent = agent_id
    harness: str | None = None
    default_model: str | None = None
    if agent_row is not None:
        display_agent = public_agent_name(agent_row.name) or agent_row.name or agent_id
        harness = _resolve_harness_impl(
            Conversation(
                id="",
                created_at=0,
                updated_at=0,
                root_conversation_id="",
                agent_id=agent_row.id,
            ),
            agent_store=agent_store,
            agent_cache=agent_cache,
            agent=agent_row,
            preserve_acp_namespace=True,
        )
        if harness is None:
            native_meta = native_coding_agent_for_agent_name(agent_row.name)
            if native_meta is not None:
                harness = native_meta.harness
        with suppress(Exception):
            default_model = agent_default_model(
                agent_row.id, agent_store=agent_store, agent_cache=agent_cache
            )
    if harness is None:
        caps = harness_capabilities()
        canonical = canonicalize_harness(agent_id)
        if agent_id in caps or (canonical is not None and canonical in caps):
            harness = agent_id
        else:
            native_meta = native_coding_agent_for_agent_name(agent_id)
            if native_meta is not None:
                harness = native_meta.harness
    return harness, default_model, display_agent


async def validate_link_efforts(
    app: Any,
    owner: str,
    settings: SessionChoice,
    *,
    stored: SessionChoice | None = None,
) -> None:
    """Reject newly added or changed Session Choice links omitting effort when required."""
    from omnigent.server.routes._session_create_validation import load_effort_catalog
    from omnigent.util.reasoning_effort import (
        missing_effort_error_message,
        resolve_model_effort_support,
    )

    stored_effortless: Counter[tuple[str | None, str, str, str | None]] = Counter()
    if stored is not None:
        for preset in stored.presets:
            for link in preset.links:
                if not (link.effort or "").strip():
                    stored_effortless[(None, preset.id, link.agent_id, link.model)] += 1
        for host_id, tiers_by_wt in stored.hosts.items():
            for work_type_id, tiers in tiers_by_wt.items():
                for tier in tiers:
                    for row in tier:
                        for link in row.links:
                            if not (link.effort or "").strip():
                                stored_effortless[
                                    (host_id, work_type_id, link.agent_id, link.model)
                                ] += 1

    scoped_links: list[tuple[str | None, Link]] = []
    for preset in settings.presets:
        for link in preset.links:
            if not (link.effort or "").strip():
                key = (None, preset.id, link.agent_id, link.model)
                if stored_effortless[key] > 0:
                    stored_effortless[key] -= 1
                else:
                    scoped_links.append((None, link))
    for host_id in sorted(settings.hosts):
        for work_type_id, tiers in settings.hosts[host_id].items():
            for tier in tiers:
                for row in tier:
                    for link in row.links:
                        if not (link.effort or "").strip():
                            key = (host_id, work_type_id, link.agent_id, link.model)
                            if stored_effortless[key] > 0:
                                stored_effortless[key] -= 1
                            else:
                                scoped_links.append((host_id, link))
    if not scoped_links:
        return

    hosts_store = getattr(app.state, "host_store", None)
    catalog_store = getattr(app.state, "host_model_catalog_cache_store", None)
    owner_hosts: list[str] = []
    if hosts_store is not None and catalog_store is not None:
        owner_hosts = [
            host.host_id for host in await asyncio.to_thread(hosts_store.list_hosts, owner)
        ]

    def _raise_if_required(
        *,
        display_agent: str,
        harness: str,
        model: str | None,
        catalog_models: list[dict[str, Any]] | None,
    ) -> None:
        support = resolve_model_effort_support(harness, model, catalog_models=catalog_models)
        if support.requires_effort:
            raise HTTPException(
                422,
                missing_effort_error_message(
                    agent=display_agent,
                    harness=harness,
                    model=model,
                    supported_efforts=support.supported_efforts,
                ),
            )

    resolved_identities: dict[str, tuple[str | None, str | None, str]] = {}
    catalog_cache: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
    for host_hint, link in scoped_links:
        if link.agent_id not in resolved_identities:
            resolved_identities[link.agent_id] = await asyncio.to_thread(
                _resolve_link_harness_and_default_model, app, link.agent_id
            )
        harness, default_model, display_agent = resolved_identities[link.agent_id]
        if harness is None:
            continue
        model = link.model or default_model
        candidate_hosts = [host_hint] if host_hint is not None else owner_hosts
        checked_any_catalog = False
        for cid in candidate_hosts:
            if not cid or catalog_store is None:
                continue
            cache_key = (cid, harness)
            if cache_key not in catalog_cache:
                catalog_cache[cache_key] = await load_effort_catalog(
                    catalog_store=catalog_store,
                    host_id=cid,
                    harness=harness,
                )
            catalog_models = catalog_cache[cache_key]
            if catalog_models is None:
                continue
            checked_any_catalog = True
            _raise_if_required(
                display_agent=display_agent,
                harness=harness,
                model=model,
                catalog_models=catalog_models,
            )
        if not checked_any_catalog:
            _raise_if_required(
                display_agent=display_agent,
                harness=harness,
                model=model,
                catalog_models=None,
            )


async def candidate_preview(
    app: Any,
    owner: str,
    host: str,
    settings: SessionChoice,
    agent_id: str,
    model: str | None,
    *,
    caller=None,
    work_type=None,
    include_running=False,
) -> dict[str, Any]:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._session_create_validation import validate_session_agent

    try:
        await validate_session_agent(
            user_id=owner,
            agent_id=agent_id,
            agent_store=app.state.agent_store,
            permission_store=app.state.permission_store,
            conversation_store=app.state.conversation_store,
        )
    except OmnigentError as exc:
        if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN}:
            raise HTTPException(404, "Agent not found") from None
        raise
    # v2 resolves the same calling-default chain used during admission, even for a v1 draft.
    context_settings = settings.model_copy(update={"schema_version": 2})
    context = await context_request(
        app,
        owner,
        host,
        context_settings,
        caller,
        preview=True,
        load_controls=True,
        additional_agents=(agent_id,),
    )
    resolved = model or context.effective_models.get(agent_id)
    if resolved is None:
        raise HTTPException(409, {"code": "candidate_unresolved"})
    resolved = _candidate_link(settings, Link(agent=agent_id, model=resolved), context).model
    assert resolved is not None
    work, flags = (
        resolve_work_type(settings, work_type)
        if settings.work_types
        else (
            WorkType(id="work", label="Work"),
            ("work_type_unconfigured",),
        )
    )
    host_work_links = (
        link
        for tier in settings.hosts.get(host, {}).get(work.id, ())
        for row in tier
        for link in row.links
    )
    other_host_links = (
        link
        for wid, tiers in settings.hosts.get(host, {}).items()
        if wid != work.id
        for tier in tiers
        for row in tier
        for link in row.links
    )

    def _preview_link_model(item: Link) -> str | None:
        candidate = _candidate_link(settings, item, context)
        if (
            candidate.model is None
            and settings.schema_version == 1
            and not needs_route_model(
                settings,
                item,
                context.products.get(item.agent_id),
                context.provider_groups,
            )
        ):
            candidate = _candidate_link(
                settings,
                item.model_copy(update={"model": context.effective_models.get(item.agent_id)}),
                context,
            )
        return candidate.model

    links = [
        link
        for link in (*host_work_links, *other_host_links, *ordered_links(settings))
        if link.agent_id == agent_id and _preview_link_model(link) == resolved
    ]
    # A request never supplies its own pool. Follow the first exact runtime link.
    matched = links[0] if links else Link(agent=agent_id)
    link = _candidate_link(
        settings,
        matched if matched.model is not None else matched.model_copy(update={"model": resolved}),
        context,
    )
    resolved = link.model
    now = time.time()
    readings, running, floors = await asyncio.to_thread(inputs, app, settings, context, now)
    from omnigent.server.session_choice import state_for
    from omnigent.stores.host_store import host_is_live

    cooldowns = state_for(app).cooldowns_for(owner, now, host=host, groups=context.provider_groups)
    failure, judged_pool, judged_raw_pool, lines = evaluate_candidate_link(
        settings, work, link, context, readings, running, floors, cooldowns, now
    )
    host_row = await asyncio.to_thread(app.state.host_store.get_host, host)
    offline = host_row is None or not host_is_live(host_row)
    if not lines:
        lines = candidate_lines(
            settings,
            link,
            context,
            readings,
            floors,
            now,
            pool_override=judged_pool,
            raw_pool_override=judged_raw_pool,
        )
    unknown = any(line.state == "unknown" for _, line in lines) or (
        link._model_resolution is not None
        and link._model_resolution.outcome in {"missing", "unverified"}
    )
    _, fields = rule_limits(settings, agent_id, host, resolved, context.provider_groups)
    caps = resolve_binding_caps(
        settings.limit_rules,
        agent=agent_id,
        host=host,
        model=resolved,
        groups=context.provider_groups,
    )
    scoped_ids: set[str] | None = None
    if isinstance(running, RunningSnapshot):
        if caps:
            collected: set[str] = set()
            for item in evaluate_binding_caps(caps, running, context.provider_groups):
                if item.running_ids is not None:
                    collected.update(item.running_ids)
            if collected:
                scoped_ids = collected
        elif (scope := fields["maxRunning"].scope) is not None:
            matched = running.scoped(scope, context.provider_groups)
            if matched is not None:
                scoped_ids = set(matched)
    sessions = (
        await asyncio.to_thread(app.state.conversation_store.get_conversations, sorted(scoped_ids))
        if scoped_ids is not None
        else None
    )
    return {
        "mode": "candidate",
        "candidate": {"agent_id": agent_id, "host_id": host, "model": resolved},
        "requestedModel": model,
        "work_type": work.id if settings.work_types else None,
        "flags": list(flags),
        "policyActive": active_on(settings, host),
        "configuredInTiers": any(
            item.agent_id == agent_id and _preview_link_model(item) == resolved
            for tiers in settings.hosts.get(host, {}).values()
            for tier in tiers
            for row in tier
            for item in row.links
        ),
        "effectiveLimits": explain_limits(
            settings,
            link,
            context,
            running,
            include_running=include_running,
            sessions=sessions,
            now=now,
        ),
        "legacyChecks": {
            "pool": judged_pool,
            "limits": _pool_limits_for(
                settings,
                link,
                context.products.get(agent_id),
                context.provider_groups,
                pool=judged_pool,
                raw_pool=judged_raw_pool,
            ),
            "linkMaxRunning": link.max_running,
        },
        "lines": [asdict(line) for _, line in lines],
        "check": {
            "state": "unknown"
            if failure and failure.why in {"count_unavailable", "identity_unavailable"}
            else "blocked"
            if failure or offline
            else "unknown"
            if unknown
            else "passes_checks",
            "reason": failure.why
            if failure
            else "host_offline"
            if offline
            else "reading_unknown"
            if unknown
            else None,
            **(
                {
                    **({"pool": failure.display_pool} if failure.display_pool is not None else {}),
                    **({"clearsAt": failure.clears_at} if failure.clears_at is not None else {}),
                    **(
                        {"recoveryAccount": failure.recovery_account}
                        if failure.recovery_account is not None
                        else {}
                    ),
                    **({"message": failure.message} if failure.message is not None else {}),
                }
                if failure is not None
                else {}
            ),
        },
        "admission": False,
    }


def _is_store_id(value: str) -> bool:
    from omnigent.db.db_models import uuid_to_bytes

    try:
        uuid_to_bytes(value)
    except ValueError:
        return False
    return True


async def _resolve_scoped_project(
    app: Any,
    owner: str,
    project_arg: str | None,
    caller: Any,
) -> Any:
    """Resolve an owner-scoped project from *project_arg* or *caller.project_id*."""
    project_store = getattr(app.state, "project_store", None)
    if project_arg is not None:
        if project_store is None:
            raise HTTPException(404, "Project not found")
        found = (
            await asyncio.to_thread(project_store.get, project_arg, user_id=owner)
            if _is_store_id(project_arg)
            else None
        )
        if found is not None:
            return found
        projects = await asyncio.to_thread(project_store.list, user_id=owner, archived="include")
        matches = [item for item in projects if item.name.casefold() == project_arg.casefold()]
        if len(matches) > 1:
            raise HTTPException(
                409,
                {
                    "code": "project_ambiguous",
                    "message": f"Project name {project_arg!r} matches several projects.",
                    "candidates": [{"id": item.id, "name": item.name} for item in matches],
                },
            )
        if not matches:
            raise HTTPException(404, "Project not found")
        return matches[0]
    if caller is not None and caller.project_id and project_store is not None:
        return await asyncio.to_thread(project_store.get, caller.project_id, user_id=owner)
    return None


async def _resolve_scoped_host(
    app: Any,
    owner: str,
    target_host: str | None,
    caller: Any,
    project_obj: Any,
    settings: SessionChoice,
    *,
    enforce_host_owner: bool,
) -> tuple[str | None, Any]:
    """Resolve target host row/id scoped to *owner*, or infer cleanly when omitted."""
    from omnigent.runner.routing import routing_host_id

    host_store = getattr(app.state, "host_store", None)
    conv_store = getattr(app.state, "conversation_store", None)
    if target_host is not None:
        if host_store is None:
            raise HTTPException(404, "Host not found")
        row = (
            await asyncio.to_thread(host_store.get_host, target_host)
            if _is_store_id(target_host)
            else None
        )
        if row is not None:
            if enforce_host_owner and getattr(row, "user_id", None) != owner:
                raise HTTPException(404, "Host not found")
            return row.host_id, row
        rows = await asyncio.to_thread(host_store.list_hosts, owner)
        named = [item for item in rows if (item.name or "").casefold() == target_host.casefold()]
        if len(named) > 1:
            raise HTTPException(
                409,
                {
                    "code": "host_ambiguous",
                    "message": f"Host name {target_host!r} matches several hosts.",
                },
            )
        if not named:
            raise HTTPException(404, "Host not found")
        return named[0].host_id, named[0]

    inferred: str | None = (
        routing_host_id(caller, conv_store) if caller is not None and conv_store else None
    )
    if inferred is None and project_obj is not None:
        raw_host = (project_obj.config or {}).get("host_id")
        if raw_host == "__sandbox__":
            raise HTTPException(
                400,
                {
                    "code": "sandbox_host_unsupported",
                    "message": "Sandbox projects do not have a local host.",
                },
            )
        if isinstance(raw_host, str) and raw_host:
            inferred = raw_host
    if inferred is None and host_store is not None:
        owned_rows = await asyncio.to_thread(host_store.list_hosts, owner)
        if len(owned_rows) == 1:
            inferred = owned_rows[0].host_id
        elif len(settings.hosts) == 1:
            candidate = next(iter(settings.hosts))
            row = (
                await asyncio.to_thread(host_store.get_host, candidate)
                if _is_store_id(candidate)
                else None
            )
            if row is not None and (
                not enforce_host_owner or getattr(row, "user_id", None) == owner
            ):
                return row.host_id, row
    if inferred is None:
        return None, None
    if inferred == "__sandbox__":
        raise HTTPException(
            400,
            {
                "code": "sandbox_host_unsupported",
                "message": "Sandbox projects do not have a local host.",
            },
        )
    if not _is_store_id(inferred):
        raise HTTPException(404, "Host not found")
    host_row = (
        await asyncio.to_thread(host_store.get_host, inferred) if host_store is not None else None
    )
    if host_store is not None and (
        host_row is None
        or getattr(host_row, "deleted_at", None) is not None
        or (enforce_host_owner and getattr(host_row, "user_id", None) != owner)
    ):
        raise HTTPException(404, "Host not found")
    return inferred, host_row


async def scoped_choice_diagnostics(
    app: Any,
    owner: str,
    store: Any,
    *,
    user_id: Any = _UNSET,
    target_host: str | None = None,
    project: str | None = None,
    profile: str | None = None,
    caller_id: str | None = None,
    enforce_host_owner: bool = False,
    summary_only: bool = False,
) -> dict[str, Any]:
    """Return read-only admission diagnostics scoped to *target_host* / *project* / *profile*."""
    from omnigent.calling_defaults import default_agent_for_host_or_legacy
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.routes._auth_helpers import require_access
    from omnigent.server.session_collab import collab_owner_for
    from omnigent.stores.host_store import host_is_live

    auth_user = owner if user_id is _UNSET else user_id
    settings, saved = await asyncio.to_thread(read_preview_settings, store, owner)
    stored = await asyncio.to_thread(store.session_choice, owner, include_runtime=True)
    conv_store = getattr(app.state, "conversation_store", None)
    perm_store = getattr(app.state, "permission_store", None)

    caller = None
    if caller_id is not None:
        if conv_store is None or not _is_store_id(caller_id):
            raise HTTPException(404, "Session not found")
        caller = await asyncio.to_thread(conv_store.get_conversation, caller_id)
        if caller is None or (
            await asyncio.to_thread(collab_owner_for, caller, conv_store, perm_store) != owner
        ):
            raise HTTPException(404, "Session not found")
        if perm_store is not None:
            await require_access(auth_user, caller.id, LEVEL_READ, perm_store, conv_store)

    project_obj = await _resolve_scoped_project(app, auth_user, project, caller)
    host_id, host_row = await _resolve_scoped_host(
        app,
        owner,
        target_host,
        caller,
        project_obj,
        settings,
        enforce_host_owner=enforce_host_owner,
    )
    capabilities = {"documentVersions": [1, 2], "limitRules": True, "effectiveLimits": True}
    profiles_base = [
        {
            "id": wt.id,
            "label": wt.label,
            "aliases": list(wt.aliases),
            "ifFull": wt.if_full,
            "configuredOnHost": bool(host_id and settings.hosts.get(host_id, {}).get(wt.id)),
            "tierCount": len(settings.hosts.get(host_id, {}).get(wt.id, ())) if host_id else 0,
        }
        for wt in settings.work_types
    ]
    override = (
        (project_obj.config.get("orchestration") or {}).get("session_choice")
        if project_obj is not None
        else None
    )
    pin = override.get("pin") if isinstance(override, dict) else None
    project_override: Any = (
        "off" if override == "off" else ({"pin": pin} if pin is not None else None)
    )
    if host_id is None:
        if summary_only:
            return {
                "mode": "scoped",
                "revision": saved.revision,
                "savedRevision": saved.revision,
                "enabled": settings.enabled,
                "policyActive": False,
                "available": False,
                "reason": "target_host_required",
                "targetHost": None,
                "requestedProfile": profile,
                "poolState": [],
                "poolAdmission": [],
            }
        return {
            "mode": "scoped",
            "revision": saved.revision,
            "savedRevision": saved.revision,
            "enabled": settings.enabled,
            "policyActive": False,
            "available": False,
            "reason": "target_host_required",
            "poolAdmission": [],
            "targetHost": None,
            "project": (
                {
                    "id": project_obj.id,
                    "name": project_obj.name,
                    "override": project_override,
                    "blockedAgents": [],
                    "defaultAgent": None,
                }
                if project_obj is not None
                else None
            ),
            "requestedProfile": profile,
            "profileMatched": None if profile is None else False,
            "profiles": profiles_base,
            "eligibleProfiles": [],
            "selection": None,
            "resolvedRow": None,
            "paused": [],
            "pausedAgents": {},
            "exclusions": {},
            "cooldowns": {},
            "floors": {},
            "runtime": stored.get("runtime"),
            "capabilities": capabilities,
        }

    choice_request = await context_request(
        app,
        owner,
        host_id,
        settings,
        caller,
        user_id=auth_user,
        preview=True,
        project_config=project_obj.config if project_obj is not None else None,
        load_controls=pin is not None,
        resolve_legacy_models=pin is not None and settings.schema_version == 1,
        pin=pin,
        block_host=host_id,
        use_block_host=True,
        independent=False,
        refresh_catalogs=False,
        prune_exclusions=False,
    )
    choice_request = await authorize_agents(app, choice_request)
    now = time.time()
    readings, running, floors = await asyncio.to_thread(inputs, app, settings, choice_request, now)
    from omnigent.server.session_choice_runtime import with_resolved_quotas

    choice_request = await asyncio.to_thread(
        with_resolved_quotas,
        app,
        settings,
        choice_request,
        floors,
        now,
    )
    locks = revalidate_drain_locks(settings, saved.locks.values(), saved.revision, project=True)
    paused_items, paused_agents = paused_summary(
        settings, host_id, choice_request.products, choice_request.provider_groups
    )
    state = peek_state_for(app)
    cooldowns = (
        {
            pool: until
            for (user, pool), until in state.cooldowns.items()
            if user == owner and until > now
        }
        if state is not None
        else {}
    )
    floors_view = {
        pool: {
            **asdict(entry),
            "active": floor_off_active(entry, readings.get(pool), now),
        }
        for pool, entry in floors.items()
    }
    exclusions = dict(choice_request.link_exclusions or {})
    matched_wt = (
        next((wt for wt in settings.work_types if profile == wt.id or profile in wt.aliases), None)
        if profile is not None
        else (resolve_work_type(settings, None)[0] if settings.work_types else None)
    )
    profile_matched = None if profile is None else matched_wt is not None
    eligible_profiles = [item["id"] for item in profiles_base if item["configuredOnHost"]]
    if pin is not None and matched_wt is not None:
        choice_request = replace(
            choice_request,
            pin=None,
            allowed_links=pinned_work_links(settings, choice_request, matched_wt.id),
        )

    selection: dict[str, Any] | None = None
    resolved_row: dict[str, Any] | None = None
    available = False
    reason = "session_choice_disabled"
    if project_override == "off":
        reason = "project_session_choice_off"
    elif profile is not None and not profile_matched:
        reason = "unknown_work_type"
    elif not settings.enabled:
        reason = "session_choice_disabled"
    elif not active_on(settings, host_id):
        reason = "host_unconfigured"
    elif matched_wt is not None and not settings.hosts.get(host_id, {}).get(matched_wt.id):
        reason = "profile_unconfigured_on_host"
    elif pin is not None and not choice_request.allowed_links:
        reason = "session_choice_pinned"
    elif matched_wt is not None:
        selector_state = state if state is not None else ChoiceState()
        plan = selector_state.select(
            settings,
            matched_wt.id,
            choice_request,
            readings,
            running,
            floors,
            now=now,
            drain_locks=locks,
            settings_revision=saved.revision,
        )
        choice = plan.choice
        if not summary_only:
            selection = dict(choice.payload())
            # Display only: the relay's live route, never the selector's pool.
            pool_label = relay_pool_label(
                settings, choice, choice_request, codex_relay_route(app, owner, host_id)
            )
            if pool_label is not None:
                selection["poolLabel"] = pool_label
            if choice.link is not None:
                selected_receipt = await asyncio.to_thread(
                    limit_receipt,
                    app,
                    settings,
                    saved.revision,
                    choice.link,
                    choice_request,
                    running,
                    now,
                    pool_override=choice.pool,
                    raw_pool_override=choice.raw_pool,
                )
                selection.update(selected_receipt)
                resolved_row = {
                    "work_type": choice.work_type,
                    "tier": choice.tier,
                    "preset": choice.preset if choice.preset is not None else pin,
                    "agent": choice.link.agent_id,
                    "model": choice.link.model,
                    "effort": choice.link.effort,
                    "pool": choice.pool,
                    **(
                        {"permissionTier": choice.link.permission_tier}
                        if choice.link.permission_tier is not None
                        else {}
                    ),
                    **selected_receipt,
                }
            selection["skipped"] = [
                {
                    **item.payload(),
                    **await asyncio.to_thread(
                        limit_receipt,
                        app,
                        settings,
                        saved.revision,
                        item.link,
                        choice_request,
                        running,
                        now,
                        pool_override=item.pool,
                        raw_pool_override=item.raw_pool,
                    ),
                    "lines": [
                        asdict(line)
                        for _, line in (
                            item.lines
                            or candidate_lines(
                                settings,
                                item.link,
                                choice_request,
                                readings,
                                floors,
                                now,
                                pool_override=item.pool,
                                raw_pool_override=item.raw_pool,
                            )
                        )
                    ],
                }
                for item in choice.skipped
            ]
        available = choice.outcome == "pick"
        reason = choice.reason

    host_registry = getattr(app.state, "host_registry", None)
    host_live = (
        bool(host_registry.get(host_id))
        if host_registry is not None
        else (host_is_live(host_row) if host_row is not None else False)
    )
    project_view = (
        {
            "id": project_obj.id,
            "name": project_obj.name,
            "override": project_override,
            "blockedAgents": sorted(choice_request.blocked),
            "defaultAgent": default_agent_for_host_or_legacy(project_obj.config, host_id),
        }
        if project_obj is not None
        else None
    )
    from omnigent.server.session_choice import build_pool_state_summary

    summary_entries = build_pool_state_summary(
        settings,
        choice_request,
        readings,
        running,
        floors,
        cooldowns,
        now=now,
        work_type=matched_wt.id if (profile is not None and matched_wt is not None) else None,
        drain_locks=locks,
        settings_revision=saved.revision,
        pool_admissions=state.pool_admission.active(owner, now, host=host_id)
        if state is not None
        else (),
        route_holds=state.route_holds.active_for(owner, now) if state is not None else (),
    )
    pool_state = [entry.payload() for entry in summary_entries]
    host_info = {
        "id": host_id,
        "name": getattr(host_row, "name", None) or host_id,
        "online": host_live,
        "status": getattr(host_row, "status", None),
    }
    pool_admission_payload = (
        state.pool_admission.payload(owner, now, host=host_id) if state else []
    )
    if summary_only:
        return {
            "mode": "scoped",
            "revision": saved.revision,
            "savedRevision": saved.revision,
            "enabled": settings.enabled,
            "policyActive": active_on(settings, host_id),
            "available": available,
            "reason": reason,
            "targetHost": host_info,
            "requestedProfile": profile,
            "poolState": pool_state,
            "poolAdmission": pool_admission_payload,
        }
    return {
        "mode": "scoped",
        "revision": saved.revision,
        "savedRevision": saved.revision,
        "enabled": settings.enabled,
        "policyActive": active_on(settings, host_id),
        "available": available,
        "reason": reason,
        "targetHost": host_info,
        "project": project_view,
        "requestedProfile": profile,
        "profileMatched": profile_matched,
        "profiles": profiles_base,
        "eligibleProfiles": eligible_profiles,
        "selection": selection,
        "resolvedRow": resolved_row,
        "paused": paused_items,
        "pausedAgents": paused_agents,
        "exclusions": exclusions,
        "cooldowns": cooldowns,
        "poolAdmission": pool_admission_payload,
        "poolState": pool_state,
        "floors": floors_view,
        "runtime": stored.get("runtime"),
        "capabilities": capabilities,
    }
