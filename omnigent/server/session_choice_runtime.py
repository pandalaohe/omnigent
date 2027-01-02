"""Owner-scoped reads and create admission for the pure session selector."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC
from itertools import batched
from typing import Any, Literal, cast

from cachetools import TTLCache
from fastapi import HTTPException

from omnigent.entities import Conversation
from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.cxrouter_live_route import LIVE_ROUTE_STALE_SECONDS, LiveRoute
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, await_joined, to_thread_joined
from omnigent.models.model_reference import (
    ModelResolution,
    canonical_model,
    canonical_pool,
    canonical_pool_values,
)
from omnigent.quota_pace import QuotaTiers
from omnigent.router_refusal import parse_router_refusal
from omnigent.server.agent_quota import _ENDPOINT_ID_RE, QuotaContext
from omnigent.server.model_resolution import (
    read_provider_groups,
    resolve_catalog_model,
    usable_catalog,
)
from omnigent.server.session_choice import (
    CHOICE_LABEL,
    PAUSED_REASON,
    POOL_COOLDOWN_SECONDS,
    QUOTA_OR_ROUTE_FAULT_WHYS,
    SLOT_LABEL,
    Choice,
    ChoicePlan,
    ChoiceRequest,
    ChoiceState,
    DrainLock,
    Link,
    PermissionTierSource,
    ProviderAttempt,
    ProviderGroups,
    RunningIdentity,
    RunningSnapshot,
    SessionChoice,
    Skipped,
    WorkType,
    _candidate_link,
    _host_discovered_provider,
    _is_codex_harness_for_link,
    _paused_skip,
    _paused_skip_v2,
    _pool_limits_for,
    active_on,
    build_pool_state_summary,
    candidate_lines,
    candidate_period,
    candidate_period_for,
    canonical_provider_route,
    check_candidate_limits,
    choice_quota_product,
    codex_route_pool,
    cxrouter_pool_candidates,
    drain_position,
    evaluate_candidate_limits,
    holds_slot,
    is_mapped_codex_pool,
    model_notes,
    needs_route_model,
    ordered_links,
    parse_session_choice,
    peek_state_for,
    pinned_work_links,
    plan_choice,
    pool_block_skip,
    pool_of,
    pool_of_session,
    provider_route,
    quota_reset_at,
    ready_pool_keys,
    resolve_work_type,
    resolved_link,
    revalidate_drain_locks,
    router_group_quota_bypass_deadline,
    state_for,
    tile_line,
    unknown_quota_warning,
)
from omnigent.server.session_choice_external import (
    ExternalRefusal,
    external_admission_for,
    refusal_until,
    relay_reset_at,
    route_states,
)
from omnigent.server.user_preferences_store import SessionChoiceSnapshot
from omnigent.usage.contract import PoolAdmissionObservation, QuotaResolution
from omnigent.usage.route_holds import ROUTE_PROBE_INTERVAL, RouteAdmission, RouteHold
from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL, codex_model_endpoint

CHOICE_PROTOCOL_HEADER = "x-omnigent-session-choice"
_logger = logging.getLogger(__name__)


def choice_settings(app, owner):
    return choice_settings_snapshot(app, owner)[0]


def choice_settings_snapshot(app, owner):
    prefs = getattr(app.state, "user_preferences_store", None)
    if prefs is None:
        return SessionChoice(), SessionChoiceSnapshot()
    try:
        saved = prefs.session_choice_snapshot(owner)
        if error := saved.configuration_error:
            raise HTTPException(409, {"code": "session_choice_configuration", **error})
        return (
            (
                parse_session_choice(saved.document)
                if saved.document is not None
                else SessionChoice()
            ),
            saved,
        )
    except HTTPException:
        raise
    except Exception:
        _logger.exception("Session choice configuration read failed for %s", owner)
        raise HTTPException(409, {"code": "session_choice_configuration"}) from None


async def _flush_drain_closures(app, owner) -> bool:
    """Acknowledge observed closures only after the owner-scoped delete commits."""
    state = state_for(app)
    pending = state.pending_drain_closures.get(owner)
    if not pending:
        return True
    prefs = getattr(app.state, "user_preferences_store", None)
    try:
        if prefs is not None:
            await asyncio.to_thread(
                prefs.close_choice_drain_locks,
                owner,
                lambda lock: any(matches(lock) for _, matches in pending),
            )
    except Exception:
        _logger.exception("Could not clear session choice drain locks for %s", owner)
        return False
    state.quota_rejections.update(receipt for receipt, _ in pending if receipt is not None)
    del state.pending_drain_closures[owner]
    return True


async def _close_drain_locks(
    app, owner, *, receipt=None, pools=(), route=None, host=None, agent=None, drops=()
) -> bool:
    # Callers hold the owner lock. The first attempt includes locks saved while the receipt waited.
    retry_cutoff = time.time()
    first_attempt = True
    prefs = getattr(app.state, "user_preferences_store", None)
    groups = await asyncio.to_thread(read_provider_groups, prefs, owner) if pools else {}
    closed_pools = {canonical_pool(pool, groups) for pool in pools}
    closed_route = canonical_provider_route(route, groups) if route is not None else None

    def matches(lock: DrainLock) -> bool:
        if drops:
            # PUT may have carried the same lock into a newer settings revision.
            return lock.model_copy(update={"settings_revision": ""}) in observed_locks
        return (
            (first_attempt or lock.since <= retry_cutoff)
            and (not closed_pools or canonical_pool(lock.pool, groups) in closed_pools)
            and (
                closed_route is None
                or canonical_provider_route(lock.route, groups) == closed_route
            )
            and (host is None or lock.host_id == host)
            and (agent is None or lock.saved_link.agent_id == agent)
        )

    observed_locks = tuple(drop.model_copy(update={"settings_revision": ""}) for drop in drops)
    state_for(app).pending_drain_closures.setdefault(owner, []).append((receipt, matches))
    try:
        if await _flush_drain_closures(app, owner):
            return True
    finally:
        first_attempt = False
    # Retry a transient write failure before relying on in-process redelivery.
    return await _flush_drain_closures(app, owner)


async def _persist_admitted_drain(
    app, owner, snapshot, admitted, *, replacing: DrainLock | None = None
) -> bool:
    prefs = getattr(app.state, "user_preferences_store", None)
    if prefs is None:
        return False
    drain_task = asyncio.ensure_future(
        asyncio.to_thread(
            prefs.apply_drain_lock_delta,
            owner,
            snapshot,
            admitted=admitted,
            replace=replacing,
        )
    )
    try:
        return bool(await asyncio.shield(drain_task))
    except asyncio.CancelledError:
        committed = False
        with suppress(Exception):
            await await_cleanup_task(drain_task)
            committed = bool(drain_task.result())
        if committed:
            with suppress(Exception):
                await await_cleanup_task(
                    asyncio.ensure_future(_close_drain_locks(app, owner, drops=(admitted,)))
                )
        raise
    except Exception:
        _logger.exception("Could not persist session choice drain locks for %s", owner)
        return False


def _host_capabilities_for(
    app: Any,
    *,
    host_id: str | None = None,
    owner: str | None = None,
    hosts: Iterable[str] = (),
) -> tuple[str, ...]:
    registry = getattr(app.state, "host_registry", None)
    if registry is None:
        return ()
    candidate_hosts = (host_id,) if host_id else tuple(hosts)
    caps: list[str] = []
    for candidate in candidate_hosts:
        if not candidate:
            continue
        conn = registry.get(candidate)
        if conn is None:
            continue
        if owner is not None and (getattr(conn, "owner", None) or owner) != owner:
            continue
        for cap in getattr(conn.hello, "capabilities", ()) or ():
            if isinstance(cap, str):
                caps.append(cap)
    return tuple(dict.fromkeys(caps))


def session_identity(
    app,
    session,
    settings: SessionChoice | None = None,
    *,
    owner: str | None = None,
):
    """Use the configured pool for limit identity, and the launch route for events."""
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl, _resolve_llm_model
    from omnigent.server.session_collab import collab_owner_for

    model = (
        session.reported_model
        or session.model_override
        or _resolve_llm_model(
            session,
            agent_store=getattr(app.state, "agent_store", None),
            agent_cache=getattr(app.state, "agent_cache", None),
        )
    )
    host = routing_host_id(session, app.state.conversation_store)
    effective_owner = owner
    if effective_owner is None and host and getattr(app.state, "host_registry", None) is not None:
        perms = getattr(app.state, "permission_store", None)
        if perms is not None:
            effective_owner = collab_owner_for(session, app.state.conversation_store, perms)
    host_capabilities = _host_capabilities_for(app, host_id=host, owner=effective_owner)
    product = choice_quota_product(
        _resolve_harness_impl(
            session,
            agent_store=getattr(app.state, "agent_store", None),
            agent_cache=getattr(app.state, "agent_cache", None),
            preserve_acp_namespace=True,
        ),
        host_capabilities=host_capabilities,
    )
    route, _, launch_model = (session.model_override or "").partition("/")
    if (
        product == "codex"
        and route
        and launch_model
        and model
        and "/" not in model
        and (settings is None or codex_route_pool(settings, session.model_override, product))
    ):
        # A bare runner report changes the model name, not the launch route.
        model = f"{route}/{model}"
    return RunningIdentity(
        session.id,
        session.agent_id,
        host,
        model,
        product=product,
    )


def _session_provider_route(
    app, session, identity, model, route_pools, groups, *, use_launched=True
) -> str:
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(identity.host) if registry is not None and identity.host else None
    reports = getattr(connection.hello, "routes", {}) if connection is not None else None
    endpoint = _launched_endpoint(session) if use_launched else None
    # A connected older host can only match the legacy key before admission.
    if endpoint and (connection is None or reports):
        return json.dumps([identity.host, identity.agent, endpoint])
    return provider_route(
        identity.host,
        identity.agent,
        model,
        route_pools=route_pools,
        product=identity.product,
        groups=groups,
        host_routes=reports,
        harness=(
            _resolve_harness_impl(
                session,
                agent_store=getattr(app.state, "agent_store", None),
                agent_cache=getattr(app.state, "agent_cache", None),
                preserve_acp_namespace=True,
            )
            if hasattr(session, "harness_override") and hasattr(session, "agent_id")
            else None
        ),
        host_capabilities=getattr(connection.hello, "capabilities", ()) if connection else (),
    )


def _valid_bound_route(bound_route: object, groups: ProviderGroups) -> str | None:
    if not isinstance(bound_route, str) or not bound_route:
        return None
    try:
        saved_route = json.loads(bound_route)
    except ValueError:
        return None
    if (
        isinstance(saved_route, list)
        and len(saved_route) == 3
        and isinstance(saved_route[0], str)
        and saved_route[0]
        and isinstance(saved_route[1], str)
        and isinstance(saved_route[2], str)
    ):
        return json.dumps([saved_route[0], saved_route[1], canonical_pool(saved_route[2], groups)])
    return None


def _bound_or_host_route(
    session: Conversation,
    current: RunningIdentity,
    bound_route: object,
    host_route: str,
    groups: ProviderGroups,
) -> str:
    if (
        _launched_endpoint(session) is None
        and (canonical_bound := _valid_bound_route(bound_route, groups)) is not None
    ):
        saved_route = json.loads(canonical_bound)
        return json.dumps(
            [
                current.host or saved_route[0],
                current.agent or saved_route[1],
                saved_route[2],
            ]
        )
    return host_route


def _launched_endpoint(session: Conversation) -> str | None:
    try:
        binding, endpoint = json.loads(session.labels.get(LAUNCHED_ENDPOINT_LABEL, "null")) or (
            None,
            None,
        )
    except (TypeError, ValueError):
        return None
    return (
        endpoint
        if binding and binding == session.runner_id and isinstance(endpoint, str)
        else None
    )


def session_lines(app, session, settings, readings, products, floors, now):
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.session_collab import collab_owner_for

    owner = collab_owner_for(session, app.state.conversation_store, app.state.permission_store)
    groups = read_provider_groups(getattr(app.state, "user_preferences_store", None), owner)
    host = (
        routing_host_id(session, app.state.conversation_store)
        if settings.external_admission
        else None
    )
    if external_admission_for(settings, host, session.agent_id) is not None:
        return None, ()
    floors = canonical_pool_values(floors, groups)
    host_capabilities = _host_capabilities_for(
        app,
        host_id=routing_host_id(session, app.state.conversation_store),
        owner=owner,
    )
    tile = tile_of_session(
        session,
        settings,
        readings,
        products,
        agent_store=getattr(app.state, "agent_store", None),
        agent_cache=getattr(app.state, "agent_cache", None),
        groups=groups,
        host=host,
        host_capabilities=host_capabilities,
    )
    if tile is None:
        return None, ()
    identity = session_identity(app, session, settings, owner=owner)
    if any(
        scope.agent == identity.agent
        and (scope.host is None or identity.host is None or scope.host == identity.host)
        and (
            scope.model is None
            or identity.model is None
            or canonical_model(scope.model, groups) == canonical_model(identity.model, groups)
        )
        and (
            (
                rule.reserve is not None
                and bool(rule.reserve.model_fields_set & {"mode", "window", "stop_pct"})
            )
            or (rule.reserve is None and "reserve" in rule.model_fields_set)
        )
        and (
            (identity.host is None and scope.host is not None)
            or (identity.model is None and scope.model is not None)
        )
        for rule in settings.limit_rules
        for scope in rule.scopes
    ):
        _logger.warning("Session choice stop identity unavailable for %s", session.id)
        settings = settings.model_copy(update={"limit_rules": ()})
    # Legacy sessions without an agent can still have a product-level stop line.
    record = choice_record(session)
    if identity.product == "antigravity" and record:
        from omnigent.server.ag_admission import bound_member

        checks = record.get("legacyChecks")
        if isinstance(checks, dict) and "agMember" in checks:
            member = bound_member(record, readings.get(tile), now)
            if member is None:
                # Never fall back to the group's current pick for a bound session.
                return tile, ()
            readings = {**readings, tile: member}
    saved_raw = (
        record.get("rawPool")
        if isinstance(record, dict) and isinstance(record.get("rawPool"), str)
        else None
    )
    link = Link.model_validate(
        {"agent": identity.agent or "unknown", "model": identity.model, "meter": tile}
    )
    request = ChoiceRequest("", identity.host or "", products, provider_groups=groups)
    lines = candidate_lines(
        settings,
        link,
        request,
        readings,
        floors,
        now,
        pool_override=tile,
        raw_pool_override=saved_raw,
    )
    if settings.schema_version == 2:
        if record and isinstance(record.get("pool"), str) and record["pool"]:
            legacy_tile = tile
            legacy_raw = saved_raw
        else:
            legacy = settings.model_copy(update={"schema_version": 1})
            legacy_tile = tile_of_session(
                session,
                legacy,
                readings,
                products,
                agent_store=getattr(app.state, "agent_store", None),
                agent_cache=getattr(app.state, "agent_cache", None),
                groups=groups,
                host_capabilities=host_capabilities,
            )
            legacy_raw = None
        legacy_limits = (
            canonical_pool_values(settings.limits, groups, preferred=legacy_raw).get(legacy_tile)
            if legacy_tile is not None
            else None
        )
        legacy_lines = (
            (
                (
                    legacy_limits,
                    tile_line(
                        legacy_limits, readings.get(legacy_tile), floors.get(legacy_tile), now
                    ),
                ),
            )
            if legacy_tile is not None and legacy_limits is not None
            else ()
        )
        if any(line.state == "stop" for _, line in legacy_lines):
            return legacy_tile, legacy_lines
        return tile, (*legacy_lines, *lines[1:])
    return tile, lines


_STOP_PRODUCTS_TTL_S = 15.0
_STOP_PRODUCTS_ERROR_RETRY_S = 1.0


@dataclass
class _StopProducts:
    lock: threading.Lock = field(default_factory=threading.Lock)
    products: dict[str, str | None] | None = None
    retry_after: dict[str, float] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)


_stop_products_lock = threading.Lock()


def session_products(
    app, settings, *, host: str | None = None, owner: str | None = None, memoize: bool = False
):
    from omnigent.db.db_models import current_workspace_id

    host_capabilities = (
        _host_capabilities_for(app, host_id=host, owner=owner, hosts=settings.hosts)
        if host is not None or owner is not None
        else ()
    )
    agents = tuple(dict.fromkeys(link.agent_id for link in ordered_links(settings)))
    if not memoize:
        return _resolve_products(app, agents, host_capabilities)

    # Share only the configured agents' products. Sessions on the same host can have
    # different model rules, bound pools and manual releases, even between two calls.
    key = (current_workspace_id(), owner, host, host_capabilities, agents)
    with _stop_products_lock:
        cache = getattr(app.state, "stop_line_products", None)
        if cache is None:
            cache = app.state.stop_line_products = TTLCache(
                maxsize=256, ttl=_STOP_PRODUCTS_TTL_S, timer=time.monotonic
            )
        entry = cache.setdefault(key, _StopProducts())
    # Coalesce simultaneous misses without holding the cache lock over store reads.
    with entry.lock:
        if entry.products is None:
            products: dict[str, str | None] = {}
            retry_after: dict[str, float] = {}
            failures: dict[str, int] = {}
            to_resolve = agents
        else:
            now = time.monotonic()
            to_resolve = tuple(
                agent_id for agent_id, due_at in entry.retry_after.items() if now >= due_at
            )
            if not to_resolve:
                return dict(entry.products)
            products = dict(entry.products)
            retry_after = dict(entry.retry_after)
            failures = dict(entry.failures)
        for agent_id in to_resolve:
            product, failed = _resolve_agent_product(app, agent_id, host_capabilities)
            products[agent_id] = product
            if failed:
                count = failures.get(agent_id, 0) + 1
                failures[agent_id] = count
                delay = min(
                    _STOP_PRODUCTS_ERROR_RETRY_S * (2 ** (count - 1)), _STOP_PRODUCTS_TTL_S
                )
                retry_after[agent_id] = time.monotonic() + delay
            else:
                failures.pop(agent_id, None)
                retry_after.pop(agent_id, None)
        entry.products = products
        entry.retry_after = retry_after
        entry.failures = failures
        return dict(products)


def _is_permanent_agent_lookup_error(exc: BaseException) -> bool:
    from sqlalchemy.exc import StatementError

    from omnigent.util.uuid import InvalidUuidError

    return isinstance(exc, InvalidUuidError) or (
        isinstance(exc, StatementError) and isinstance(exc.orig, InvalidUuidError)
    )


def _resolve_agent_product(
    app: Any, agent_id: str, host_capabilities: tuple[str, ...]
) -> tuple[str | None, bool]:
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    failed = False

    def mark_error(exc: BaseException) -> None:
        nonlocal failed
        if not _is_permanent_agent_lookup_error(exc):
            failed = True

    product = choice_quota_product(
        _resolve_harness_impl(
            Conversation(
                id="",
                root_conversation_id="",
                created_at=0,
                updated_at=0,
                agent_id=agent_id,
            ),
            agent_store=getattr(app.state, "agent_store", None),
            agent_cache=getattr(app.state, "agent_cache", None),
            preserve_acp_namespace=True,
            on_error=mark_error,
        ),
        host_capabilities=host_capabilities,
    )
    return product, failed


def _resolve_products(app, agents, host_capabilities):
    return {
        agent_id: _resolve_agent_product(app, agent_id, host_capabilities)[0]
        for agent_id in agents
    }


def tile_of_session(
    session,
    settings,
    readings,
    products,
    *,
    agent_store=None,
    agent_cache=None,
    groups=None,
    host=None,
    enforcing=True,
    host_capabilities: Sequence[str] | None = None,
):
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl, _resolve_llm_model

    if (
        enforcing
        and external_admission_for(settings, host or session.host_id, session.agent_id) is not None
    ):
        return None
    product = choice_quota_product(
        _resolve_harness_impl(
            session,
            agent_store=agent_store,
            agent_cache=agent_cache,
            preserve_acp_namespace=True,
        ),
        host_capabilities=host_capabilities,
    )
    if settings.schema_version == 2:
        record = choice_record(session)
        if record and isinstance(record.get("pool"), str) and record["pool"]:
            return canonical_pool(record["pool"], groups or {})
        model = (
            session.reported_model
            or session.model_override
            or _resolve_llm_model(session, agent_store=agent_store, agent_cache=agent_cache)
        )
        link = next(
            (
                link
                for link in ordered_links(settings)
                if link.agent_id == session.agent_id
                and canonical_model(link.model or "", groups or {})
                == canonical_model(model or "", groups or {})
            ),
            Link(agent=session.agent_id or "unknown", model=model),
        )
        return pool_of(settings, link, product, groups)
    pool = pool_of_session(
        session,
        settings,
        product=product,
        model=session.reported_model
        or session.model_override
        or _resolve_llm_model(session, agent_store=agent_store, agent_cache=agent_cache),
        products=products,
        groups=groups,
        host_capabilities=host_capabilities,
    )
    if pool in readings:
        return pool
    if product == "codex" and is_mapped_codex_pool(settings, pool, groups or {}):
        return None
    if product is None:
        return None
    matches = [key for key, reading in readings.items() if reading.product == product]
    return matches[0] if len(matches) == 1 else None


def _host_caps_match(
    app: Any,
    *,
    host_id: str | None,
    owner: str,
    hosts: Iterable[str],
    expected_caps: tuple[str, ...],
) -> bool:
    return _host_capabilities_for(app, host_id=host_id, owner=owner, hosts=hosts) == expected_caps


def _has_ag_member(session):
    record = choice_record(session)
    checks = record.get("legacyChecks") if record else None
    return isinstance(checks, dict) and "agMember" in checks


def _stop_readings(app, session, owner, host, now, *, cache=None, default=None):
    """Only AG member bindings need host-specific reads during the owner scan."""
    if _has_ag_member(session):
        if not host:
            return {}
        if cache is not None and host in cache:
            return cache[host]
        readings = app.state.agent_quota_service.pool_readings(QuotaContext(owner, host), now=now)
        if cache is not None:
            cache[host] = readings
        return readings
    if default is not None:
        return default
    return app.state.agent_quota_service.pool_readings(QuotaContext(owner, None), now=now)


def stop_targets(app, owner, settings, readings, products, tiles, now, *, stopping=False):
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.session_collab import collab_owner_for

    store = app.state.conversation_store
    groups = read_provider_groups(getattr(app.state, "user_preferences_store", None), owner)
    owner_caps = _host_capabilities_for(app, owner=owner, hosts=settings.hosts)
    result = {tile: [] for tile in tiles}
    readings_by_host = {}
    products_by_host: dict[str | None, dict[str, str | None]] = {}
    after = None
    while True:
        page = store.list_conversations(
            kind=None,
            live_only=True,
            include_archived=False,
            limit=200,
            after=after,
        )
        for session in page.data:
            if (
                session.live_status != "running"
                or session.runner_last_seen is None
                or now - session.runner_last_seen > 300
                or session.labels.get("omnigent.wrapper") == "claude-code-native-ui-subagent"
                or collab_owner_for(session, store, app.state.permission_store) != owner
            ):
                continue
            session_host = routing_host_id(session, store)
            session_prods = products_by_host.get(session_host)
            if session_prods is None:
                # Skip re-resolving when this session's host matches owner-wide capabilities.
                session_prods = (
                    products
                    if products is not None
                    and _host_caps_match(
                        app,
                        host_id=session_host,
                        owner=owner,
                        hosts=settings.hosts,
                        expected_caps=owner_caps,
                    )
                    else {
                        **(products or {}),
                        **session_products(app, settings, host=session_host, owner=owner),
                    }
                )
                products_by_host[session_host] = session_prods
            if stopping and (settings.schema_version == 2 or _has_ag_member(session)):
                scoped = _stop_readings(
                    app,
                    session,
                    owner,
                    session_host,
                    now,
                    cache=readings_by_host,
                    default=readings,
                )
                tile, lines = session_lines(app, session, settings, scoped, session_prods, {}, now)
                if not any(line.state == "stop" for _, line in lines):
                    continue
            else:
                host_caps = _host_capabilities_for(
                    app,
                    host_id=session_host,
                    owner=owner,
                )
                tile = tile_of_session(
                    session,
                    settings,
                    readings,
                    session_prods,
                    agent_store=getattr(app.state, "agent_store", None),
                    agent_cache=getattr(app.state, "agent_cache", None),
                    groups=groups,
                    host=session_host if settings.external_admission else None,
                    enforcing=stopping,
                    host_capabilities=host_caps,
                )
            if tile in result:
                result[tile].append(session.id)
        if not page.has_more or page.last_id is None:
            return {tile: tuple(ids) for tile, ids in result.items()}
        after = page.last_id


def _stopped_tile(app, conv, resolved=None, *, memoize_products=False):
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.session_collab import collab_owner_for

    def read():
        owner = collab_owner_for(conv, app.state.conversation_store, app.state.permission_store)
        settings = choice_settings(app, owner)
        if not any(
            cap.reserve and cap.reserve.stop_pct is not None for cap in settings.limits.values()
        ) and not any(
            rule.reserve and rule.reserve.stop_pct is not None for rule in settings.limit_rules
        ):
            return None
        now = time.time()
        session_host = routing_host_id(conv, app.state.conversation_store)
        readings = _stop_readings(app, conv, owner, session_host, now)
        floors = app.state.user_preferences_store.choice_floor_off(owner)
        expected_caps = (
            resolved[2]
            if resolved is not None and len(resolved) > 2
            else _host_capabilities_for(app, owner=owner, hosts=settings.hosts)
        )
        # Re-resolve when settings or host capabilities changed, to avoid stale pool mappings.
        host_prods = (
            resolved[1]
            if resolved is not None
            and resolved[0] == settings
            and _host_caps_match(
                app,
                host_id=session_host,
                owner=owner,
                hosts=settings.hosts,
                expected_caps=expected_caps,
            )
            else session_products(
                app, settings, host=session_host, owner=owner, memoize=memoize_products
            )
        )
        tile, lines = session_lines(
            app,
            conv,
            settings,
            readings,
            host_prods,
            floors,
            now,
        )
        return next(((tile, line) for _, line in lines if line.state == "stop"), None)

    return _read(app, conv.id, "stop line", read, None)


def stopped_line(app, conv):
    stopped = _stopped_tile(app, conv, memoize_products=True)
    return stopped[1] if stopped else None


def stop_line_text(tile, line):
    return (
        f"Stopped: {tile} {line.window} has {line.remaining_pct}% left, at or below "
        f"the stop line {line.stop_line_pct}%. Release it in Settings → Session routing, "
        f"or wait until {line.clears_at}."
    )


def refuse_if_stopped(app, conv):
    from omnigent.errors import ErrorCode, OmnigentError

    stopped = _stopped_tile(app, conv)
    if stopped is not None:
        raise OmnigentError(stop_line_text(*stopped), code=ErrorCode.QUOTA_STOPPED)


async def enforce_stop_lines(app):
    from datetime import datetime

    from omnigent.db.db_models import workspace_scope
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.server.peer_sweeper import PeerSweeper
    from omnigent.server.routes._sessions.helpers import _publish_external_conversation_item
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import QUOTA_STOPPED_AT_LABEL_KEY

    prefs = app.state.user_preferences_store
    if prefs is None:
        return
    owners = await asyncio.to_thread(prefs.stop_line_owners)
    semaphore = asyncio.Semaphore(8)

    async def cut(owner, sid, resolved):
        async with semaphore:
            try:
                conv = await asyncio.to_thread(app.state.conversation_store.get_conversation, sid)
                if conv is None:
                    return
                if (
                    conv.live_status != "running"
                    or conv.runner_last_seen is None
                    or time.time() - conv.runner_last_seen > 300
                ):
                    return
                # Quota is reread at the cut: a recovery after the scan must not stop it.
                stopped = await asyncio.to_thread(_stopped_tile, app, conv, resolved)
                if stopped is None:
                    return
                tile, line = stopped
                result = await app.state.quota_stop_post_event(
                    PeerSweeper._synthetic_request(sid, app),
                    sid,
                    SessionEventInput(type="stop_session", data={}),
                    acting_user_id=owner,
                )
                if (
                    not isinstance(result, dict)
                    or result.get("queued") is not False
                    or result.get("stopped") is False
                ):
                    _logger.warning("Quota stop did not stop session %s", sid)
                    return
                day = datetime.now(UTC).strftime("%Y%m%d")
                await asyncio.to_thread(
                    app.state.conversation_store.set_labels,
                    sid,
                    {QUOTA_STOPPED_AT_LABEL_KEY: str(int(time.time()))},
                )
                items = await asyncio.to_thread(
                    app.state.conversation_store.append,
                    sid,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=f"quota-stop-{sid}",
                            stable_id=hashlib.sha256(
                                f"quota-stop-{sid}-{tile}-{day}".encode()
                            ).hexdigest()[:32],
                            data=MessageData(
                                role="assistant",
                                agent="system",
                                content=[
                                    {"type": "output_text", "text": stop_line_text(tile, line)}
                                ],
                            ),
                        )
                    ],
                )
                for item in items:
                    if not item.deduplicated:
                        _publish_external_conversation_item(sid, item)
            except Exception:
                _logger.exception("Quota stop failed for session %s", sid)

    for workspace, owner, settings in owners:
        with workspace_scope(workspace):
            try:
                now = time.time()
                readings = await asyncio.to_thread(
                    app.state.agent_quota_service.pool_readings, QuotaContext(owner, None), now=now
                )
                floors = await asyncio.to_thread(prefs.choice_floor_off, owner)
                groups = await asyncio.to_thread(read_provider_groups, prefs, owner)
                limits = canonical_pool_values(settings.limits, groups)
                floors = canonical_pool_values(floors, groups)
                stopped = {
                    tile
                    for tile, cap in limits.items()
                    if tile_line(cap, readings.get(tile), floors.get(tile), now).state == "stop"
                }
                if settings.schema_version == 2:
                    stopped.update(readings)
                else:
                    # The current group pick can be healthy while a bound member is not.
                    from omnigent.usage.ag_router import POOLS

                    stopped.update(
                        tile
                        for tile in POOLS
                        if tile in limits
                        and limits[tile].reserve is not None
                        and limits[tile].reserve.stop_pct is not None
                    )
                if not stopped:
                    continue
                products = await asyncio.to_thread(session_products, app, settings, owner=owner)
                owner_caps = await asyncio.to_thread(
                    _host_capabilities_for, app, owner=owner, hosts=settings.hosts
                )
                targets = await asyncio.to_thread(
                    stop_targets,
                    app,
                    owner,
                    settings,
                    readings,
                    products,
                    stopped,
                    now,
                    stopping=True,
                )
                await asyncio.gather(
                    *(
                        cut(owner, sid, (settings, products, owner_caps))
                        for ids in targets.values()
                        for sid in ids
                    )
                )
            except Exception:
                _logger.exception("Quota stop round failed for owner %s", owner)


def codex_relay_route(app: Any, owner: str, host: str) -> LiveRoute | None:
    from omnigent.host.frames import HARNESS_ADMISSION_MAX_AGE_S
    from omnigent.server.auth import RESERVED_USER_LOCAL

    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(host) if registry is not None else None
    sample = getattr(connection, "codex_relay_route", None)
    if connection is None or sample is None or (connection.owner or RESERVED_USER_LOCAL) != owner:
        return None
    received_at, route = sample
    if (
        time.monotonic() - received_at >= HARNESS_ADMISSION_MAX_AGE_S
        or time.time() - route.at > LIVE_ROUTE_STALE_SECONDS
    ):
        return None
    return route


def relay_pool_label(
    settings: SessionChoice, choice: Choice, request: ChoiceRequest, live: LiveRoute | None
) -> str | None:
    if request.codex_relay_route is not None:
        return None
    if live is None or choice.link is None or choice.pool is None:
        return None
    if request.products.get(choice.link.agent_id) != "codex":
        return None
    pools = settings.codex_route_pools
    configured_pool = pools.get("cxrouter")
    if configured_pool is None or choice.pool != canonical_pool(
        configured_pool, request.provider_groups
    ):
        return None
    prefix, separator, _ = (choice.link.model or "").partition("/")
    if not separator or prefix != "cxrouter":
        return None
    live_pool = pools.get(live.route)
    if live_pool is None:
        return None
    label = canonical_pool(live_pool, request.provider_groups)
    return label if label != choice.pool else None


def _owner_pool_from_record(conv: Conversation) -> str | None:
    record = choice_record(conv)
    pool = record.get("pool") if record else None
    return pool if isinstance(pool, str) and pool else None


def _has_non_pending_items(store: Any, session_id: str) -> bool:
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    page = store.list_items(session_id, limit=50)
    return any(item.response_id != PENDING_INPUT_RESPONSE_ID for item in page.data)


def _pending_input_conflicts_rebind(store: Any, session_id: str) -> bool:
    from omnigent.server.startup_inputs import saved_startup_options

    for item in store.list_pending_inputs(session_id):
        startup = saved_startup_options(item)
        if startup is not None and (
            startup.model_override is not None or startup.tools is not None
        ):
            return True
    return False


def _admitted_slot_expiry(store: Any, host: str, pool: str | None, now: float) -> float | None:
    if not pool:
        return None
    prefix = f"admitted@{host}@{pool}@"
    expiries: list[float] = []
    for marker in store.list_label_values(SLOT_LABEL).values():
        if not marker.startswith(prefix):
            continue
        try:
            ts = float(marker.rsplit("@", 1)[-1])
        except ValueError:
            continue
        if math.isfinite(ts) and now - ts < 120.0:
            expiries.append(ts + 120.0)
    return min(expiries) if expiries else None


_UNSET_REBIND: Any = object()


@dataclass(frozen=True)
class ChoiceReleasePlan:
    """Pure admission/cancellation decision produced by ``plan_release_choice``."""

    action: Literal["admit", "wait", "abort_outage", "abort_denied"]
    marker: str = ""
    next_slot_value: str | None = None
    payload_labels: dict[str, str] = field(default_factory=dict)
    retry_at: float | None = None
    fault_reason: str | None = None
    affected_pools: tuple[str, ...] = ()
    affected_routes: tuple[str, ...] = ()
    owner: str | None = None
    work_type: str | None = None
    clears_at: float | None = None
    update_model_override: Any = _UNSET_REBIND
    update_reasoning_effort: Any = _UNSET_REBIND
    rebound_from: dict[str, Any] | None = None
    drain_swap: tuple[DrainLock, DrainLock] | None = None
    pool: str | None = None
    commit_route: Callable[[], Awaitable[RouteAdmission | Literal["cancelled"]]] | None = field(
        default=None, repr=False, compare=False
    )


def choice_labels(
    choice: Choice,
    pool_route: str,
    pool_label: str | None = None,
    *,
    choice_revision: str | None = None,
) -> dict[str, str]:
    payload = {**choice.payload(), "poolRoute": pool_route}
    if choice.raw_pool is not None and choice.raw_pool != choice.pool:
        payload["rawPool"] = choice.raw_pool
    # Display only: the relay's live route, never the selector's pool.
    if pool_label is not None:
        payload["poolLabel"] = pool_label
    effective_rev = choice_revision or choice.saved_revision
    if effective_rev is not None:
        payload["choice_revision"] = effective_rev
    return _payload_labels(payload)


def _payload_labels(payload: dict[str, Any]) -> dict[str, str]:
    from omnigent.server.json_labels import encode_json_labels
    from omnigent.server.model_resolution import resolution_labels

    metadata: dict[str, Any] = {"pool": payload.get("pool")}
    if payload.get("choice_revision") is not None:
        metadata["choice_revision"] = payload["choice_revision"]
    return {
        **encode_json_labels(CHOICE_LABEL, payload, metadata=metadata),
        **resolution_labels(payload.get("notes", [])),
    }


def choice_record(session: Conversation) -> dict[str, Any] | None:
    from omnigent.server.json_labels import decode_json_labels

    record = decode_json_labels(session.labels, CHOICE_LABEL)
    return record if isinstance(record, dict) else None


def choice_revision_for(session: Conversation) -> str | None:
    record = choice_record(session)
    if record is not None:
        rev = record.get("choice_revision") or record.get("savedRevision")
        if isinstance(rev, str) and rev:
            return rev
    raw = session.labels.get(CHOICE_LABEL)
    if isinstance(raw, str) and raw:
        try:
            meta = json.loads(raw)
        except ValueError:
            return None
        if isinstance(meta, dict):
            rev = meta.get("choice_revision") or meta.get("savedRevision")
            if isinstance(rev, str) and rev:
                return rev
    return None


class ProviderRouteLimited(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            409, {"code": "provider_route_limited", "message": "Provider route is limited"}
        )


def _route_snapshot_store(app):
    return getattr(getattr(app.state, "agent_quota_service", None), "snapshot_store", None)


def _reported_route(app: Any, owner: str, route: str) -> bool:
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_collab import collab_owner_for

    try:
        host, agent, provider = json.loads(route)
    except (ValueError, TypeError):
        return False
    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(host) if registry is not None and isinstance(host, str) else None
    if connection is not None and (connection.owner or RESERVED_USER_LOCAL) == owner:
        if any(
            provider in report.providers.values() or (provider == "launcher" and report.launcher)
            for report in getattr(connection.hello, "routes", {}).values()
        ):
            return True
    conversations = getattr(app.state, "conversation_store", None)
    list_convs = getattr(conversations, "list_conversations", None)
    if conversations is None or not callable(list_convs) or not isinstance(host, str):
        return False
    permission_store = getattr(app.state, "permission_store", None)
    cursor: str | None = None
    while True:
        page: Any = list_convs(
            limit=200,
            after=cursor,
            kind=None,
            host_id=host,
            include_archived=False,
        )
        items: Any = getattr(page, "data", None)
        if not isinstance(items, (list, tuple)):
            break
        for conv in items:
            if collab_owner_for(conv, conversations, permission_store) != owner:
                continue
            record = choice_record(conv)
            if record is not None and record.get("poolRoute") == route:
                return True
            if (
                conv.agent_id == agent
                and _launched_endpoint(conv) == provider
                and routing_host_id(conv, conversations) == host
            ):
                return True
        if not getattr(page, "has_more", False):
            break
        next_cursor = getattr(page, "last_id", None)
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        cursor = next_cursor
    return False


def _hydrate_route_holds(
    app: Any, state: ChoiceState, owner: str, now: float, *, prune=True
) -> None:
    store = _route_snapshot_store(app)
    if store is None:
        return
    state.route_holds.hydrate(
        owner,
        store,
        now,
        prune=prune,
        visible=lambda route: _reported_route(app, owner, route),
    )
    for key in tuple(state.refusals):
        if key[0] != owner:
            continue
        hold = state.route_holds.get(owner, key[2])
        if hold is None or hold.state != "stopped" or not hold.active(now):
            state.refusals.pop(key, None)


def _session_admission_route(app: Any, session: Conversation, host: str, owner: str) -> str:
    identity = session_identity(app, session, owner=owner)
    identity = replace(identity, host=host)
    settings = SessionChoice()
    with suppress(HTTPException):
        settings = choice_settings(app, owner)
    groups = read_provider_groups(getattr(app.state, "user_preferences_store", None), owner)
    return _session_provider_route(
        app,
        session,
        identity,
        identity.model,
        settings.codex_route_pools,
        groups,
        use_launched=False,
    )


_UNSET = object()


def _quota_route_query_params(
    *,
    host: str | None,
    agent_id: str | None,
    product: str | None,
    model: str | None,
    pool: str,
    raw_pool: str | None,
    route: str,
    groups: ProviderGroups,
    host_routes: Mapping[str, Any] | None,
    harness: str | None = None,
    saved_route: str | None = None,
    has_bound_routes: bool = False,
    endpoint_override: Any = _UNSET,
) -> dict[str, Any]:
    try:
        binding = json.loads(route)
        provider = binding[2]
    except (ValueError, IndexError, TypeError):
        binding = None
        provider = "default"
    is_launcher = provider == "launcher"
    m_prefix, m_sep, _ = (model or "").partition("/")
    route_prefix = m_prefix if m_sep else None
    host_route = (host_routes or {}).get(product) if product else None
    reported = (
        (
            codex_model_endpoint(host_route, model, harness)
            or host_route.providers.get(m_prefix if m_sep else host_route.default_provider)
        )
        if product == "codex" and host_route is not None
        else None
    )
    canonical_saved = _valid_bound_route(saved_route, groups)
    if endpoint_override is not _UNSET:
        endpoint = (
            None if endpoint_override in {None, "", "default", "launcher"} else endpoint_override
        )
        # Any known runner endpoint requires exact endpoint evidence, even without hello or pin.
        endpoint_pinned = bool(endpoint)
    else:
        endpoint = None if provider in {"default", "launcher"} else provider
        endpoint_pinned = bool(endpoint)
        if product == "codex":
            saved_explicit_ep = bool(
                has_bound_routes
                and (
                    route == saved_route
                    or (canonical_saved is not None and route == canonical_saved)
                )
                and binding == [host, agent_id, provider]
                and provider not in {pool, raw_pool, route_prefix}
                and isinstance(provider, str)
                and _ENDPOINT_ID_RE.fullmatch(provider)
            )
            if saved_explicit_ep:
                endpoint = provider
                endpoint_pinned = True
            else:
                endpoint = reported if provider == reported else None
                endpoint_pinned = endpoint is not None
    official_provider = provider == "default" or (
        product == "antigravity" and provider == "launcher"
    )
    host_official = (
        (host_route.official or (product == "antigravity" and host_route.launcher))
        if host_route is not None
        else True
    )
    is_official = bool(
        product and official_provider and route_prefix in {None, product} and host_official
    )
    return {
        "pool": pool,
        "route": route,
        "product": product,
        "endpoint": endpoint,
        "require_exact_endpoint_for_clear": endpoint_pinned,
        "is_launcher": is_launcher,
        "is_official": is_official,
        "model": model,
    }


def _filter_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


def _recoverable_for_candidate(
    recoverable: Mapping[tuple[str, str | None, str, str], float],
    *,
    link: Link,
    pool: str,
    routes: Sequence[str],
    raw_link: Link | None = None,
) -> dict[str, float]:
    scoped: dict[str, float] = {}
    for route in dict.fromkeys(routes):
        evidence_at = recoverable.get((link.agent_id, link.model, pool, route))
        if evidence_at is None and raw_link is not None and raw_link.model != link.model:
            evidence_at = recoverable.get((raw_link.agent_id, raw_link.model, pool, route))
        if evidence_at is not None:
            scoped[route] = evidence_at
    return scoped


def _route_provider(route: str) -> str | None:
    try:
        binding = json.loads(route)
    except (TypeError, ValueError):
        return None
    if isinstance(binding, list) and len(binding) == 3 and isinstance(binding[2], str):
        return binding[2]
    return None


def _observed_route_prefix(model: str | None, default_provider: str | None) -> str | None:
    prefix, separator, _name = (model or "").partition("/")
    return prefix if separator else default_provider


def _recovery_clear_evidence(
    settings: SessionChoice,
    request: ChoiceRequest,
    route: str,
    *,
    agent_id: str | None,
    model: str | None,
    pool: str,
    recoverable: Mapping[tuple[str, str | None, str, str], float] | None,
    product: str | None,
    harness: str | None,
    endpoint_wide: bool = False,
) -> tuple[bool, float | None]:
    """Return whether all route users are covered and the oldest clear evidence."""
    provider = _route_provider(route)
    if provider is None or agent_id is None:
        return False, None
    if endpoint_wide:
        if recoverable is None:
            return False, None
        key = (agent_id, model, pool, route)
        if key in request.recoverable_model_scoped:
            return False, None
        value = recoverable.get(key)
        return (True, float(value)) if value is not None else (False, None)
    from omnigent.runtime.instruction_layers import quota_product_for_harness

    route_product = (
        quota_product_for_harness(harness, host_capabilities=request.host_capabilities)
        or product
        or (request.products.get(agent_id) if agent_id else None)
    )
    host_route = request.host_routes.get(route_product or "")
    declared = (
        [
            name
            for name, endpoint in host_route.providers.items()
            if provider not in {"default", "launcher"} and endpoint == provider
        ]
        if host_route is not None
        else []
    )
    # A model-specific binding is an additional user of the shared endpoint.
    # Evidence for a sibling model (even with the same prefix) cannot clear it.
    uncovered_models = {
        name
        for name in getattr(host_route, "model_endpoints", {})
        if host_route is not None
        and route_product == "codex"
        and codex_model_endpoint(host_route, name, "codex-native") == provider
    }
    if not declared and _ENDPOINT_ID_RE.fullmatch(provider):
        return False, None
    current = (agent_id, model, pool)
    rec_map = recoverable or {}
    evidence_times: list[float] = []
    if recoverable is not None:
        current_key = (agent_id, model, pool, route)
        if current_key in request.recoverable_model_scoped:
            return False, None
        current_evidence = rec_map.get(current_key)
        if current_evidence is None:
            return False, None
        evidence_times.append(float(current_evidence))
    covered_prefixes: set[str] = set()

    def _mark_covered(candidate_model: str | None, candidate_harness: str | None) -> None:
        if not declared or host_route is None:
            return
        if candidate_model and candidate_harness == "codex-native":
            uncovered_models.discard(candidate_model)
        prefix = _observed_route_prefix(candidate_model, host_route.default_provider)
        if prefix is not None and prefix in declared:
            covered_prefixes.add(prefix)

    _mark_covered(model, harness)
    raw_links: list[Link] = []
    for tiers in settings.hosts.get(request.host, {}).values():
        for tier in tiers:
            for row in tier:
                raw_links.extend(row.links)
    for preset in settings.presets:
        raw_links.extend(preset.links)
    for raw_link in raw_links:
        cand = _candidate_link(settings, raw_link, request)
        peer_product = request.products.get(cand.agent_id, cand.agent_id)
        peer_pool = pool_of(settings, cand, peer_product, request.provider_groups)
        routes = cand._bound_routes or (
            provider_route(
                request.host,
                cand.agent_id,
                cand.model,
                route_pools=settings.codex_route_pools,
                product=peer_product,
                groups=request.provider_groups,
                host_routes=request.host_routes,
                harness=request.harnesses.get(cand.agent_id),
                host_capabilities=request.host_capabilities,
            ),
        )
        if route not in routes:
            continue
        identity = (cand.agent_id, cand.model, peer_pool)
        if identity == current:
            _mark_covered(cand.model, request.harnesses.get(cand.agent_id))
            continue
        scoped = _recoverable_for_candidate(
            rec_map, link=cand, raw_link=raw_link, pool=peer_pool, routes=(route,)
        )
        if not scoped:
            return False, None
        peer_keys = [(cand.agent_id, cand.model, peer_pool, route)]
        if raw_link.model != cand.model:
            peer_keys.append((raw_link.agent_id, raw_link.model, peer_pool, route))
        if any(
            key in request.recoverable_model_scoped and rec_map.get(key) is not None
            for key in peer_keys
        ):
            return False, None
        if recoverable is not None:
            evidence_times.append(float(scoped[route]))
        _mark_covered(cand.model, request.harnesses.get(cand.agent_id))
    if uncovered_models or not all(prefix in covered_prefixes for prefix in declared):
        return False, None
    if recoverable is None:
        return True, None
    return True, min(evidence_times)


async def commit_release_reservation(
    conversations: Any,
    session_id: str,
    *,
    expected: Mapping[str, str | None],
    upserts: dict[str, str],
    plan: ChoiceReleasePlan | None,
) -> Literal["admitted", "lost", "blocked"]:
    """Reserve labels before a route probe and restore this reservation on failure."""
    from omnigent.stores.conversation_store import LabelGroupChange

    previous: dict[str, str] | None = None

    def reserve(labels: dict[str, str]) -> LabelGroupChange:
        nonlocal previous
        if any(labels.get(key) != value for key, value in expected.items()):
            previous = None
            return LabelGroupChange({}, set())
        previous = {key: labels[key] for key in upserts if key in labels}
        return LabelGroupChange(upserts, set())

    def restore(labels: dict[str, str]) -> LabelGroupChange:
        assert previous is not None
        if any(labels.get(key) != value for key, value in {**expected, **upserts}.items()):
            return LabelGroupChange({}, set())
        return LabelGroupChange(previous, set(upserts) - previous.keys())

    reservation = asyncio.ensure_future(
        asyncio.to_thread(conversations.mutate_label_group, session_id, "omnigent.", reserve)
    )
    admitted = False
    try:
        try:
            await asyncio.shield(reservation)
        except asyncio.CancelledError:
            await await_cleanup_task(reservation)
            reservation.result()
            raise
        if previous is None:
            return "lost"
        if plan is not None and plan.commit_route is not None:
            outcome = await plan.commit_route()
            if outcome == "cancelled":
                raise asyncio.CancelledError()
            if outcome == "blocked":
                return "blocked"
        admitted = True
        return "admitted"
    finally:
        if not admitted and previous is not None:
            await await_cleanup_task(
                asyncio.ensure_future(
                    asyncio.to_thread(
                        conversations.mutate_label_group, session_id, "omnigent.", restore
                    )
                )
            )


async def _admit_routes_joined(
    route_holds: Any,
    owner: str,
    routes: Sequence[str],
    store: Any,
    now: float,
    *,
    recoverable: Mapping[str, float],
    recovery_deadlines: Mapping[str, float],
    clear_recoverable: bool = True,
    clear_evidence: Mapping[str, float] | None = None,
    quota_bypass_deadlines: Mapping[str, float] | None = None,
    quota_bypass_validator: Callable[[str, float], bool] | None = None,
) -> RouteAdmission | Literal["cancelled"]:
    """Join admission on cancellation and keep any route changes that already committed."""
    cancel_event = threading.Event()
    admit_task = asyncio.ensure_future(
        asyncio.to_thread(
            route_holds.admit_routes,
            owner,
            routes,
            store,
            now,
            recoverable=recoverable,
            cancel_event=cancel_event,
            recovery_deadlines=recovery_deadlines,
            clear_recoverable=clear_recoverable,
            clear_evidence=clear_evidence,
            quota_bypass_deadlines=quota_bypass_deadlines,
            quota_bypass_validator=quota_bypass_validator,
        )
    )
    try:
        return await asyncio.shield(admit_task)
    except asyncio.CancelledError:
        cancel_event.set()
        await await_cleanup_task(admit_task)
        return "committed" if admit_task.result() == "committed" else "cancelled"


def _session_route_scope(
    app: Any,
    owner: str,
    session: Conversation,
    identity: RunningIdentity,
    groups: ProviderGroups,
    connection: Any,
) -> ChoiceRequest:
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    harness = (
        _resolve_harness_impl(
            session,
            agent_store=getattr(app.state, "agent_store", None),
            agent_cache=getattr(app.state, "agent_cache", None),
            preserve_acp_namespace=True,
        )
        if identity.product == "codex" and hasattr(session, "harness_override")
        else None
    )
    hello = getattr(connection, "hello", None)
    return ChoiceRequest(
        owner=owner,
        host=identity.host or "",
        products={session.agent_id: identity.product}
        if session.agent_id and identity.product
        else {},
        harnesses={session.agent_id: harness} if session.agent_id and harness else {},
        provider_groups=groups,
        host_routes=getattr(hello, "routes", {}),
        host_capabilities=tuple(getattr(hello, "capabilities", ())),
        effective_models={session.agent_id: identity.model}
        if session.agent_id and identity.model
        else {},
    )


def _reconcile_route_hold_with_quota(
    app: Any,
    session: Conversation,
    host: str,
    owner: str,
    route: str,
    now: float,
    state: ChoiceState,
    *,
    endpoint_override: Any = _UNSET,
) -> tuple[float, float, bool] | None:
    hold = state.route_holds.get(owner, route)
    if (
        hold is None
        or not hold.blocks(now)
        or hold.state != "limited"
        or hold.code != "relay_limit"
    ):
        return None
    service = getattr(app.state, "agent_quota_service", None)
    resolve_fn = getattr(service, "resolve_quota", None)
    if service is None or not callable(resolve_fn):
        return None
    try:
        from omnigent.server.user_preferences_store import read_authoritative_collab_policy

        identity = replace(session_identity(app, session, owner=owner), host=host)
        settings = choice_settings(app, owner)
        prefs = getattr(app.state, "user_preferences_store", None)
        collab, groups = read_authoritative_collab_policy(prefs, owner)
        authoritative_collab = replace(collab, session_choice=settings)
        floors = (
            canonical_pool_values(prefs.choice_floor_off(owner), groups)
            if prefs is not None
            else {}
        )
        period_rules: dict[tuple[str, str | None], str] = {}
        for rule in authoritative_collab.quota_period_rules:
            period_rules.setdefault((rule["agent"], rule.get("model")), rule["period"])
        cand_period = (
            candidate_period_for(period_rules, groups, session.agent_id, identity.model)
            if session.agent_id is not None
            else None
        )
        registry = getattr(app.state, "host_registry", None)
        connection = registry.get(host) if registry is not None else None
        host_routes = getattr(connection.hello, "routes", {}) if connection is not None else {}
        record = choice_record(session)
        bound_pool = record.get("pool") if record else None
        raw_pool = (
            record.get("rawPool") if record and isinstance(record.get("rawPool"), str) else None
        )
        canon_model = canonical_model(identity.model or "", groups)
        default_pool = f"{identity.product or session.agent_id}:{canon_model}"
        pool = (
            canonical_pool(bound_pool, groups)
            if isinstance(bound_pool, str) and bound_pool
            else codex_route_pool(settings, identity.model, identity.product, groups)
            or default_pool
        )
        saved_route = (
            record.get("poolRoute")
            if record and isinstance(record.get("poolRoute"), str)
            else None
        )
        link_fields: dict[str, Any] = {"agent": session.agent_id}
        if identity.model is not None:
            link_fields["model"] = identity.model
        if record:
            if "meter" in record and record["meter"] is not None:
                link_fields["meter"] = record["meter"]
            if "maxRunning" in record and record["maxRunning"] is not None:
                link_fields["maxRunning"] = record["maxRunning"]
        session_link = Link.model_validate(link_fields)
        if isinstance(bound_pool, str) and bound_pool:
            object.__setattr__(session_link, "_bound_pool", bound_pool)
        if raw_pool is not None:
            object.__setattr__(session_link, "_bound_raw_pool", raw_pool)
        route_scope_request = _session_route_scope(
            app, owner, session, identity, groups, connection
        )
        harness = route_scope_request.harnesses.get(session.agent_id) if session.agent_id else None
        params = _quota_route_query_params(
            harness=harness,
            host=host,
            agent_id=session.agent_id,
            product=identity.product,
            model=identity.model,
            pool=pool,
            raw_pool=raw_pool,
            route=route,
            groups=groups,
            host_routes=host_routes,
            saved_route=saved_route,
            has_bound_routes=bool(saved_route),
            endpoint_override=endpoint_override,
        )
        member_limits = {
            **settings.limits,
            **canonical_pool_values(settings.limits, groups),
        }
        flags = record.get("flags", ()) if record else ()
        clear_recoverable = _recovery_clear_evidence(
            settings,
            route_scope_request,
            route,
            agent_id=session.agent_id,
            model=identity.model,
            pool=pool,
            recoverable=None,
            product=identity.product,
            harness=harness,
        )[0]
        kwargs = _filter_supported_kwargs(
            cast(Callable[..., Any], resolve_fn),
            {
                "host_id": host,
                "product": params["product"],
                "endpoint": params["endpoint"],
                "infer_endpoint": False,
                "require_exact_endpoint_for_clear": params["require_exact_endpoint_for_clear"],
                "is_launcher": params["is_launcher"],
                "is_official": params["is_official"],
                "model": params["model"],
                "candidate_period": cand_period,
                "member_limits": member_limits,
                "member_floors": floors,
                "raw_pool": raw_pool,
                "link": session_link,
                "work_type_id": record.get("work_type") if record else None,
                "user_named": "user_named" in flags,
                "route_holds": state.route_holds,
                "mutate_route_holds": False,
                "collab_settings": authoritative_collab,
                "model_groups": groups,
            },
        )
        resolved = resolve_fn(owner, pool, route, now, **kwargs)
        evidence_at = getattr(resolved, "_clear_evidence_at", None)
        deadline = getattr(resolved, "_clear_valid_until", None)
        if evidence_at is None or deadline is None:
            return None
        endpoint_wide = bool(getattr(resolved, "_clear_endpoint_wide", False))
        model_scoped = bool(getattr(resolved, "_clear_model_scoped", False))
        return (
            float(evidence_at),
            float(deadline),
            endpoint_wide or (clear_recoverable and not model_scoped),
        )
    except Exception:
        _logger.warning("Route hold quota reconciliation unavailable", exc_info=True)
        return None


def _pool_still_ready_validator(
    state: ChoiceState,
    owner: str,
    host: str,
    pool: str,
    groups: ProviderGroups,
    *,
    reading_id: str | None = None,
    pick: str | None = None,
) -> Callable[[str, float], bool]:
    """Build a pure in-memory check revalidating current owner/host/pool admission at commit."""
    check_keys = tuple(key for key in (pool, reading_id, pick) if key)
    ready_keys = tuple(key for key in (pool, reading_id) if key)

    def _is_ready(_route: str, checked_at: float) -> bool:
        observations = state.pool_admission.active(owner, checked_at, host=host)
        if not observations:
            return False
        blocked_pools: dict[str, float] = {}
        for obs in observations:
            if obs.admission == "unavailable":
                canon = canonical_pool(obs.pool, groups)
                until = obs.valid_until.timestamp()
                blocked_pools[obs.pool] = max(blocked_pools.get(obs.pool, 0.0), until)
                blocked_pools[canon] = max(blocked_pools.get(canon, 0.0), until)
        if any(blocked_pools.get(key, 0.0) > checked_at for key in check_keys):
            return False
        ready_pools = ready_pool_keys(
            observations, host, groups, checked_at, blocked=blocked_pools
        )
        return any(ready_pools.get(key, 0.0) > checked_at for key in ready_keys)

    return _is_ready


def router_group_quota_bypass_plan(
    settings: SessionChoice,
    request: ChoiceRequest,
    link: Link,
    pool: str,
    routes: Sequence[str],
    state: ChoiceState,
    owner: str,
    now: float,
    *,
    readings: Mapping[str, Any] | None = None,
) -> tuple[dict[str, float], Callable[[str, float], bool] | None]:
    """Return ``(deadlines, live_validator)`` for routes eligible for router-group bypass."""
    cand_link = _candidate_link(settings, link, request)
    resolved = request.quota_for_link(cand_link)
    view = resolved.view if resolved is not None else None
    if view is None and readings is not None:
        raw_map = getattr(readings, "raw", None)
        if isinstance(raw_map, Mapping):
            view = raw_map.get(pool)
        if view is None:
            view = readings.get(pool)
    raw_pool = cand_link._bound_raw_pool or cand_link.meter
    deadlines: dict[str, float] = {}
    for route in routes:
        deadline = router_group_quota_bypass_deadline(
            view,
            pool=pool,
            route=route,
            pool_admission_ready=request.pool_admission_ready,
            pool_admission_blocks=request.pool_admission_blocks,
            now=now,
            raw_pool=raw_pool,
        )
        if deadline is not None:
            deadlines[route] = deadline
    if not deadlines or view is None or view.group is None:
        return deadlines, None
    validator = _pool_still_ready_validator(
        state,
        owner,
        request.host,
        pool,
        request.provider_groups,
        reading_id=view.id,
        pick=view.group.pick,
    )
    return deadlines, validator


def _session_router_group_quota_bypass_plan(
    app: Any,
    session: Conversation,
    host: str | None,
    owner: str,
    route: str,
    now: float,
    state: ChoiceState,
    *,
    pool_hint: str | None = None,
) -> tuple[float, Callable[[str, float], bool]] | None:
    """Return ``(ready_expiry, live_validator)`` for a healthy router group, else ``None``."""
    from omnigent.usage.ag_router import MEMBER

    if not host:
        return None
    service = getattr(app.state, "agent_quota_service", None)
    if service is None:
        return None
    try:
        parsed_route = json.loads(route)
    except ValueError:
        return None
    if isinstance(parsed_route, list) and len(parsed_route) == 3:
        provider = parsed_route[2]
        if isinstance(provider, str) and (
            _ENDPOINT_ID_RE.fullmatch(provider) or MEMBER.fullmatch(provider)
        ):
            return None
    record = choice_record(session)
    raw_pool = (
        record.get("rawPool")
        if record and isinstance(record.get("rawPool"), str)
        else (record.get("meter") if record and isinstance(record.get("meter"), str) else None)
    )
    if raw_pool and MEMBER.fullmatch(raw_pool):
        return None

    def _lookup() -> tuple[float, Callable[[str, float], bool]] | None:
        groups = read_provider_groups(
            getattr(app.state, "user_preferences_store", None), owner, strict=True
        )
        observations = state.pool_admission.active(owner, now, host=host)
        if not observations:
            return None
        blocked_pools: dict[str, float] = {}
        for obs in observations:
            if obs.admission == "unavailable":
                canon = canonical_pool(obs.pool, groups)
                until = obs.valid_until.timestamp()
                blocked_pools[obs.pool] = max(blocked_pools.get(obs.pool, 0.0), until)
                blocked_pools[canon] = max(blocked_pools.get(canon, 0.0), until)
        ready_pools = ready_pool_keys(observations, host, groups, now, blocked=blocked_pools)
        if not ready_pools:
            return None
        readings = _pool_readings(service, QuotaContext(owner, host), now=now, read_only=True)
        raw_key = pool_hint or (
            record.get("pool") if record and isinstance(record.get("pool"), str) else None
        )
        if not raw_key:
            settings = choice_settings(app, owner)
            raw_key = tile_of_session(
                session,
                settings,
                readings,
                session_products(app, settings, host=host, owner=owner),
                agent_store=getattr(app.state, "agent_store", None),
                agent_cache=getattr(app.state, "agent_cache", None),
                groups=groups,
                host=host,
                enforcing=False,
            )
        if not raw_key:
            return None
        canon_key = canonical_pool(raw_key, groups)
        reading = readings.get(canon_key) or readings.get(raw_key)
        deadline = router_group_quota_bypass_deadline(
            reading,
            pool=canon_key,
            route=route,
            pool_admission_ready=ready_pools,
            pool_admission_blocks=blocked_pools,
            now=now,
            raw_pool=raw_pool,
        )
        if deadline is None or reading is None or reading.group is None:
            return None
        validator = _pool_still_ready_validator(
            state,
            owner,
            host,
            canon_key,
            groups,
            reading_id=reading.id,
            pick=reading.group.pick,
        )
        return deadline, validator

    return _read(app, owner, "router group quota bypass", _lookup, None)


def _session_router_group_quota_bypass_deadline(
    app: Any,
    session: Conversation,
    host: str | None,
    owner: str,
    route: str,
    now: float,
    state: ChoiceState,
    *,
    pool_hint: str | None = None,
) -> float | None:
    plan = _session_router_group_quota_bypass_plan(
        app, session, host, owner, route, now, state, pool_hint=pool_hint
    )
    return plan[0] if plan is not None else None


async def admit_ordinary_route(app: Any, session: Conversation, host: str) -> None:
    """Apply route limits at the host admission seam when queue release is not owning it."""
    if choice_record(session) is not None and session.labels.get(SLOT_LABEL, "").startswith(
        ("queued@", "releasing@")
    ):
        return
    from omnigent.server.session_collab import collab_owner_for

    owner = await asyncio.to_thread(
        collab_owner_for, session, app.state.conversation_store, app.state.permission_store
    )
    async with app.state.child_cap_locks.hold(f"owner:{owner}"):
        now = time.time()
        store = _route_snapshot_store(app)
        state = state_for(app)
        await asyncio.to_thread(_hydrate_route_holds, app, state, owner, now)
        if store is None and not state.route_holds.has_routes(owner):
            return
        route = await asyncio.to_thread(_session_admission_route, app, session, host, owner)
        recovery = await asyncio.to_thread(
            _reconcile_route_hold_with_quota, app, session, host, owner, route, now, state
        )
        bypass_plan = await asyncio.to_thread(
            _session_router_group_quota_bypass_plan,
            app,
            session,
            host,
            owner,
            route,
            now,
            state,
        )
        if recovery is not None or bypass_plan is not None:
            recoverable_map: dict[str, float] = {}
            recovery_deadlines_map: dict[str, float] = {}
            clear = True
            if recovery is not None:
                evidence_at, deadline, clear = recovery
                recoverable_map[route] = evidence_at
                recovery_deadlines_map[route] = deadline
            outcome = await asyncio.to_thread(
                state.route_holds.admit_routes,
                owner,
                (route,),
                store,
                now,
                recoverable=recoverable_map or None,
                recovery_deadlines=recovery_deadlines_map or None,
                clear_recoverable=clear,
                quota_bypass_deadlines=({route: bypass_plan[0]} if bypass_plan else None),
                quota_bypass_validator=(bypass_plan[1] if bypass_plan else None),
            )
            if outcome == "blocked":
                raise ProviderRouteLimited()
            return
        if not await asyncio.to_thread(state.route_holds.claim_probe, owner, route, store, now):
            raise ProviderRouteLimited()


async def admit_launched_endpoint(app: Any, session: Conversation, endpoint: str) -> None:
    """Enforce route limits when a runner reports a launch-specific Codex endpoint."""
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.session_collab import collab_owner_for

    if _launched_endpoint(session) == endpoint:
        return
    conversations = getattr(app.state, "conversation_store", None)
    locks = getattr(app.state, "child_cap_locks", None)
    if conversations is None or locks is None:
        return
    host = await asyncio.to_thread(routing_host_id, session, conversations) or session.host_id
    if not host:
        return
    owner = await asyncio.to_thread(
        collab_owner_for, session, conversations, getattr(app.state, "permission_store", None)
    )
    async with locks.hold(f"owner:{owner}"):
        admitted_route = await asyncio.to_thread(
            _session_admission_route, app, session, host, owner
        )
        target_route = json.dumps([host, session.agent_id, endpoint])
        if target_route == admitted_route:
            return
        now = time.time()
        store = _route_snapshot_store(app)
        state = state_for(app)
        await asyncio.to_thread(_hydrate_route_holds, app, state, owner, now)
        if store is None and not state.route_holds.has_routes(owner):
            return
        recovery = await asyncio.to_thread(
            _reconcile_route_hold_with_quota,
            app,
            session,
            host,
            owner,
            target_route,
            now,
            state,
            endpoint_override=endpoint,
        )
        if recovery is not None:
            evidence_at, deadline, clear = recovery
            outcome = await asyncio.to_thread(
                state.route_holds.admit_routes,
                owner,
                (target_route,),
                store,
                now,
                recoverable={target_route: evidence_at},
                recovery_deadlines={target_route: deadline},
                clear_recoverable=clear,
            )
            if outcome == "blocked":
                raise ProviderRouteLimited()
            return
        if not await asyncio.to_thread(
            state.route_holds.claim_probe, owner, target_route, store, now
        ):
            raise ProviderRouteLimited()


async def record_quota_exhaustion(
    app: Any,
    session: Conversation,
    message: str,
    *,
    actor: str | None,
    from_runner: bool,
    response_id: str | None,
    input_generation: int | None = None,
    failure_context: object = None,
    error_item_id: str | None = None,
) -> None:
    """Record a provider error for the session's server-selected owner and pool."""
    # Codex can attach a separate approval request's failure to the model turn.
    lowered = message.casefold()
    if "approval review failed" in lowered or "model: codex-auto-review" in lowered:
        return

    from omnigent.runner.launch_failure import (
        capacity_refusal,
        provider_billing_refusal,
        provider_limit_error,
    )
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import POOL_COOLDOWN_SECONDS, ProviderRefusal
    from omnigent.server.session_collab import collab_owner_for

    now = time.time()
    refusal = parse_router_refusal(message, now=now)
    resumable_until = (
        refusal.clears_at
        if refusal is not None
        and (refusal.is_quota or refusal.auto_resumable)
        and refusal.clears_at is not None
        and 0 < refusal.clears_at - now <= 366 * 86400
        else None
    )
    refusal_until_ts = resumable_until if (refusal is not None and refusal.is_quota) else None
    quota_until = quota_reset_at(message, now)
    relay_until = (
        None if (refusal is not None and not refusal.is_quota) else relay_reset_at(message, now)
    )
    limit = provider_limit_error(message, now, context=failure_context)
    until = resumable_until or quota_until or relay_until or (limit.until if limit else None)
    record = choice_record(session)
    pool = record.get("pool") if record else None
    pool = pool if isinstance(pool, str) and pool else None
    reason = provider_billing_refusal(message)
    if (
        refusal is not None
        and not refusal.is_quota
        and not refusal.auto_resumable
        and reason is None
    ):
        return
    capacity = (
        reason is None
        and until is None
        and session.parent_conversation_id is not None
        and (
            (
                refusal is not None
                and refusal.source != "ag_third_party_quota"
                and (refusal.is_quota or refusal.auto_resumable)
            )
            or (refusal is None and capacity_refusal(message, _check_router=False))
        )
        and not (limit is not None and from_runner and response_id)
    )
    if not capacity and until is None and reason is None and limit is None:
        return
    if capacity and (not isinstance(pool, str) or not pool):
        return
        return
    conversations = getattr(app.state, "conversation_store", None)
    admission_locks = getattr(app.state, "child_cap_locks", None)
    if conversations is None or admission_locks is None:
        return
    owner = await asyncio.to_thread(
        collab_owner_for, session, conversations, getattr(app.state, "permission_store", None)
    )
    if not from_runner and (actor or RESERVED_USER_LOCAL) != owner:
        return
    state = state_for(app)
    async with admission_locks.hold(f"owner:{owner}"):
        if capacity:
            assert pool is not None
            # A tracked ACP result has an item id but no response id. Its next
            # dispatch may fail with identical text and must get a fresh cooldown.
            identity = (
                session.id,
                response_id or error_item_id or hashlib.sha256(message.encode()).hexdigest(),
            )
            if identity not in state.capacity_rejections:
                key = (owner, pool)
                expiry = now + POOL_COOLDOWN_SECONDS
                if refusal is not None:
                    recorded = state.record_router_refusal(
                        owner,
                        pool,
                        refusal,
                        host=session.host_id,
                        source="cooldown",
                        source_until=expiry,
                        observed_at=now,
                        expires_at=expiry,
                    )
                    if not recorded:
                        return
                else:
                    new_cooldown = max(state.non_router_cooldowns.get(key, 0.0), expiry)
                    state.non_router_cooldowns[key] = new_cooldown
                    state.cooldowns[key] = max(state.cooldowns.get(key, 0.0), new_cooldown)
                state.capacity_rejections.add(identity)
            return
        # Older forwarders omit turn ids; deduplicate their exact quota rejection.
        identity = (session.id, response_id or hashlib.sha256(message.encode()).hexdigest())
        await _flush_drain_closures(app, owner)
        if identity in state.quota_rejections:
            return
        if any(receipt == identity for receipt, _ in state.pending_drain_closures.get(owner, ())):
            return
        # Older status producers have no generation receipt. Preserve router refusal
        # overlays, and scope owner /events quota windows to routes when known.
        attempt = state.provider_attempts.get((owner, session.id))
        current = session_identity(app, session, owner=owner)
        generation_matched_attempt = (
            attempt is not None
            and from_runner
            and bool(response_id)
            and (input_generation is None or type(input_generation) is int)
            and (attempt.response_id, attempt.generation, attempt.pool)
            == (
                response_id,
                input_generation or 0,
                canonical_pool(pool, attempt.provider_groups) if pool else None,
            )
            and _session_provider_route(
                app,
                session,
                current,
                current.model,
                attempt.route_pools,
                attempt.provider_groups,
            )
            == attempt.observed_route
        )
        if (
            refusal is not None
            and refusal.is_quota
            and refusal.pool is not None
            and reason is None
            and until is not None
            and pool is not None
            and ((input_generation is None and attempt is None) or generation_matched_attempt)
        ):
            recorded = state.record_router_refusal(
                owner,
                pool,
                refusal,
                host=session.host_id,
                source="exhausted",
                source_until=until,
                observed_at=now,
                expires_at=until,
            )
            if not recorded:
                return
            if until > now:
                await _close_drain_locks(app, owner, receipt=identity, pools=(pool,))
            else:
                state.quota_rejections.add(identity)
            return
        if (
            refusal is not None
            and not refusal.is_quota
            and refusal.auto_resumable
            and refusal.pool is not None
            and reason is None
            and until is not None
            and pool is not None
            and ((input_generation is None and attempt is None) or generation_matched_attempt)
        ):
            state.record_router_refusal(
                owner,
                pool,
                refusal,
                host=session.host_id,
                source="cooldown",
                source_until=until,
                observed_at=now,
                expires_at=until,
            )
            return
        if refusal is not None and not refusal.is_quota and reason is None:
            return
        untracked_ag_quota = (
            refusal is not None
            and refusal.source == "ag_third_party_quota"
            and quota_until is not None
            and reason is None
            and input_generation is None
            and attempt is None
        )
        legacy_quota_until = (
            refusal is None
            and quota_until is not None
            and reason is None
            and (not from_runner or not response_id)
        ) or untracked_ag_quota
        if not legacy_quota_until and (not from_runner or not response_id):
            return
        if legacy_quota_until or (input_generation is None and attempt is None):
            if reason is not None:
                return
            groups = await asyncio.to_thread(
                read_provider_groups, getattr(app.state, "user_preferences_store", None), owner
            )
            bound_route = record.get("poolRoute") if record else None
            route: str | None = None
            if current.host:
                settings = SessionChoice()
                with suppress(HTTPException):
                    settings = await asyncio.to_thread(choice_settings, app, owner)
                host_route = _session_provider_route(
                    app, session, current, current.model, settings.codex_route_pools, groups
                )
                route = _bound_or_host_route(session, current, bound_route, host_route, groups)
            else:
                route = _valid_bound_route(bound_route, groups)
            if route is None:
                if legacy_quota_until and pool is not None:
                    assert quota_until is not None
                    key = (owner, pool)
                    new_exhausted = max(state.non_router_exhausted.get(key, 0.0), quota_until)
                    state.non_router_exhausted[key] = new_exhausted
                    state.exhausted[key] = max(state.exhausted.get(key, 0.0), new_exhausted)
                    if quota_until > now:
                        await _close_drain_locks(app, owner, receipt=identity, pools=(pool,))
                    else:
                        state.quota_rejections.add(identity)
                return
            if legacy_quota_until:
                until = quota_until
            started_at = now
        else:
            if not generation_matched_attempt:
                return
            assert attempt is not None
            route, started_at = attempt.route, attempt.started_at
        store = _route_snapshot_store(app)
        await asyncio.to_thread(_hydrate_route_holds, app, state, owner, now)
        if (
            reason is None
            and not relay_until
            and (quota_until or refusal_until_ts)
            and (
                await asyncio.to_thread(
                    _session_router_group_quota_bypass_deadline,
                    app,
                    session,
                    current.host,
                    owner,
                    route,
                    now,
                    state,
                    pool_hint=pool,
                )
            )
            is not None
        ):
            _logger.info(
                "Skipping launcher-wide provider_quota_reached hold for healthy router group "
                "session=%s pool=%s route=%s",
                session.id,
                pool,
                route,
            )
            return
        previous = state.route_holds.get(owner, route)
        if (
            previous
            and previous.last_success_at is not None
            and started_at <= previous.last_success_at
        ):
            return
        if previous and previous.active(now) and previous.state == "stopped" and reason is None:
            return
        if previous and previous.active(now) and previous.until is not None and reason is None:
            until = max(previous.until, until or 0)
        hold = RouteHold(
            route=route,
            state="stopped" if reason is not None else "limited",
            until=until,
            probe_after=now + ROUTE_PROBE_INTERVAL if until is None and reason is None else None,
            observed_at=now,
            code=reason
            or (
                "relay_limit"
                if relay_until
                else "provider_quota_reached"
                if (quota_until or refusal_until_ts)
                else limit.code
                if limit
                else None
            ),
            last_success_at=previous.last_success_at if previous else None,
        )
        if not await asyncio.to_thread(
            state.route_holds.record, owner, hold, store, attempt_started_at=started_at
        ):
            return
        if attempt is not None and attempt.pool and reason is not None:
            state.refusals[(owner, attempt.pool, route)] = ProviderRefusal(
                reason, now, until, session.id, identity[1]
            )
        if pool and (until is None or until > now):
            await _close_drain_locks(app, owner, receipt=identity, pools=(pool,), route=route)
        else:
            state.quota_rejections.add(identity)


def _unknown_endpoint_prelaunch_route(
    app: Any,
    session: Conversation,
    current: RunningIdentity,
    route_pools: Mapping[str, str],
    groups: ProviderGroups,
    bound_route: object,
    record_model: object,
    route_key: str,
) -> str | None:
    if _launched_endpoint(session) is None or not current.host:
        return None
    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(current.host) if registry is not None else None
    reports = getattr(connection.hello, "routes", {}) if connection is not None else None
    if not reports:
        return None
    caps = getattr(connection.hello, "capabilities", ()) if connection is not None else ()
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    harness = (
        _resolve_harness_impl(
            session,
            agent_store=getattr(app.state, "agent_store", None),
            agent_cache=getattr(app.state, "agent_cache", None),
            preserve_acp_namespace=True,
        )
        if hasattr(session, "harness_override") and hasattr(session, "agent_id")
        else None
    )
    effective_product = choice_quota_product(harness, host_capabilities=caps) or current.product
    if effective_product != "codex":
        return None
    m_prefix, m_sep, m_name = (current.model or "").partition("/")
    if not (m_sep and m_prefix and m_name):
        return None
    host_route = reports.get("codex")
    if host_route is None or host_route.launcher:
        return None
    if (
        _host_discovered_provider(
            current.model,
            product=current.product,
            host_routes=reports,
            harness=harness,
            host_capabilities=caps,
        )
        is not None
    ):
        return None
    prelaunch = _session_provider_route(
        app, session, current, current.model, route_pools, groups, use_launched=False
    )
    if prelaunch == route_key:
        return None
    if isinstance(record_model, str) and prelaunch != _session_provider_route(
        app, session, current, record_model, route_pools, groups, use_launched=False
    ):
        return None
    try:
        prelaunch_provider = json.loads(prelaunch)[2]
    except (ValueError, IndexError, TypeError):
        return None
    if prelaunch_provider in {"default", "launcher"} or (
        isinstance(prelaunch_provider, str) and _ENDPOINT_ID_RE.fullmatch(prelaunch_provider)
    ):
        return None
    if (canonical_bound := _valid_bound_route(bound_route, groups)) is not None:
        try:
            _, _, b_provider = json.loads(canonical_bound)
        except (ValueError, IndexError, TypeError):
            return None
        if isinstance(b_provider, str) and _ENDPOINT_ID_RE.fullmatch(b_provider):
            return None
        if canonical_bound != prelaunch:
            return None
    return prelaunch


async def record_provider_recovery(
    app,
    session,
    *,
    from_runner,
    response_id,
    input_generation=None,
    started=False,
    allow_unversioned=False,
):
    """Clear a refusal only after a newer, authenticated same-route attempt succeeds."""
    if (
        not from_runner
        or not response_id
        or (
            not (input_generation is None and allow_unversioned)
            and (type(input_generation) is not int or input_generation <= 0)
        )
    ):
        return
    from omnigent.server.session_collab import collab_owner_for

    record = choice_record(session)
    pool = record.get("pool") if record else None
    pool = pool if isinstance(pool, str) and pool else None
    conversations = getattr(app.state, "conversation_store", None)
    if conversations is None:
        return
    owner = await asyncio.to_thread(
        collab_owner_for, session, conversations, getattr(app.state, "permission_store", None)
    )
    state = state_for(app)
    execution = (owner, session.id)
    attempt = state.provider_attempts.get(execution)
    generation = input_generation or 0

    def newer(previous: ProviderAttempt | None) -> bool:
        return (
            previous is None
            or generation > previous.generation
            or (generation == previous.generation == 0 and response_id != previous.response_id)
        )

    if started:
        if not newer(attempt):
            return
        try:
            settings = await asyncio.to_thread(choice_settings, app, owner)
        except HTTPException:
            return
        groups = await asyncio.to_thread(
            read_provider_groups, getattr(app.state, "user_preferences_store", None), owner
        )
        current = session_identity(app, session, owner=owner)
        route_pools = settings.codex_route_pools
        route = _session_provider_route(app, session, current, current.model, route_pools, groups)
        model = record.get("model") if record else None
        if isinstance(model, str) and route != _session_provider_route(
            app, session, current, model, route_pools, groups
        ):
            return
        # Recheck the watermark after loading settings. Duplicate or superseded starts
        # must not acquire a newer timestamp.
        attempt = state.provider_attempts.get(execution)
        if newer(attempt):
            bound_route = record.get("poolRoute") if record else None
            route_key = _bound_or_host_route(session, current, bound_route, route, groups)
            outer_route = _unknown_endpoint_prelaunch_route(
                app, session, current, route_pools, groups, bound_route, model, route_key
            )
            state.provider_attempts[execution] = ProviderAttempt(
                response_id,
                generation,
                time.time(),
                canonical_pool(pool, groups) if pool is not None else None,
                route_key,
                route,
                dict(route_pools),
                groups,
                outer_route=outer_route,
            )
        return
    if attempt is None or (attempt.response_id, attempt.generation, attempt.pool) != (
        response_id,
        generation,
        canonical_pool(pool, attempt.provider_groups) if pool is not None else None,
    ):
        return
    current = session_identity(app, session, owner=owner)
    if (
        _session_provider_route(
            app,
            session,
            current,
            current.model,
            attempt.route_pools,
            attempt.provider_groups,
        )
        != attempt.observed_route
    ):
        return
    locks = getattr(app.state, "child_cap_locks", None)
    if locks is None:
        return
    async with locks.hold(f"owner:{owner}"):
        if state.provider_attempts.get(execution) != attempt:
            return
        now = time.time()
        store = _route_snapshot_store(app)
        await asyncio.to_thread(_hydrate_route_holds, app, state, owner, now)
        previous = state.route_holds.get(owner, attempt.route)
        if previous is not None and (
            (previous.state is not None and attempt.started_at <= previous.observed_at)
            or (
                previous.last_success_at is not None
                and attempt.started_at <= previous.last_success_at
            )
        ):
            return
        outer = state.route_holds.get(owner, attempt.outer_route) if attempt.outer_route else None

        def needs_scope(hold: RouteHold | None) -> bool:
            return bool(
                hold
                and hold.state == "limited"
                and hold.code == "relay_limit"
                and hold.active(now)
            )

        # Success proves one model worked. It cannot release a peer's live relay hold.
        clear_primary = not needs_scope(previous)
        clear_outer = False
        if not clear_primary or needs_scope(outer):
            try:
                settings = await asyncio.to_thread(choice_settings, app, owner)
            except HTTPException:
                return
            registry = getattr(app.state, "host_registry", None)
            connection = registry.get(current.host) if registry and current.host else None
            groups = attempt.provider_groups
            scope = _session_route_scope(app, owner, session, current, groups, connection)
            model_key = canonical_model(current.model or "", groups)
            pool = (
                attempt.pool
                or codex_route_pool(settings, current.model, current.product, groups)
                or f"{current.product or session.agent_id}:{model_key}"
            )

            def covers(route: str) -> bool:
                return _recovery_clear_evidence(
                    settings,
                    scope,
                    route,
                    agent_id=session.agent_id,
                    model=current.model,
                    pool=pool,
                    recoverable=None,
                    product=current.product,
                    harness=scope.harnesses.get(session.agent_id) if session.agent_id else None,
                )[0]

            clear_outer = bool(
                attempt.outer_route and needs_scope(outer) and covers(attempt.outer_route)
            )
            # Only a matching outer refusal can identify an undeclared endpoint.
            # An unrelated hold on that endpoint must survive this model's turn.
            clear_primary = (
                clear_primary
                or covers(attempt.route)
                or (
                    clear_outer
                    and previous is not None
                    and outer is not None
                    and previous.observed_at == outer.observed_at
                    and previous.until == outer.until
                )
            )
        if clear_primary:
            healthy = RouteHold(
                route=attempt.route, observed_at=now, last_success_at=attempt.started_at
            )
            await asyncio.to_thread(
                state.route_holds.record,
                owner,
                healthy,
                store,
                attempt_started_at=attempt.started_at,
            )
            if attempt.pool:
                key = (owner, attempt.pool, attempt.route)
                state.provider_recoveries[key] = attempt.started_at
                state.refusals.pop(key, None)
        if (
            clear_outer
            and attempt.outer_route is not None
            and attempt.outer_route
            == (
                _unknown_endpoint_prelaunch_route(
                    app,
                    session,
                    current,
                    attempt.route_pools,
                    attempt.provider_groups,
                    record.get("poolRoute") if record else None,
                    record.get("model") if record else None,
                    attempt.route,
                )
            )
        ):
            if outer is not None and attempt.started_at > outer.observed_at:
                await asyncio.to_thread(
                    state.route_holds.record,
                    owner,
                    RouteHold(
                        route=attempt.outer_route,
                        observed_at=now,
                        last_success_at=attempt.started_at,
                    ),
                    store,
                    attempt_started_at=attempt.started_at,
                    require_state="limited",
                    require_code="relay_limit",
                )
        availability = getattr(app.state, "dispatch_availability", None)
        if availability is not None:
            from omnigent.db.db_models import current_workspace_id

            availability.notify_owner_recovery(
                app,
                current_workspace_id(),
                owner,
                pools=(attempt.pool,) if attempt.pool else None,
                reason="provider_recovery",
            )


async def observe_external_admission(
    app: Any,
    session: Conversation,
    message: str | None,
    *,
    actor: str | None,
    from_runner: bool,
    response_id: str | None,
    status: str | None = None,
) -> None:
    """Stage error details; only an authenticated failed child turn excludes its link."""
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_collab import collab_owner_for

    conversations = getattr(app.state, "conversation_store", None)
    admission_locks = getattr(app.state, "child_cap_locks", None)
    if session.parent_conversation_id is None or conversations is None or admission_locks is None:
        return
    owner = await asyncio.to_thread(
        collab_owner_for, session, conversations, getattr(app.state, "permission_store", None)
    )
    if not from_runner and (actor or RESERVED_USER_LOCAL) != owner:
        return
    settings = await asyncio.to_thread(
        _read,
        app,
        owner,
        "external admission",
        lambda: choice_settings(app, owner),
        SessionChoice(),
    )
    host = await asyncio.to_thread(routing_host_id, session, conversations)
    rule = external_admission_for(settings, host, session.agent_id)
    if rule is None:
        return
    now = time.time()
    choice_state = state_for(app)
    state = choice_state.external_admission
    state.prune(now)
    key = (session.id, response_id or "")
    terminal = state.terminal_status(key, status) if response_id else status
    pending = state.pending.get(key) if response_id else None
    if terminal is not None and terminal != "failed":
        state.pending.pop(key, None)
        return
    identity = (
        session.id,
        "external:" + (response_id or hashlib.sha256((message or "").encode()).hexdigest()),
    )
    if identity in choice_state.quota_rejections:
        return
    until = refusal_until(message, rule, now) if message is not None else None
    scope = (owner, rule.host, rule.agent)
    if pending is not None and (pending.rule != rule or pending.scope != scope):
        pending = None
    if pending is None and until is not None:
        groups = await asyncio.to_thread(
            read_provider_groups, app.state.user_preferences_store, owner
        )
        readings, floors = await asyncio.to_thread(
            external_route_inputs, app, owner, rule.host, now
        )
        states = (
            route_states(rule, settings, readings, floors, now, groups)
            if readings is not None and floors is not None
            else None
        )
        pending = ExternalRefusal(scope, rule, until, states)
    async with admission_locks.hold(f"owner:{owner}"):
        await _flush_drain_closures(app, owner)
        if identity in choice_state.quota_rejections:
            return
        if any(
            receipt == identity
            for receipt, _ in choice_state.pending_drain_closures.get(owner, ())
        ):
            return
        terminal = state.terminal_status(key) if response_id else status
        if terminal is not None and terminal != "failed":
            state.pending.pop(key, None)
            return
        if terminal is None:
            if response_id and pending is not None:
                state.pending.setdefault(key, pending)
            return
        state.pending.pop(key, None)
        if pending is not None:
            state.exclusions[scope] = pending
            await _close_drain_locks(
                app, owner, receipt=identity, host=rule.host, agent=rule.agent
            )


def _pool_readings(
    service: Any, context: QuotaContext, *, now: float, read_only: bool
) -> dict[str, Any]:
    """Read pool tiles, disabling evidence persistence when ``read_only`` is supported."""
    if not read_only:
        return service.pool_readings(context, now=now)
    import inspect

    fn = service.pool_readings
    try:
        params = inspect.signature(fn).parameters
        accepts = "record_evidence" in params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        return fn(context, now=now, record_evidence=False)
    return fn(context, now=now)


def external_route_inputs(app, owner, host, now, *, read_only: bool = False):
    service = getattr(app.state, "agent_quota_service", None)
    prefs = getattr(app.state, "user_preferences_store", None)
    readings = _read(
        app,
        owner,
        "external route quota",
        lambda: (
            _pool_readings(service, QuotaContext(owner, host), now=now, read_only=read_only)
            if service
            else {}
        ),
        None,
    )
    floors = _read(
        app,
        owner,
        "external route floors",
        lambda: prefs.choice_floor_off(owner) if prefs else {},
        None,
    )
    return readings, floors


def external_link_exclusions(app, settings, request, now, *, prune: bool = True):
    choice_state = state_for(app) if prune else peek_state_for(app)
    if choice_state is None:
        return {}
    state = choice_state.external_admission
    if prune:
        state.prune(now)
    readings, floors = (
        external_route_inputs(
            app, request.owner, request.host, now, read_only=bool(request.preview or not prune)
        )
        if any(
            scope[:2] == (request.owner, request.host) and item.until > now
            for scope, item in state.exclusions.items()
        )
        else (None, None)
    )
    saved = (
        _read(
            app,
            request.owner,
            "external admission",
            lambda: choice_settings(app, request.owner),
            None,
        )
        if request.preview
        else None
    )
    return state.active(
        settings, request, readings, floors, now, saved_settings=saved, prune=prune
    )


def _read(app: Any, owner: str, name: str, operation: Any, default: Any):
    """External reads fail open; the first failure of each read is logged once."""
    try:
        return operation()
    except Exception:
        failures = getattr(app.state, "session_choice_read_failures", None)
        if failures is None:
            failures = app.state.session_choice_read_failures = set()
        if (owner, name) not in failures:
            failures.add((owner, name))
            _logger.error("Session choice %s read failed for %s", name, owner, exc_info=True)
        return default


def _has_model_mappings(controls_doc: Mapping[str, Any] | None) -> bool:
    if not isinstance(controls_doc, Mapping):
        return False
    agents = controls_doc.get("agents")
    if not isinstance(agents, Mapping):
        return False
    return any(
        isinstance(row, Mapping)
        and isinstance(row.get("model"), Mapping)
        and bool(row["model"].get("map"))
        for row in agents.values()
    )


async def context_request(
    app: Any,
    owner: str,
    host: str,
    settings: SessionChoice,
    caller: Conversation | None,
    *,
    user_id: str | None = None,
    project_config: dict | None = None,
    load_controls: bool = False,
    managed: bool = False,
    sandbox_provider: str | None = None,
    refresh_catalogs: bool = True,
    prune_exclusions: bool = True,
    inherited_snapshot: dict[str, Any] | None = None,
    **options: Any,
) -> ChoiceRequest:
    """Verify missing candidate models against the host when its cache is stale.

    :param inherited_snapshot: The parent session's saved inference snapshot
        when this create inherits one. The child keeps that binding, so it is
        the destination its models must be judged against — not the provider's
        current defaults, which the child never launches on.
    """
    from omnigent.calling_defaults import load_master
    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.routes._host_launch import resolve_host_owner
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl
    from omnigent.server.routes.calling_defaults import _sync_pair

    options["project_config"] = project_config
    options["load_controls"] = load_controls
    options["prune_exclusions"] = prune_exclusions
    # A managed sandbox or an inherited binding does not launch through this host.
    options["check_launcher_admission"] = not managed and inherited_snapshot is None
    state = peek_state_for(app)
    if state is not None and options["check_launcher_admission"]:
        options["pool_admission"] = state.pool_admission.active(owner, time.time(), host=host)
    if settings.schema_version == 2 or options.get("resolve_legacy_models"):
        options["master"] = await load_master(owner, app.state.user_preferences_store)

    request = await asyncio.to_thread(
        _context_request, app, owner, host, settings, caller, **options
    )
    managed_models: dict[str, frozenset[str] | None] | None = None
    if (
        (managed or inherited_snapshot is not None)
        and load_controls
        and _has_model_mappings(request.controls)
    ):
        from omnigent.server.routes.sandbox_inference import (
            actual_harness,
            model_destination_catalog,
            model_destination_record,
        )

        agents = getattr(app.state, "agent_store", None)
        cache = getattr(app.state, "agent_cache", None)
        override = options.get("catalog_harness_override")
        override_agent = options.get("catalog_override_agent")
        managed_user_id = user_id if user_id is not None else owner
        managed_models = {}
        catalog_by_key: dict[tuple[str, str | None, str | None], dict[str, Any] | None] = {}
        for agent_id, harness in request.harnesses.items():
            agent = await asyncio.to_thread(agents.get, agent_id) if agents is not None else None
            spec = None
            if agent is not None and cache is not None:
                try:
                    spec = (
                        await asyncio.to_thread(
                            cache.load,
                            agent.id,
                            agent.bundle_location,
                            expand_env=agent.operator_authored,
                        )
                    ).spec
                except (KeyError, AttributeError, ValueError, ImportError, OSError):
                    spec = None
            agent_override = override if override_agent in (None, agent_id) else None
            managed_harness = (
                actual_harness(spec, agent_override)
                if spec is not None
                else (agent_override or harness or "")
            )
            if not managed_harness:
                continue
            auth = spec.executor.auth if spec is not None else None
            profile = (
                (spec.executor.config.get("profile") or spec.executor.profile)
                if spec is not None
                else None
            )
            key = (managed_harness, auth, profile)
            if key not in catalog_by_key:
                catalog_by_key[key] = await model_destination_catalog(
                    app.state,
                    snapshot=inherited_snapshot,
                    managed=managed,
                    provider=sandbox_provider,
                    harness=managed_harness,
                    user_id=managed_user_id,
                    spec=spec,
                )
            cat = catalog_by_key[key]
            if cat is not None:
                managed_models[agent_id] = usable_catalog(model_destination_record(cat))
        if managed_models:
            options["managed_models"] = managed_models
            request = await asyncio.to_thread(
                _context_request, app, owner, host, settings, caller, **options
            )
    if not refresh_catalogs:
        return request
    catalogs = getattr(app.state, "host_model_catalog_cache_store", None)
    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(host) if registry is not None else None
    if catalogs is None or registry is None or connection is None:
        return request
    if CAP_CACHED_MODEL_OPTIONS not in connection.hello.capabilities:
        return request
    records = {row["harness"]: row for row in await asyncio.to_thread(catalogs.list, [host])}
    harnesses = set()
    for configured_link in ordered_links(settings):
        link = resolved_link(settings, configured_link, request)
        saved_model = link._model_resolution.saved if link._model_resolution else link.model
        if (
            not saved_model
            or link.agent_id in request.unavailable
            or saved_model in request.models.get(link.agent_id, ())
            or link.model in request.models.get(link.agent_id, ())
            or (
                managed_models is not None
                and link.agent_id in managed_models
                and link._model_resolution is not None
                and link._model_resolution.target is not None
            )
        ):
            continue
        probe = Conversation(
            id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=link.agent_id
        )
        override = options.get("catalog_harness_override")
        if options.get("catalog_override_agent") not in (None, link.agent_id):
            override = None
        harness = override or await asyncio.to_thread(
            _resolve_harness_impl,
            probe,
            agent_store=app.state.agent_store,
            agent_cache=getattr(app.state, "agent_cache", None),
        )
        record = records.get(harness)
        if harness in {"codex", "codex-native", "pi", "pi-native"} and (
            record is None or time.time() - (record["fetched_at"] or 0) > 300
        ):
            harnesses.add(harness)
    if harnesses:
        await asyncio.to_thread(
            resolve_host_owner,
            user_id=user_id if user_id is not None else owner,
            host_id=host,
            host_store=app.state.host_store,
        )
    semaphore = asyncio.Semaphore(4)
    await asyncio.gather(
        *(
            _sync_pair(
                host_registry=registry,
                host_conn=connection,
                catalog_store=catalogs,
                semaphore=semaphore,
                host_id=host,
                harness=harness,
                refresh="cached",
            )
            for harness in harnesses
        )
    )
    if harnesses:
        return await asyncio.to_thread(
            _context_request, app, owner, host, settings, caller, **options
        )
    return request


def _context_request(
    app: Any,
    owner: str,
    host: str,
    settings: SessionChoice,
    caller: Conversation | None,
    *,
    pin: str | None = None,
    preview: bool = False,
    load_controls: bool = False,
    managed_models: Mapping[str, frozenset[str] | None] | None = None,
    exclude: tuple[str, ...] = (),
    differ_from: str | None = None,
    named_agent: str | None = None,
    independent: bool = False,
    master: dict | None = None,
    project_config: dict | None = None,
    calling_project_config: Any = _UNSET,
    block_host: str | None = None,
    use_block_host: bool = False,
    additional_agents: tuple[str, ...] = (),
    catalog_harness_override: str | None = None,
    catalog_override_agent: str | None = None,
    effort_agent: str | None = None,
    prune_exclusions: bool = True,
    check_launcher_admission: bool = True,
    resolve_legacy_models: bool = False,
    pool_admission: Iterable[PoolAdmissionObservation] = (),
) -> ChoiceRequest:
    from omnigent.harness_availability import harness_launch_availability
    from omnigent.host.frames import HARNESS_ADMISSION_MAX_AGE_S, HarnessAdmission
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl, _resolve_llm_model
    from omnigent.server.session_choice import model_family
    from omnigent.util.uuid import normalize_uuid

    agents = app.state.agent_store
    cache = getattr(app.state, "agent_cache", None)
    products: dict[str, str | None] = {}
    harnesses: dict[str, str | None] = {}
    default_models: dict[str, str | None] = {}
    default_agents = {link.agent_id for link in ordered_links(settings) if link.model is None}
    unavailable = set()
    routing_host_unready = set()
    host_store = getattr(app.state, "host_store", None)
    host_row = host_store.get_host(host) if host_store is not None else None
    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(host) if registry is not None else None
    readiness = (
        connection.hello.configured_harnesses
        if connection is not None
        else getattr(host_row, "configured_harnesses", None)
    )
    host_capabilities = (
        tuple(
            cap
            for cap in (getattr(connection.hello, "capabilities", ()) or ())
            if isinstance(cap, str)
        )
        if connection is not None and (getattr(connection, "owner", None) or owner) == owner
        else ()
    )
    # Only the owner's own host steers its choices; the report is read, never probed.
    admission_sample = (
        getattr(connection, "harness_admission", None)
        if check_launcher_admission
        and catalog_harness_override is None
        and (getattr(connection, "owner", None) or RESERVED_USER_LOCAL) == owner
        else None
    )
    harness_admission = (
        admission_sample[1]
        if admission_sample is not None
        and time.monotonic() - admission_sample[0] < HARNESS_ADMISSION_MAX_AGE_S
        else {}
    )
    launcher_admission: dict[str, tuple[HarnessAdmission, str | None]] = {}
    agent_ids = list(
        dict.fromkeys([*(link.agent_id for link in ordered_links(settings)), *additional_agents])
    )
    # Batch metadata has canonical keys and omits session ownership. Keep legacy
    # spellings on the scalar path and leave authorization to authorize_agents.
    if (
        agent_ids
        and callable(getattr(agents, "get_many", None))
        and all(normalize_uuid(k) == k for k in agent_ids)
    ):
        # Leave room for the workspace bind on SQLite builds limited to 999 variables.
        loaded_agents = {}
        for batch in batched(agent_ids, 900):
            loaded_agents.update(agents.get_many(list(batch)))
    else:
        loaded_agents = {k: agents.get(k) for k in agent_ids}
    for agent_id in agent_ids:
        agent = loaded_agents.get(agent_id)
        if agent is None:
            unavailable.add(agent_id)
            continue
        probe = Conversation(
            id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=agent_id
        )
        harness = _resolve_harness_impl(
            probe, agent_store=agents, agent_cache=cache, agent=agent, preserve_acp_namespace=True
        )
        harnesses[agent_id] = harness
        products[agent_id] = choice_quota_product(
            harness,
            host_capabilities=host_capabilities,
        )
        admission = harness_admission.get(canonicalize_harness(harness) or harness or "")
        if admission is not None:
            launcher_admission[agent_id] = (admission, _launch_default_model(cache, agent))
        if agent_id in default_agents:
            default_models[agent_id] = _resolve_llm_model(
                probe, agent_store=agents, agent_cache=cache, agent=agent
            )
        if harness_launch_availability(harness, readiness)[0] is False:
            if managed_models and managed_models.get(agent_id):
                routing_host_unready.add(agent_id)
            else:
                unavailable.add(agent_id)
    groups = read_provider_groups(getattr(app.state, "user_preferences_store", None), owner)
    admission_now = time.time()
    pool_admission_blocks: dict[str, float] = {}
    pool_admission_retry_at: dict[str, float] = {}
    pool_admission_reason_valid_until: dict[str, dict[str | None, float]] = {}
    for observation in pool_admission:
        if observation.admission == "unavailable":
            pool = canonical_pool(observation.pool, groups)
            valid_until = observation.valid_until.timestamp()
            by_reason = pool_admission_reason_valid_until.setdefault(pool, {})
            reason = observation.reason
            by_reason[reason] = max(by_reason.get(reason, 0), valid_until)
            pool_admission_blocks[pool] = max(pool_admission_blocks.get(pool, 0), valid_until)
            if observation.retry_at is not None:
                retry_ts = observation.retry_at.timestamp()
                existing_retry = pool_admission_retry_at.get(pool)
                pool_admission_retry_at[pool] = (
                    retry_ts if existing_retry is None else min(existing_retry, retry_ts)
                )
    pool_admission_ready = ready_pool_keys(
        tuple(pool_admission), host, groups, admission_now, blocked=pool_admission_blocks
    )
    state = peek_state_for(app)
    pool_refusals = (
        state.active_router_refusals(owner, time.time(), host=host, groups=groups)
        if state is not None
        else {}
    )
    prefs_store = getattr(app.state, "user_preferences_store", None)
    controls_doc: Mapping[str, Any] | None = None
    if load_controls and prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
        raw_controls, unreadable = prefs_store.read_agent_controls(owner)
        if not unreadable:
            controls_doc = raw_controls
    from omnigent.agent_controls import effective_controls

    effective_models: dict[str, str | None] = {}
    for agent_id in list(default_agents):
        if agent_id in unavailable:
            continue
        declared = default_models.get(agent_id)
        exec_default = declared or _resolve_llm_model(
            Conversation(
                id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=agent_id
            ),
            agent_store=agents,
            agent_cache=cache,
            agent=loaded_agents.get(agent_id),
            include_executor=True,
        )
        harness_name = harnesses.get(agent_id) or ""
        if settings.schema_version == 1 and agent_id == effort_agent:
            # The launch checks effort against the executor when no override is set.
            # Keep this fallback out of the saved link and its pool identity.
            effective_models[agent_id] = exec_default
        if declared is not None:
            continue
        if (
            exec_default
            and load_controls
            and effective_controls(harness_name, controls_doc, provider_groups=groups).map_model(
                exec_default
            )
            != exec_default
        ):
            default_models[agent_id] = exec_default
    catalog_harnesses = {
        agent: catalog_harness_override
        if catalog_harness_override and catalog_override_agent in (None, agent)
        else harness
        for agent, harness in harnesses.items()
    }
    catalogs = getattr(app.state, "host_model_catalog_cache_store", None)
    records = {row["harness"]: row for row in catalogs.list([host])} if catalogs else {}
    catalog = {
        harness: row["models"]
        for harness, row in records.items()
        if usable_catalog(row) is not None
    }
    models = {
        agent: ids
        for agent, harness in catalog_harnesses.items()
        if (ids := usable_catalog(records.get(harness or ""))) is not None
    }
    calling_config = project_config if calling_project_config is _UNSET else calling_project_config
    calling_models = {}
    if resolve_legacy_models:
        from omnigent.calling_defaults import check_offered, resolve_calling
        from omnigent.server.model_resolution import ResolutionContext

        context = ResolutionContext(host, records, groups, controls=controls_doc)
        for agent in default_agents - unavailable:
            resolution = resolve_calling(
                explicit={"agent_id": agent},
                explicit_fields={"agent_id"},
                project_config=calling_config,
                master=master or {},
                host_id=host,
                agent_harness=harnesses.get,
                model_resolver=context.resolve,
            )
            evidence = resolution.model_resolution
            if evidence is None:
                continue
            if check_offered(
                harness=resolution.harness or "",
                model=evidence.model,
                effort=None,
                catalog=records.get(resolution.harness or ""),
                sources=resolution.sources,
                host_id=host,
                row_id=evidence.row_id,
            ):
                evidence = replace(evidence, outcome="missing")
            elif evidence.target is None and evidence.outcome == "missing":
                # Claude CLI aliases can launch even when the catalog only
                # advertises the concrete model. Use the shared check above.
                evidence = replace(evidence, outcome="unverified")
            calling_models[agent] = evidence
    if settings.schema_version == 2:
        from omnigent.calling_defaults import resolve_calling

        for agent, harness in harnesses.items():
            resolution = resolve_calling(
                explicit={"agent_id": agent},
                explicit_fields={"agent_id"},
                project_config=calling_config,
                master=master or {},
                host_id=host,
                agent_harness=lambda _, bound_harness=harness: bound_harness,
            )
            probe = Conversation(
                id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=agent
            )
            defaults = [
                entry.get("id") or entry.get("model")
                for entry in catalog.get(catalog_harnesses[agent], ())
                if entry.get("isDefault") is True and (entry.get("id") or entry.get("model"))
            ]
            agent_llm_default = _resolve_llm_model(
                probe,
                agent_store=agents,
                agent_cache=cache,
                agent=loaded_agents.get(agent),
            )
            if agent_llm_default is None and load_controls:
                exec_candidate = _resolve_llm_model(
                    probe,
                    agent_store=agents,
                    agent_cache=cache,
                    agent=loaded_agents.get(agent),
                    include_executor=True,
                )
                if (
                    exec_candidate
                    and effective_controls(
                        harness or "", controls_doc, provider_groups=groups
                    ).map_model(exec_candidate)
                    != exec_candidate
                ):
                    agent_llm_default = exec_candidate
            effective_models[agent] = (
                resolution.model
                or agent_llm_default
                or (defaults[0] if len(defaults) == 1 else None)
            )
    quota_tiers, quota_periods = _quota_candidate_periods(app, owner)
    caller_harness = _resolve_harness_impl(
        caller, agent_store=agents, agent_cache=cache, preserve_acp_namespace=True
    )
    caller_model = (
        (
            caller.reported_model
            or caller.model_override
            or _resolve_llm_model(caller, agent_store=agents, agent_cache=cache)
        )
        if caller
        else None
    )
    differ_family = None
    if differ_from:
        target = app.state.conversation_store.get_conversation(differ_from)
        if target is not None:
            from omnigent.server.session_collab import collab_owner_for

            if (
                collab_owner_for(target, app.state.conversation_store, app.state.permission_store)
                != owner
            ):
                raise HTTPException(404, "Session not found")
            model = (
                target.reported_model
                or target.model_override
                or _resolve_llm_model(target, agent_store=agents, agent_cache=cache)
            )
            product = choice_quota_product(
                _resolve_harness_impl(
                    target, agent_store=agents, agent_cache=cache, preserve_acp_namespace=True
                ),
                host_capabilities=host_capabilities,
            )
            differ_family = model_family(model or product or "")
    from omnigent.project_agent_blocks import blocked_agents

    relay_route = codex_relay_route(app, owner, host) if check_launcher_admission else None

    request = ChoiceRequest(
        owner,
        host,
        products,
        frozenset(unavailable),
        models,
        choice_quota_product(caller_harness, host_capabilities=host_capabilities),
        caller_model,
        differ_family,
        pin,
        exclude,
        independent,
        preview,
        named_agent,
        default_models,
        effective_models,
        calling_models=calling_models,
        quota_tiers=quota_tiers,
        quota_periods=quota_periods,
        provider_groups=groups,
        blocked=blocked_agents(project_config, block_host if use_block_host else host),
        harnesses=catalog_harnesses,
        effort_catalogs=catalog if check_launcher_admission else {},
        controls=controls_doc,
        managed_models=managed_models,
        routing_host_unready=frozenset(routing_host_unready),
        launcher_admission=launcher_admission,
        host_routes=(
            getattr(connection.hello, "routes", {})
            if connection is not None and check_launcher_admission
            else {}
        ),
        host_capabilities=host_capabilities,
        pool_admission_blocks=pool_admission_blocks,
        pool_admission_ready=pool_admission_ready,
        pool_admission_retry_at=pool_admission_retry_at,
        pool_admission_reason_valid_until=pool_admission_reason_valid_until,
        pool_refusals=pool_refusals,
        codex_relay_route=relay_route,
    )
    return replace(
        request,
        link_exclusions=external_link_exclusions(
            app, settings, request, time.time(), prune=prune_exclusions
        ),
    )


def _launch_default_model(cache: Any, agent: Any) -> str | None:
    """The spec model a launch with no picked model starts on, read from the metadata cache.

    Harness resolution has just loaded the spec, so this reads memory. It applies
    the ACP spawn's rule (``HARNESS_ACP_MODEL``): stripped, and a Databricks
    serving-endpoint id launches with no model.
    """
    from omnigent.errors import OmnigentError

    if cache is None:
        return None
    try:
        spec = cache.load_spec(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
    except (
        KeyError,
        AttributeError,
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        OmnigentError,
    ):
        return None
    model = spec.executor.model
    if (
        isinstance(model, str)
        and model.strip()
        and not model.startswith(("databricks-", "databricks/"))
    ):
        return model.strip()
    return None


def _quota_candidate_periods(
    app: Any,
    owner: str,
) -> tuple[QuotaTiers, dict[tuple[str, str | None], str]]:
    """Snapshot exact exception keys, including candidates outside configured tiers."""
    from omnigent.server.user_preferences_store import read_collab_settings

    prefs = getattr(app.state, "user_preferences_store", None)
    if prefs is None:
        return QuotaTiers(), {}
    collab = _read(app, owner, "quota periods", lambda: read_collab_settings(prefs, owner), None)
    if collab is None:
        return QuotaTiers(), {}
    periods: dict[tuple[str, str | None], str] = {}
    for rule in collab.quota_period_rules:
        # Equal-specificity duplicates follow the existing resolver's first-row rule.
        periods.setdefault((rule["agent"], rule.get("model")), rule["period"])
    tiers = QuotaTiers(
        collab.quota_tight_below_pct,
        collab.quota_low_below_pct,
        collab.quota_floor_pct,
    )
    return tiers, periods


async def authorize_agents(app: Any, request: ChoiceRequest) -> ChoiceRequest:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._session_create_validation import validate_session_agent

    unavailable = set(request.unavailable)
    for agent_id in request.products:
        if agent_id in unavailable:
            continue
        try:
            await validate_session_agent(
                user_id=request.owner,
                agent_id=agent_id,
                agent_store=app.state.agent_store,
                permission_store=app.state.permission_store,
                conversation_store=app.state.conversation_store,
            )
        except OmnigentError as exc:
            if exc.code not in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN}:
                raise
            unavailable.add(agent_id)
    return replace(request, unavailable=frozenset(unavailable))


def running_pools(
    app: Any, owner: str, settings: SessionChoice, products: Any, now: float, groups=None
):
    from omnigent.server.session_collab import collab_owners_for

    store = app.state.conversation_store
    result: dict[str, list[str]] = {}
    identities = {}
    after = None
    while True:
        page = store.list_conversations(
            kind=None,
            include_archived=False,
            limit=200,
            after=after,
        )
        slot_holders = [session for session in page.data if holds_slot(session, now)]
        owners = (
            collab_owners_for(
                slot_holders,
                store,
                app.state.permission_store,
                known_rows=page.data,
            )
            if slot_holders
            else {}
        )
        for session in slot_holders:
            resolved_owner = owners.get(session.id)
            if resolved_owner is not None and resolved_owner != owner:
                continue
            identity = session_identity(app, session, settings, owner=owner)
            pool = pool_of_session(
                session,
                settings,
                product=identity.product,
                model=identity.model,
                products=products,
                groups=groups,
                host_capabilities=_host_capabilities_for(app, host_id=identity.host, owner=owner),
            )
            identities[session.id] = replace(
                identity, owner_known=resolved_owner is not None, pool=pool
            )
            if pool is not None and resolved_owner is not None:
                result.setdefault(pool, []).append(session.id)
        if not page.has_more or page.last_id is None:
            return RunningSnapshot(
                {pool: tuple(dict.fromkeys(ids)) for pool, ids in result.items()},
                tuple(identities.values()),
            )
        after = page.last_id


def inputs(app: Any, settings: SessionChoice, request: ChoiceRequest, now: float):
    service = getattr(app.state, "agent_quota_service", None)
    readings = (
        _read(
            app,
            request.owner,
            "quota",
            lambda: _pool_readings(
                service,
                QuotaContext(request.owner, request.host),
                now=now,
                read_only=bool(request.preview),
            ),
            {},
        )
        if service
        else {}
    )
    running = _read(
        app,
        request.owner,
        "running",
        lambda: running_pools(
            app, request.owner, settings, request.products, now, request.provider_groups
        ),
        RunningSnapshot(available=False),
    )
    prefs = getattr(app.state, "user_preferences_store", None)
    floors = (
        _read(app, request.owner, "floor off", lambda: prefs.choice_floor_off(request.owner), {})
        if prefs
        else {}
    )
    choice_state = (peek_state_for(app) or ChoiceState()) if request.preview else state_for(app)
    _hydrate_route_holds(app, choice_state, request.owner, now, prune=not request.preview)
    readings = choice_state.quota_readings(request.owner, readings, now, request.provider_groups)
    floors = canonical_pool_values(floors, request.provider_groups)
    return readings, running, floors


def with_resolved_quotas(
    app: Any,
    settings: SessionChoice,
    request: ChoiceRequest,
    floors: Mapping[str, Any],
    now: float,
    *,
    work_type: str | None = None,
    extra_links: Iterable[Link] = (),
    links_override: Iterable[Link] | None = None,
    saved_route: str | None = None,
    check_recoverable_holds: bool = False,
    user_named: bool = False,
) -> ChoiceRequest:
    """Attach read-only QuotaResolution results (and optional clear evidence) per candidate."""
    service = getattr(app.state, "agent_quota_service", None)
    batch_fn = getattr(service, "resolve_quotas_batch", None)
    resolve_fn = getattr(service, "resolve_quota", None)
    if service is None or (not callable(batch_fn) and not callable(resolve_fn)):
        return request
    try:
        choice_state = (
            state_for(app) if check_recoverable_holds else (peek_state_for(app) or ChoiceState())
        )
        if links_override is not None:
            links = list(links_override)
        else:
            host_tiers = settings.hosts.get(request.host, {})
            links = []
            if work_type is not None and work_type in host_tiers:
                for tier in host_tiers[work_type]:
                    for row in tier:
                        links.extend(row.links)
            else:
                for wt_tiers in host_tiers.values():
                    for tier in wt_tiers:
                        for row in tier:
                            links.extend(row.links)
            for preset in settings.presets:
                links.extend(preset.links)
            # A queued binding supersedes the same candidate in today's settings.
            bound_links = []
            for extra in extra_links:
                if extra._bound_routes or extra._bound_pool:
                    bound_links.append(extra)
                else:
                    links.append(extra)
            links[:0] = bound_links
        if not links:
            return request
        member_limits = {
            **settings.limits,
            **canonical_pool_values(settings.limits, request.provider_groups),
        }
        active_relay_holds = (
            {
                hold.route
                for hold in choice_state.route_holds.active_for(request.owner, now)
                if hold.blocks(now) and hold.state == "limited" and hold.code == "relay_limit"
            }
            if check_recoverable_holds
            else set()
        )
        authoritative_collab: Any = None
        effective_groups: ProviderGroups = request.provider_groups
        effective_periods: dict[tuple[str, str | None], str] = dict(request.quota_periods)
        if active_relay_holds:
            from omnigent.server.user_preferences_store import (
                CollabSettings,
                read_authoritative_collab_policy,
            )

            prefs = getattr(app.state, "user_preferences_store", None)
            if prefs is not None:
                try:
                    strict_collab, strict_groups = read_authoritative_collab_policy(
                        prefs, request.owner
                    )
                except Exception:
                    _logger.warning(
                        "Authoritative preferences unavailable for route-hold recovery (%s)",
                        request.owner,
                        exc_info=True,
                    )
                    active_relay_holds = set()
                else:
                    effective_groups = {**request.provider_groups, **strict_groups}
                    merged_periods: dict[tuple[str, str | None], str] = {}
                    for rule in strict_collab.quota_period_rules:
                        merged_periods.setdefault(
                            (rule["agent"], rule.get("model")), rule["period"]
                        )
                    for p_key, p_val in request.quota_periods.items():
                        merged_periods.setdefault(p_key, p_val)
                    effective_periods = merged_periods
                    merged_rules = [
                        {
                            "agent": p_agent,
                            **({"model": p_model} if p_model is not None else {}),
                            "period": p_period,
                        }
                        for (p_agent, p_model), p_period in merged_periods.items()
                    ]
                    authoritative_collab = replace(
                        strict_collab,
                        session_choice=settings,
                        quota_period_rules=merged_rules,
                    )
            else:
                merged_rules = [
                    {
                        "agent": p_agent,
                        **({"model": p_model} if p_model is not None else {}),
                        "period": p_period,
                    }
                    for (p_agent, p_model), p_period in effective_periods.items()
                ]
                authoritative_collab = CollabSettings(
                    session_choice=settings,
                    quota_tight_below_pct=request.quota_tiers.tight_below_pct,
                    quota_low_below_pct=request.quota_tiers.low_below_pct,
                    quota_floor_pct=request.quota_tiers.floor_pct,
                    quota_period_rules=merged_rules,
                )
        route_holds = choice_state.route_holds if active_relay_holds else None
        queries: list[dict[str, Any]] = []
        query_meta: list[tuple[tuple[str, str | None], Link, Link, str, bool]] = []
        seen: set[tuple[str, str | None, str]] = set()
        bound_keys: set[tuple[str, str | None]] = set()
        seen_primary: set[tuple[str, str | None]] = set()
        for raw_link in links:
            cand = _candidate_link(settings, raw_link, request)
            key = (cand.agent_id, cand.model)
            is_bound = bool(cand._bound_routes or cand._bound_pool)
            if not is_bound and key in bound_keys:
                continue
            if is_bound:
                bound_keys.add(key)
            product = request.products.get(cand.agent_id, cand.agent_id)
            pool = pool_of(settings, cand, product, request.provider_groups)
            member_key = (cand._bound_raw_pool or cand.meter) if product == "antigravity" else None
            seen_key = (cand.agent_id, cand.model, member_key or pool)
            if seen_key in seen:
                continue
            seen.add(seen_key)
            cand_routes = cand._bound_routes or (
                provider_route(
                    request.host,
                    cand.agent_id,
                    cand.model,
                    route_pools=settings.codex_route_pools,
                    product=product,
                    groups=request.provider_groups,
                    host_routes=request.host_routes,
                    harness=request.harnesses.get(cand.agent_id),
                    host_capabilities=request.host_capabilities,
                ),
            )
            cand_period = (
                candidate_period_for(
                    effective_periods, effective_groups, cand.agent_id, cand.model
                )
                if authoritative_collab is not None
                else candidate_period(request, cand.agent_id, cand.model)
            )
            for route_idx, route in enumerate(dict.fromkeys(cand_routes)):
                is_primary = route_idx == 0 and key not in seen_primary
                if is_primary:
                    seen_primary.add(key)
                if (
                    not is_primary
                    and route not in active_relay_holds
                    and not (product == "antigravity" and route_idx == 0)
                ):
                    continue
                params = _quota_route_query_params(
                    host=request.host,
                    agent_id=cand.agent_id,
                    product=product,
                    model=cand.model,
                    pool=pool,
                    raw_pool=cand._bound_raw_pool,
                    route=route,
                    groups=request.provider_groups,
                    host_routes=request.host_routes,
                    harness=request.harnesses.get(cand.agent_id),
                    saved_route=saved_route,
                    has_bound_routes=bool(cand._bound_routes),
                )
                query: dict[str, Any] = {
                    "pool": params["pool"],
                    "raw_pool": cand._bound_raw_pool,
                    "route": params["route"],
                    "product": params["product"],
                    "endpoint": params["endpoint"],
                    "require_exact_endpoint_for_clear": params["require_exact_endpoint_for_clear"],
                    "is_launcher": params["is_launcher"],
                    "is_official": params["is_official"],
                    "model": params["model"],
                    "candidate_period": cand_period,
                    "user_named": user_named,
                    "link": cand,
                    "route_holds": choice_state.route_holds
                    if route in active_relay_holds
                    else None,
                    "mutate_route_holds": False,
                }
                queries.append(query)
                query_meta.append((key, raw_link, cand, pool, is_primary))
        results: list[Any]
        if callable(batch_fn):
            batch_call = cast(Callable[..., Any], batch_fn)
            batch_kwargs = _filter_supported_kwargs(
                batch_call,
                {
                    "host_id": request.host,
                    "member_limits": member_limits,
                    "member_floors": floors,
                    "work_type_id": work_type,
                    "user_named": user_named,
                    "route_holds": route_holds,
                    "mutate_route_holds": False,
                    **(
                        {
                            "collab_settings": authoritative_collab,
                            "model_groups": effective_groups,
                        }
                        if authoritative_collab is not None
                        else {}
                    ),
                },
            )
            results = list(
                cast(
                    Iterable[Any],
                    batch_call(request.owner, queries, now, **batch_kwargs),
                )
            )
        elif callable(resolve_fn):
            resolve_call = cast(Callable[..., Any], resolve_fn)
            results = []
            for q in queries:
                call_kwargs = _filter_supported_kwargs(
                    resolve_call,
                    {
                        "host_id": request.host,
                        "product": q["product"],
                        "endpoint": q["endpoint"],
                        "infer_endpoint": False,
                        "require_exact_endpoint_for_clear": q["require_exact_endpoint_for_clear"],
                        "is_launcher": q["is_launcher"],
                        "is_official": q["is_official"],
                        "model": q["model"],
                        "candidate_period": q.get("candidate_period"),
                        "member_limits": member_limits,
                        "member_floors": floors,
                        "raw_pool": q.get("raw_pool"),
                        "link": q.get("link"),
                        "work_type_id": work_type,
                        "user_named": user_named,
                        "route_holds": q.get("route_holds"),
                        "mutate_route_holds": False,
                        **(
                            {
                                "collab_settings": authoritative_collab,
                                "model_groups": effective_groups,
                            }
                            if authoritative_collab is not None
                            else {}
                        ),
                    },
                )
                results.append(
                    resolve_call(request.owner, q["pool"], q["route"], now, **call_kwargs)
                )
        else:
            return request
        resolved: dict[tuple[str, str | None], QuotaResolution] = dict(request.quota_resolutions)
        member_resolutions = dict(request.member_resolutions)
        refreshed_members: set[tuple[str, str | None, str | None]] = set()
        recoverable: dict[tuple[str, str | None, str, str], float] = dict(
            request.recoverable_route_holds
        )
        deadlines = dict(request.recovery_deadlines)
        endpoint_wide_recovery: set[tuple[str, str | None, str, str]] = set(
            request.recoverable_endpoint_wide
        )
        model_scoped_recovery: set[tuple[str, str | None, str, str]] = set(
            request.recoverable_model_scoped
        )
        for q, (key, raw_link, cand, pool, is_primary), res in zip(
            queries, query_meta, results, strict=True
        ):
            if isinstance(res, QuotaResolution):
                if q["product"] == "antigravity" and res.view is not None:
                    from omnigent.server.ag_admission import resolve_member

                    res = resolve_member(
                        settings, request, cand, pool, res, floors, now, work_type
                    )
                    member_key = cand._bound_raw_pool or cand.meter
                    for model in (cand.model, raw_link.model):
                        identity = (cand.agent_id, model, member_key)
                        if identity not in refreshed_members:
                            member_resolutions[identity] = res
                            refreshed_members.add(identity)
                if is_primary:
                    resolved[key] = res
                    if raw_link.model != cand.model:
                        resolved[(raw_link.agent_id, raw_link.model)] = res
                evidence_at = getattr(res, "_clear_evidence_at", None)
                valid_until = res._clear_valid_until
                if evidence_at is not None and valid_until is not None:
                    # A shared clear is valid only while all contributing claims are fresh.
                    deadlines[q["route"]] = min(
                        deadlines.get(q["route"], valid_until), valid_until
                    )
                    recoverable[(cand.agent_id, cand.model, pool, q["route"])] = float(evidence_at)
                    if raw_link.model != cand.model:
                        recoverable[(raw_link.agent_id, raw_link.model, pool, q["route"])] = float(
                            evidence_at
                        )
                    if getattr(res, "_clear_endpoint_wide", False):
                        endpoint_wide_recovery.add((cand.agent_id, cand.model, pool, q["route"]))
                        if raw_link.model != cand.model:
                            endpoint_wide_recovery.add(
                                (raw_link.agent_id, raw_link.model, pool, q["route"])
                            )
                    if getattr(res, "_clear_model_scoped", False):
                        model_scoped_recovery.add((cand.agent_id, cand.model, pool, q["route"]))
                        if raw_link.model != cand.model:
                            model_scoped_recovery.add(
                                (raw_link.agent_id, raw_link.model, pool, q["route"])
                            )
        if (
            resolved == dict(request.quota_resolutions)
            and member_resolutions == dict(request.member_resolutions)
            and deadlines == dict(request.recovery_deadlines)
            and recoverable == dict(request.recoverable_route_holds)
            and endpoint_wide_recovery == set(request.recoverable_endpoint_wide)
            and model_scoped_recovery == set(request.recoverable_model_scoped)
        ):
            return request
        return replace(
            request,
            quota_resolutions=resolved,
            member_resolutions=member_resolutions,
            recoverable_route_holds=recoverable,
            recovery_deadlines=deadlines,
            recoverable_endpoint_wide=frozenset(endpoint_wide_recovery),
            recoverable_model_scoped=frozenset(model_scoped_recovery),
        )
    except Exception:
        _logger.warning("Session quota resolution unavailable", exc_info=True)
        return request


def _route_admission_evidence(
    settings: SessionChoice,
    source: ChoiceRequest,
    link: Link,
    expected_pool: str,
    routes_to_admit: Sequence[str],
    product: str | None,
) -> tuple[dict[str, float], bool, dict[str, float] | None]:
    cand_link = _candidate_link(settings, link, source)
    recoverable = _recoverable_for_candidate(
        source.recoverable_route_holds,
        link=cand_link,
        raw_link=link,
        pool=expected_pool,
        routes=routes_to_admit,
    )
    if not recoverable:
        return {}, False, None
    clear_by_route: dict[str, float] = {}
    for target_route in routes_to_admit:
        clear_allowed, clear_at = _recovery_clear_evidence(
            settings,
            source,
            target_route,
            agent_id=cand_link.agent_id,
            model=cand_link.model,
            pool=expected_pool,
            recoverable=source.recoverable_route_holds,
            product=product,
            harness=source.harnesses.get(link.agent_id),
            endpoint_wide=any(
                key in source.recoverable_endpoint_wide
                for key in (
                    (cand_link.agent_id, cand_link.model, expected_pool, target_route),
                    (link.agent_id, link.model, expected_pool, target_route),
                )
            ),
        )
        if clear_allowed and clear_at is not None:
            clear_by_route[target_route] = clear_at
    clear = len(clear_by_route) == len(routes_to_admit)
    return recoverable, clear, (clear_by_route if clear else None)


def limit_receipt(
    app,
    settings,
    revision,
    link,
    request,
    running,
    now,
    *,
    include_running=False,
    pool_override: str | None = None,
    raw_pool_override: str | None = None,
):
    from omnigent.server.ag_admission import binding_for
    from omnigent.server.session_choice_preview import explain_limits

    product = request.products.get(link.agent_id)
    pool = (
        canonical_pool(pool_override, request.provider_groups)
        if pool_override is not None
        else pool_of(settings, link, product, request.provider_groups)
    )
    raw_pool = (
        raw_pool_override
        if raw_pool_override is not None
        else next(
            (
                raw
                for candidate_pool, raw in cxrouter_pool_candidates(settings, link, request)
                if candidate_pool == pool
            ),
            pool_override,
        )
        if pool_override is not None
        else None
    )
    legacy = (
        _pool_limits_for(
            settings,
            link,
            product,
            request.provider_groups,
            pool=pool if pool_override is not None else None,
            raw_pool=raw_pool,
        )
        if any(canonical_pool(key, request.provider_groups) == pool for key in settings.limits)
        else None
    )
    return {
        "savedRevision": revision,
        "effectiveLimits": explain_limits(
            settings,
            link,
            request,
            running,
            include_running=include_running,
            now=now,
            load_sessions=app.state.conversation_store.get_conversations,
        ),
        "legacyChecks": {
            **binding_for(request, link),
            "pool": pool,
            "limits": legacy.model_dump(mode="json", by_alias=True, exclude_none=True)
            if legacy is not None
            else None,
            "linkMaxRunning": link.max_running,
        },
    }


@dataclass(frozen=True)
class _AdmitBodyOverride:
    """Forwards a modified request body to create without recording a session choice."""

    body: Any


@dataclass
class CreateChoice:
    body: Any
    choice: Choice
    host: str
    stack: AsyncExitStack
    owner: str
    snapshot: SessionChoiceSnapshot
    pool_route: str
    drain_lock: DrainLock | None = None
    replacing_drain_lock: DrainLock | None = None
    committed_drain: bool = False
    permission_tier_source: PermissionTierSource = "host_default"
    inherit_default_effort: bool = False
    choice_source: Literal["session_choice", "explicit_agent"] = "session_choice"
    pool_label: str | None = None
    pool_state: list[dict[str, Any]] = field(default_factory=list)
    discussion_seat: bool = False
    persistent_catalog: list[dict[str, Any]] | None = None
    pin: str | None = None
    exclude: tuple[str, ...] = ()
    differ_from: str | None = None
    required_model: str | None = None
    has_explicit_effort: bool = False
    has_explicit_permission_tier: bool = False
    has_custom_terminal_args: bool = False
    strict_link: bool = False
    _commit_route_admission: Callable[[bool], Awaitable[bool]] | None = field(
        default=None, repr=False
    )
    _finalize_admission: Callable[[bool], Awaitable[None]] | None = field(default=None, repr=False)

    async def default_effort(
        self, app: Any, project_config: dict | None, harness: str | None, model: str | None
    ) -> str | None:
        if not self.inherit_default_effort or harness is None:
            return None
        from omnigent.calling_defaults import load_master

        link = self.choice.link
        assert link is not None
        prefs_store = getattr(app.state, "user_preferences_store", None)
        master = await load_master(self.owner, prefs_store)
        effort, source = await asyncio.to_thread(
            _choice_default_effort,
            app,
            project_config,
            master,
            self.host,
            harness,
            model,
            self.owner,
            self.choice,
        )
        if effort is not None:
            self.choice = replace(
                self.choice,
                link=link.model_copy(update={"effort": effort}),
                effort_source=source,
            )
        return effort

    async def persisted(
        self,
        app: Any,
        session: Conversation,
        *,
        on_committed: Callable[[], None] | None = None,
        defer_until_seeded: Callable[[Callable[[], Awaitable[str | None]]], None] | None = None,
    ) -> None:
        if app.state.permission_store is not None:
            from omnigent.server.auth import LEVEL_OWNER

            await to_thread_joined(app.state.permission_store.ensure_user, self.owner)
            await to_thread_joined(
                app.state.permission_store.grant, self.owner, session.id, LEVEL_OWNER
            )
        from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL

        admitted_slot = session.labels.get(SLOT_LABEL, "").startswith("admitted@")
        host_held = session.labels.get(HOST_LOAD_LABEL, "").startswith(("queued@", "releasing@"))
        if admitted_slot and not self.exclude:
            await self._persist_drain(app)
        route_changed = False
        is_admitted = (
            self.choice.outcome != "hold"
            and not host_held
            and (self.discussion_seat or admitted_slot)
        )
        if self._commit_route_admission is not None:
            try:
                route_changed = await self._commit_route_admission(is_admitted)
            except BaseException:
                if self.committed_drain and self.drain_lock is not None:
                    with suppress(Exception):
                        await await_cleanup_task(
                            asyncio.ensure_future(
                                _close_drain_locks(app, self.owner, drops=(self.drain_lock,))
                            )
                        )
                    self.committed_drain = False
                raise
            if route_changed and on_committed is not None:
                on_committed()
        finalize = self._finalize_admission
        self._finalize_admission = None
        if finalize is not None and is_admitted:
            if defer_until_seeded is not None and not route_changed:
                # Runner lookup and first-input persistence can still undo this child.
                # Do not hold the owner's selection lock across those operations.
                async def seeded() -> str | None:
                    if on_committed is not None:
                        on_committed()
                    async with app.state.child_cap_locks.hold(f"owner:{self.owner}"):
                        await finalize(admitted_slot)
                    return self.choice.reason if self.committed_drain else None

                defer_until_seeded(seeded)
            else:
                await await_joined(finalize(admitted_slot))
        await await_cleanup_task(asyncio.ensure_future(self.stack.aclose()))

    async def _persist_drain(self, app: Any) -> None:
        if self.drain_lock is not None:
            self.committed_drain = await _persist_admitted_drain(
                app,
                self.owner,
                self.snapshot,
                self.drain_lock,
                replacing=self.replacing_drain_lock,
            )
            previous = self.replacing_drain_lock
            if self.committed_drain and (
                previous is None or previous.saved_link != self.drain_lock.saved_link
            ):
                link = self.choice.link
                assert link is not None
                self.choice = replace(
                    self.choice,
                    reason=f"{self.choice.reason}. Started draining {link.model or link.agent_id}",
                )

    def labels(
        self, now: float, *, harness: str | None, host_load_held: bool = False
    ) -> dict[str, str]:
        marker = (
            f"queued@{self.host}@{self.choice.pool}"
            if self.choice.outcome == "hold" or host_load_held
            else f"admitted@{self.host}@{self.choice.pool}@{now}"
        )
        label = self.pool_label if choice_quota_product(harness) == "codex" else None
        labels = choice_labels(
            self.choice,
            self.pool_route,
            label,
            choice_revision=self.choice.saved_revision or getattr(self.snapshot, "revision", None),
        )
        if self.choice.outcome == "hold" or host_load_held:
            from omnigent.server.json_labels import decode_json_labels

            existing = decode_json_labels(labels, CHOICE_LABEL)
            if isinstance(existing, dict):
                flags = self.choice.flags
                rebind_allowed = (
                    self.choice_source == "session_choice"
                    and "user_named" not in flags
                    and "choice_reason" not in flags
                    and not self.has_custom_terminal_args
                    and not self.strict_link
                )
                extra_constraints: dict[str, Any] = {
                    "choice_source": self.choice_source,
                    "rebind_allowed": rebind_allowed,
                    "has_explicit_effort": self.has_explicit_effort,
                    "has_explicit_permission_tier": self.has_explicit_permission_tier,
                }
                if self.pin is not None:
                    extra_constraints["pin"] = self.pin
                if self.exclude:
                    extra_constraints["exclude"] = list(self.exclude)
                if self.differ_from is not None:
                    extra_constraints["differ_from"] = self.differ_from
                if self.required_model is not None:
                    extra_constraints["required_model"] = self.required_model
                labels = {**labels, **_payload_labels({**existing, **extra_constraints})}
        if not self.discussion_seat:
            labels[SLOT_LABEL] = marker
        return labels


def _first_named_chain_link(
    settings: SessionChoice, host: str, work_type: str, agent: str
) -> Link | None:
    tiers = settings.hosts.get(host, {}).get(work_type, ())
    return next(
        (link for tier in tiers for row in tier for link in row.links if link.agent_id == agent),
        None,
    )


def _named_chain_link(settings: SessionChoice, host: str, work_type: str, agent: str) -> Link:
    link = _first_named_chain_link(settings, host, work_type, agent)
    if link is not None and link.model:
        return link
    raise HTTPException(
        409,
        {
            "code": "session_choice_ask",
            "agent": agent,
            "host": host,
            "work_type": work_type,
            "reason": "No model on the named agent's first matching link. Pass model explicitly.",
        },
    )


def _resolve_named_pool_cap(
    settings: SessionChoice,
    link: Link,
    pool: str | None,
    raw_pool: str | None,
    product: str | None,
    request: ChoiceRequest,
    *,
    host: str | None = None,
    work_type: str | None = None,
) -> int | None:
    if link.meter or link.max_running is not None:
        return link.max_running
    use_explicit_pool = raw_pool is not None or (
        pool is not None
        and canonical_pool(pool, request.provider_groups)
        != pool_of(settings, link, product, request.provider_groups)
    )
    cap = _pool_limits_for(
        settings,
        link,
        product,
        request.provider_groups,
        pool=pool if use_explicit_pool else None,
        raw_pool=raw_pool,
    ).max_running
    if pool and cap is None:
        tier_links = (
            (
                item
                for tier in settings.hosts.get(host, {}).get(work_type, ())
                for row in tier
                for item in row.links
            )
            if host and work_type
            else ()
        )
        preset_links = (item for preset in settings.presets for item in preset.links)
        cap = next(
            (
                configured.max_running
                for configured in (*tier_links, *preset_links)
                if configured.max_running is not None
                and pool_of(
                    settings,
                    configured,
                    request.products.get(configured.agent_id),
                    request.provider_groups,
                )
                == pool
            ),
            None,
        )
    return cap


def _with_named_pool_cap(
    settings: SessionChoice,
    link: Link,
    pool: str | None,
    product: str | None,
    request: ChoiceRequest,
    *,
    host: str | None = None,
    work_type: str | None = None,
) -> Link:
    if link.meter or link.max_running is not None:
        return link
    cap = _resolve_named_pool_cap(
        settings,
        link,
        pool,
        None,
        product,
        request,
        host=host,
        work_type=work_type,
    )
    return link if cap is None else link.model_copy(update={"max_running": cap})


def _named_pool_caps(
    settings: SessionChoice,
    link: Link,
    product: str | None,
    request: ChoiceRequest,
    *,
    host: str | None = None,
    work_type: str | None = None,
) -> dict[str, int] | None:
    candidates = cxrouter_pool_candidates(settings, link, request)
    if len(candidates) <= 1:
        return None
    caps: dict[str, int] = {}
    for cand_pool, cand_raw in candidates:
        cap = _resolve_named_pool_cap(
            settings,
            link,
            cand_pool,
            cand_raw,
            product,
            request,
            host=host,
            work_type=work_type,
        )
        if cap is not None:
            caps[cand_pool] = cap
    return caps


def _explicit_named_link(
    app: Any,
    body: Any,
    settings: SessionChoice,
    request: ChoiceRequest,
    *,
    host: str | None = None,
    work_type: str | None = None,
) -> tuple[Link, str | None, ChoiceRequest]:
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    # Validate explicit effort against the resolved model after selection.
    link = Link(agent=body.agent_id, model=body.model_override)
    probe = Conversation(
        id="",
        created_at=0,
        updated_at=0,
        root_conversation_id="",
        agent_id=body.agent_id,
        model_override=body.model_override,
        harness_override=body.harness_override,
    )
    product = choice_quota_product(
        _resolve_harness_impl(
            probe,
            agent_store=app.state.agent_store,
            agent_cache=app.state.agent_cache,
            preserve_acp_namespace=True,
        ),
        host_capabilities=request.host_capabilities,
    )
    if settings.schema_version == 2:
        request = replace(request, products={**request.products, link.agent_id: product})
    if body.model_override is not None:
        link = resolved_link(settings, link, request)
    tier_links = (
        [
            resolved_link(settings, item, request)
            for tier in settings.hosts.get(host, {}).get(work_type, ())
            for row in tier
            for item in row.links
        ]
        if host and work_type
        else []
    )
    preset_links = [
        resolved_link(settings, item, request)
        for preset in settings.presets
        for item in preset.links
    ]
    scoped_links = (*tier_links, *preset_links)
    tier_match = next(
        (
            item
            for item in tier_links
            if item.agent_id == body.agent_id
            and (
                item.model == link.model
                or (
                    item.model is not None
                    and link.model is not None
                    and canonical_model(item.model, request.provider_groups)
                    == canonical_model(link.model, request.provider_groups)
                )
            )
        ),
        None,
    ) or next(
        (item for item in tier_links if item.agent_id == body.agent_id and item.model is None),
        None,
    )
    if tier_match is not None and (tier_match.meter or tier_match.max_running is not None):
        if tier_match.meter:
            link = link.model_copy(update={"meter": tier_match.meter})
        else:
            link = link.model_copy(update={"max_running": tier_match.max_running})
    else:
        mapped_pool = codex_route_pool(settings, link.model, product, request.provider_groups)
        seed_pool = mapped_pool
        if seed_pool is None and product is not None:
            same_model_links = [
                configured
                for configured in scoped_links
                if (
                    request.products.get(configured.agent_id)
                    or choice_quota_product(
                        configured.agent_id,
                        host_capabilities=request.host_capabilities,
                    )
                )
                == product
                and canonical_model(configured.model or "", request.provider_groups)
                == canonical_model(link.model or "", request.provider_groups)
            ]
            own = next(
                (
                    configured
                    for configured in same_model_links
                    if configured.agent_id == body.agent_id
                ),
                None,
            )
            picked_pool_link = own or (same_model_links[0] if same_model_links else None)
            if picked_pool_link is not None:
                seed_pool = pool_of(settings, picked_pool_link, product, request.provider_groups)
        if seed_pool is not None:
            meter = next(
                (
                    configured.meter
                    for configured in scoped_links
                    if configured.meter
                    and canonical_pool(configured.meter, request.provider_groups) == seed_pool
                ),
                None,
            )
            if meter is not None:
                link = link.model_copy(update={"meter": meter})
    pool = pool_of(settings, link, product, request.provider_groups)
    if len(cxrouter_pool_candidates(settings, link, request)) > 1:
        return link, pool, request
    return (
        _with_named_pool_cap(
            settings, link, pool, product, request, host=host, work_type=work_type
        ),
        pool,
        request,
    )


def _choice_default_effort(
    app: Any,
    project_config: dict | None,
    master: dict,
    host: str,
    harness: str,
    model: str | None,
    owner: str,
    choice: Choice,
) -> tuple[str | None, Literal["project_host", "master", "master_native"] | None]:
    from omnigent.calling_defaults import (
        check_offered,
        default_agent_for_host_or_legacy,
        resolve_calling,
    )
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    link = choice.link
    assert link is not None
    probe = Conversation(
        id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=link.agent_id
    )
    agent_store = app.state.agent_store
    agent_cache = getattr(app.state, "agent_cache", None)
    agent_harness = _resolve_harness_impl(
        probe, agent_store=agent_store, agent_cache=agent_cache, preserve_acp_namespace=True
    )
    if (
        agent_harness != harness
        or default_agent_for_host_or_legacy(project_config, host) != link.agent_id
    ):
        project_config = None
    prefs_store = getattr(app.state, "user_preferences_store", None)
    controls_doc = None
    if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
        raw_controls, unreadable = prefs_store.read_agent_controls(owner)
        if not unreadable:
            controls_doc = raw_controls
    groups = read_provider_groups(prefs_store, owner)

    catalogs = getattr(app.state, "host_model_catalog_cache_store", None)
    catalog = (
        next((row for row in catalogs.list([host]) if row["harness"] == harness), None)
        if catalogs is not None
        else None
    )
    if model is None and catalog and not catalog.get("error"):
        catalog_defaults = [
            model_id
            for row in catalog["models"]
            if row.get("isDefault") is True
            and isinstance(model_id := row.get("id") or row.get("model"), str)
            and model_id.strip()
        ]
        if len(catalog_defaults) == 1:
            model = catalog_defaults[0]
    model_resolution = (
        resolve_catalog_model(
            model,
            usable_catalog(catalog),
            groups,
            harness,
            agent_controls=(controls_doc if choice.model_was_omitted else None),
        )
        if model
        else None
    )
    if model_resolution is not None:
        model = model_resolution.model
    for config in (project_config, None) if project_config is not None else (None,):
        defaults = resolve_calling(
            explicit={"agent_id": link.agent_id},
            explicit_fields={"agent_id"},
            project_config=config,
            master=master if config is None else {},
            host_id=host,
            agent_harness=lambda _: harness,
            agent_controls=controls_doc,
        )
        source = defaults.sources["effort"]
        if defaults.effort is None or source not in ("project_host", "master", "master_native"):
            continue
        if source == "project_host" and link.model is not None and not choice.model_was_omitted:
            from omnigent.agent_controls import effective_controls

            if defaults.model is None:
                continue
            mapped_default = effective_controls(
                harness, controls_doc, provider_groups=groups
            ).map_model(defaults.model)
            if canonical_model(link.model, groups) != canonical_model(mapped_default, groups):
                continue
        if not check_offered(
            harness=harness,
            model=model,
            effort=defaults.effort,
            catalog=catalog,
            sources={"model": "explicit", "effort": source},
            host_id=host,
            row_id=model_resolution.row_id if model_resolution is not None else None,
        ):
            return defaults.effort, source
    return None, None


async def _named_calling_model(
    app: Any, body: Any, project: Any, user_id: str | None, host: str
) -> ModelResolution | None:
    """Resolve and validate an omitted named model before checking its pool."""
    from omnigent.server.routes._session_create_validation import resolve_create_calling_stores

    explicit = {
        "agent_id": body.agent_id,
        "reasoning_effort": None,
        "speed": None,
        "permission": None,
    }
    if body.harness_override is not None:
        explicit["harness_override"] = body.harness_override
    result = await resolve_create_calling_stores(
        user_id=user_id,
        project=project,
        host_id=host,
        explicit=explicit,
        explicit_fields=set(explicit),
        path_label="session_create",
        host_store=getattr(app.state, "host_store", None),
        agent_store=app.state.agent_store,
        agent_cache=app.state.agent_cache,
        preferences_store=getattr(app.state, "user_preferences_store", None),
        catalog_store=getattr(app.state, "host_model_catalog_cache_store", None),
        permission_store=app.state.permission_store,
        conversation_store=app.state.conversation_store,
    )
    if result.sources["model"] in {"project_host", "project_legacy", "master", "master_native"}:
        return result.model_resolution
    return None


async def _destination_effort_catalog(
    app: Any,
    body: Any,
    agent_id: str,
    harness: str | None,
    snapshot: dict[str, Any] | None,
    user_id: str,
    host: str | None,
) -> dict[str, Any] | None:
    """Look up only the selected launch destination, even without model mappings."""
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session
    from omnigent.server.routes.sandbox_inference import (
        actual_harness,
        model_destination_catalog,
        model_destination_record,
    )

    spec = await asyncio.to_thread(
        _load_agent_spec_for_session,
        Conversation(
            id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=agent_id
        ),
        app.state.agent_store,
        agent_cache=app.state.agent_cache,
    )
    if spec is not None:
        harness = actual_harness(spec, body.harness_override)
    if not harness:
        return None
    catalog = await model_destination_catalog(
        app.state,
        snapshot=snapshot,
        managed=body.host_type == "managed",
        provider=body.sandbox_provider,
        host=host,
        harness=harness,
        user_id=user_id,
        spec=spec,
    )
    return model_destination_record(catalog)


def _choice_effort(
    effort: str,
    harness: str | None,
    model: str | None,
    rows: Sequence[Mapping[str, Any]],
    *,
    named: bool,
    persistent_error: str | None = None,
) -> tuple[str | None, str | None]:
    """Apply the selected model's effort ladder before persisting a choice."""
    from omnigent.util import reasoning_effort as levels

    supported = levels.efforts_for_harness(harness)
    # Use the shared allow-list when available, including on hosts without a catalog.
    lookup = getattr(levels, "no_effort_model_entry", None)
    if lookup is not None:
        no_effort = lookup(harness, model) is not None
    else:
        no_effort = harness in {"ag-acp", "acp:ag-acp", "antigravity-native"} and (
            (model or "").rsplit("/", 1)[-1] == "gemini-pro-orchestrator-neon"
        )
    if no_effort:
        supported = frozenset()
    else:
        from omnigent.harness_aliases import canonicalize_harness

        selected_row: Mapping[str, Any] | None = None
        if model is None:
            selected_row = next(
                (row for row in rows if row.get("isDefault") or len(rows) == 1),
                None,
            )
        else:
            normalized_harness = harness.strip().lower() if isinstance(harness, str) else None
            canonical_harness = (
                canonicalize_harness(normalized_harness)
                if normalized_harness is not None
                else None
            )
            if normalized_harness in {"ag-acp", "acp:ag-acp"}:
                if model:
                    selected_row = next(
                        (
                            row
                            for row in rows
                            if isinstance(row.get("id"), str) and row.get("id") == model
                        ),
                        None,
                    )
            elif canonical_harness in {"pi", "pi-native"}:
                selected_row = levels.pi_catalog_row(rows, model) if model else None
            else:
                selected_row = next(
                    (
                        row
                        for row in rows
                        if model in (row.get("id"), row.get("model"), row.get("slug"))
                    ),
                    None,
                )
        if selected_row is not None:
            advertised = selected_row.get("efforts") or selected_row.get("start_efforts")
            if selected_row.get("reasoning") is False:
                advertised = []
            elif not isinstance(advertised, list):
                advertised = levels.codex_catalog_effort_levels(None, [selected_row])
                if advertised is None and (
                    selected_row.get("efforts") == [] or selected_row.get("start_efforts") == []
                ):
                    advertised = []
            if isinstance(advertised, list):
                offered = frozenset(item for item in advertised if isinstance(item, str) and item)
                supported = offered if supported is None else offered & supported
                if supported <= {"off", "none"}:
                    supported = frozenset()

    if persistent_error is None and (supported is None or effort in supported):
        return effort, None
    alias = levels.EFFORT_ALIASES.get(effort)
    if alias is not None and supported and alias in supported:
        return alias, None if named else f"effort {effort} mapped to {alias} for model {model!r}"
    target = f"model {model!r}" if model else f"harness {harness!r}"
    if supported is None:
        supported = frozenset()
        unavailable = "unknown (no catalog)"
    else:
        unavailable = "none (no supported effort levels)"
    ladder = [level for level in levels.EFFORT_ORDER if level in supported]
    if named:
        options = ", ".join([*ladder, *sorted(supported.difference(ladder))])
        raise HTTPException(
            400,
            f"Effort {effort!r} is not supported by {target}. "
            f"Supported levels: {options or unavailable}."
            + (f" {persistent_error}" if persistent_error else ""),
        )
    if persistent_error:
        return None, f"effort {effort} ignored: {persistent_error}"
    if effort in levels.EFFORT_ORDER and ladder:
        index = levels.EFFORT_ORDER.index(effort)
        nearest = min(ladder, key=lambda level: abs(levels.EFFORT_ORDER.index(level) - index))
        return nearest, f"effort {effort} mapped to {nearest} for {target}"
    reason = "has no effort control" if not supported else "does not advertise this level"
    return None, f"effort {effort} ignored: {target} {reason}"


def _routing_harness(harness: str | None) -> str | None:
    # Generic ACP agents have distinct launchers, even when they share an adapter.
    if harness and harness.startswith("acp:"):
        return harness
    return canonicalize_harness(harness)


def _effort_compatible_links(
    settings: SessionChoice,
    request: ChoiceRequest,
    links: frozenset[Link],
    effort: str,
    destination: dict[str, Any] | None,
) -> frozenset[Link]:
    """Skip unsupported models before choosing or reserving a slot."""
    from omnigent.util.reasoning_effort import CODEX_PERSISTENT_EFFORT, codex_model_supports_effort

    compatible = set()
    for item in links:
        harness = request.harnesses.get(item.agent_id)
        model = _candidate_link(settings, item, request).model
        rows = request.effort_catalogs.get(harness or "", ())
        if destination is not None:
            rows = destination.get("models") or []
            model = model or destination.get("default_model")
        else:
            model = model or request.effective_models.get(item.agent_id)
        if effort == CODEX_PERSISTENT_EFFORT:
            if harness not in {"codex", "codex-native"} or not codex_model_supports_effort(
                model, rows, effort
            ):
                continue
        else:
            try:
                _choice_effort(effort, harness, model, rows, named=True)
            except HTTPException:
                continue
        compatible.add(item)
    if not compatible:
        raise HTTPException(
            409,
            {
                "code": "session_choice_ask",
                "reason": f"No eligible link supports requested effort {effort!r}"
                + (f" for model {request.required_model!r}" if request.required_model else ""),
            },
        )
    return frozenset(compatible)


@asynccontextmanager
async def admit_create(
    app: Any,
    body: Any,
    caller: Conversation | None,
    user_id: str | None,
    *,
    project: Any = _UNSET,
    calling_project: Any = _UNSET,
    discussion_seat: bool = False,
) -> AsyncIterator[CreateChoice | _AdmitBodyOverride | None]:
    from omnigent.calling_defaults import default_agent_for_host_or_legacy
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.routes._auth_helpers import require_access
    from omnigent.server.session_collab import collab_owner_for

    require_work_type = bool(getattr(body, "require_work_type", False))
    if require_work_type and body.parent_session_id is None:
        raise HTTPException(
            409,
            {
                "code": "work_type_unsupported",
                "reason": "require_work_type applies only to child dispatch",
            },
        )
    if caller is None or body.sub_agent_name is not None or body.harness_override == "auto":
        if require_work_type:
            if caller is None:
                raise HTTPException(
                    409,
                    {
                        "code": "session_choice_unavailable",
                        "reason": "Caller session was not found for strict work-type selection",
                        "message": "Strict work-type selection requires a live caller session.",
                    },
                )
            raise HTTPException(
                409,
                {
                    "code": "work_type_unsupported",
                    "reason": (
                        "require_work_type cannot be used with sub_agent_name or "
                        "harness_override='auto'"
                    ),
                },
            )
        yield None
        return
    permissions = app.state.permission_store
    conversations = app.state.conversation_store
    if permissions is not None:
        await require_access(user_id, caller.id, LEVEL_READ, permissions, conversations)
    owner = collab_owner_for(caller, conversations, permissions)
    host = body.host_id or routing_host_id(caller, conversations)
    if not host:
        if require_work_type:
            raise HTTPException(
                409,
                {
                    "code": "session_choice_unavailable",
                    "reason": "Target host is unavailable for strict work_type selection",
                },
            )
        yield None
        return
    if project is _UNSET:
        project_id = (
            body.project_id if "project_id" in body.model_fields_set else caller.project_id
        )
        projects = getattr(app.state, "project_store", None)
        project = projects.get(project_id, user_id=user_id) if projects and project_id else None
    if calling_project is _UNSET:
        calling_project = project
    override = (
        (project.config.get("orchestration") or {}).get("session_choice") if project else None
    )
    if override == "off":
        if require_work_type:
            raise HTTPException(
                409,
                {
                    "code": "session_choice_off",
                    "reason": "Session choice is disabled for this project",
                    "work_type": body.work_type,
                    "eligible_work_types": [],
                },
            )
        yield None
        return
    pin = override.get("pin") if isinstance(override, dict) else None
    strict_agent = require_work_type and body.agent_id is not None
    strict_link = strict_agent or (require_work_type and pin is not None)
    # Strict requests constrain the routed pick. The ordinary named path can override
    # quotas and cooldowns, including on queue release via the user_named flag.
    named = not require_work_type and bool(
        body.agent_id and (body.user_named or body.choice_reason)
    )
    uses_work_rows = not named and (pin is None or require_work_type)
    j1_applies = (
        body.parent_session_id is None
        and not named
        and project is not None
        and default_agent_for_host_or_legacy(project.config, body.host_id) is not None
    )
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.state.child_cap_locks.hold(f"owner:{owner}"))
        state = state_for(app)
        settings, snapshot = await asyncio.to_thread(choice_settings_snapshot, app, owner)
        if not active_on(settings, host):
            if require_work_type:
                raise HTTPException(
                    409,
                    {
                        "code": "session_choice_unavailable",
                        "reason": "Session choice is not active on target host",
                        "work_type": body.work_type,
                        "host_id": host,
                        "eligible_work_types": [],
                        "savedRevision": snapshot.revision,
                    },
                )
            yield None
            return
        if j1_applies:
            j1_body = body
            if "agent_id" in body.model_fields_set:
                j1_body = body.model_copy(update={"agent_id": None})
                j1_body.model_fields_set.discard("agent_id")
            await stack.aclose()
            yield _AdmitBodyOverride(body=j1_body)
            return
        if uses_work_rows and owner in state.pending_drain_closures:
            if not await _flush_drain_closures(app, owner):
                raise HTTPException(503, {"code": "session_choice_unavailable"})
            settings, snapshot = await asyncio.to_thread(choice_settings_snapshot, app, owner)
        revision = snapshot.revision
        if not active_on(settings, host):
            if require_work_type:
                raise HTTPException(
                    409,
                    {
                        "code": "session_choice_unavailable",
                        "reason": "Session choice is not active on target host",
                        "work_type": body.work_type,
                        "host_id": host,
                        "eligible_work_types": [],
                        "savedRevision": revision,
                    },
                )
            yield None
            return
        eligible_work_types = [
            wt.id for wt in settings.work_types if settings.hosts.get(host, {}).get(wt.id)
        ]
        all_work_types = [wt.id for wt in settings.work_types]
        selected_work_type = body.work_type
        if require_work_type:
            if not isinstance(body.work_type, str) or not body.work_type.strip():
                raise HTTPException(
                    409,
                    {
                        "code": "work_type_required",
                        "reason": "work_type is required when require_work_type=true",
                        "work_types": all_work_types,
                        "eligible_work_types": eligible_work_types,
                        "savedRevision": revision,
                    },
                )
            requested_profile = body.work_type.strip()
            resolved_work, work_flags = resolve_work_type(settings, requested_profile)
            if "unknown_work_type" in work_flags:
                raise HTTPException(
                    409,
                    {
                        "code": "unknown_work_type",
                        "reason": f"Unknown work_type {body.work_type!r}",
                        "requested_work_type": body.work_type,
                        "work_types": all_work_types,
                        "eligible_work_types": eligible_work_types,
                        "savedRevision": revision,
                    },
                )
            if not settings.hosts.get(host, {}).get(resolved_work.id):
                raise HTTPException(
                    409,
                    {
                        "code": "work_type_unavailable",
                        "reason": f"work_type {resolved_work.id!r} is not configured on host",
                        "work_type": resolved_work.id,
                        "host_id": host,
                        "work_types": all_work_types,
                        "eligible_work_types": eligible_work_types,
                        "savedRevision": revision,
                    },
                )
            selected_work_type = resolved_work.id
            if strict_link:
                from omnigent.runner.subagent_routing import subagent_routing_enabled

                # Smart Routing owns the child's first turn, even when the create has
                # a model. It can clear the model or force the harness back to auto.
                if subagent_routing_enabled(getattr(caller, "subagent_routing_override", None)):
                    raise HTTPException(
                        409,
                        {
                            "code": "named_choice_conflict",
                            "reason": "Parent Smart Routing controls the child's harness or model",
                            "work_type": selected_work_type,
                            "eligible_work_types": eligible_work_types,
                            "savedRevision": revision,
                        },
                    )
        now = time.time()
        from omnigent.server.permission_tiers import is_acp_permission_harness

        catalog_harness = body.harness_override
        if catalog_harness == "auto":
            catalog_harness = None
        if catalog_harness and not is_acp_permission_harness(catalog_harness):
            catalog_harness = canonicalize_harness(catalog_harness) or catalog_harness
        block_host = None if body.host_type == "managed" else host
        # A child of a parent with a saved inference binding inherits it at
        # create; admission judges models against that same destination.
        inherited_snapshot: dict[str, Any] | None = None
        if body.parent_session_id:
            from omnigent.server.routes.sandbox_inference import (
                inherited_inference_snapshot,
            )

            inherited_snapshot = await inherited_inference_snapshot(
                conversations, body.parent_session_id
            )
        request = await context_request(
            app,
            owner,
            host,
            settings,
            caller,
            user_id=user_id,
            project_config=project.config if project else None,
            calling_project_config=calling_project.config if calling_project else None,
            load_controls=True,
            managed=body.host_type == "managed",
            sandbox_provider=body.sandbox_provider,
            inherited_snapshot=inherited_snapshot,
            block_host=block_host,
            use_block_host=True,
            additional_agents=(body.agent_id,) if named else (),
            catalog_harness_override=None if strict_link else catalog_harness,
            catalog_override_agent=body.agent_id if named or require_work_type else None,
            effort_agent=body.agent_id if strict_agent and body.reasoning_effort else None,
            pin=pin,
            exclude=tuple(body.exclude),
            differ_from=body.differ_from,
            named_agent=body.agent_id
            if body.agent_id and not named and not require_work_type
            else None,
            independent=body.parent_session_id is None,
            resolve_legacy_models=(
                settings.schema_version == 1
                and not named
                and (
                    "model_override" not in body.model_fields_set
                    or (require_work_type and pin is not None)
                )
            ),
        )
        readings, running, floors = await asyncio.to_thread(inputs, app, settings, request, now)
        request = await authorize_agents(app, request)

        from omnigent.server.auth import RESERVED_USER_LOCAL

        can_see_pool_state = (user_id or RESERVED_USER_LOCAL) == owner

        def _pool_state_payload() -> list[dict[str, Any]]:
            summary_work = None if named else selected_work_type
            cooldowns_map = state.cooldowns_for(
                owner, now, host=host, groups=request.provider_groups
            )
            return [
                entry.payload()
                for entry in build_pool_state_summary(
                    settings,
                    replace(request, recoverable_route_holds={}),
                    readings,
                    running,
                    floors,
                    cooldowns_map,
                    now=now,
                    work_type=summary_work,
                    drain_locks={} if named else snapshot.locks,
                    settings_revision=revision,
                    pool_admissions=state.pool_admission.active(owner, now, host=host),
                    route_holds=state.route_holds.active_for(owner, now),
                )
            ]

        if named:
            request = replace(request, preview=True)
        elif body.model_override is not None:
            request = replace(request, required_model=body.model_override)
        destination = None
        if strict_link:
            allowed = (
                pinned_work_links(settings, request, selected_work_type)
                if pin is not None
                else frozenset(
                    item
                    for tier in settings.hosts[host][selected_work_type]
                    for row in tier
                    for item in row.links
                )
            )
            if body.agent_id is not None:
                allowed = frozenset(item for item in allowed if item.agent_id == body.agent_id)
            if catalog_harness and allowed:
                allowed = frozenset(
                    item
                    for item in allowed
                    if _routing_harness(request.harnesses.get(item.agent_id))
                    == _routing_harness(catalog_harness)
                )
                if not allowed:
                    raise HTTPException(
                        409,
                        {
                            "code": "named_choice_conflict",
                            "reason": "The override conflicts with the registered harness",
                        },
                    )
            if not allowed:
                raise HTTPException(
                    409,
                    {
                        "code": "session_choice_pinned"
                        if pin is not None
                        else "named_choice_conflict",
                        "reason": (
                            f"No link for work_type {selected_work_type!r} on host {host!r}"
                            + (f" with project pin {pin!r}" if pin is not None else "")
                            + (
                                f" for agent {body.agent_id!r}"
                                if body.agent_id is not None
                                else ""
                            )
                        ),
                        **({"pin": pin} if pin is not None else {}),
                        "work_type": selected_work_type,
                        "eligible_work_types": eligible_work_types,
                        "savedRevision": revision,
                    },
                )
            if body.agent_id is not None and body.reasoning_effort:
                if body.host_type == "managed" or inherited_snapshot is not None:
                    destination = (
                        await _destination_effort_catalog(
                            app,
                            body,
                            body.agent_id,
                            request.harnesses.get(body.agent_id),
                            inherited_snapshot,
                            user_id or owner,
                            block_host,
                        )
                        or {}
                    )
                allowed = _effort_compatible_links(
                    settings, request, allowed, body.reasoning_effort, destination
                )
            # The ordinary pin replaces host tiers. Keep the original tiers and caps here.
            request = replace(request, pin=None, allowed_links=allowed)
        if discussion_seat:
            request = replace(request, check_running=False, discussion_seat=True)
        request = await asyncio.to_thread(
            with_resolved_quotas,
            app,
            settings,
            request,
            floors,
            now,
            work_type=None if named else selected_work_type,
            extra_links=(Link(agent=body.agent_id, model=body.model_override),)
            if named and body.agent_id
            else (),
            check_recoverable_holds=not named,
            user_named=bool(named and body.user_named),
        )
        try:
            select_request = replace(request, recoverable_route_holds={}) if named else request
            plan = state.select(
                settings,
                selected_work_type,
                select_request,
                readings,
                running,
                floors,
                now=now,
                drain_locks={} if named else snapshot.locks,
                settings_revision=revision,
                defer_excludes=True,
            )
            choice = plan.choice
        except Exception:
            _logger.exception("Session selection failed")
            raise HTTPException(409, {"code": "session_choice_unavailable"}) from None
        pending_drops: tuple[DrainLock, ...] = ()
        if uses_work_rows:
            if not request.exclude:
                if plan.drops and not await _close_drain_locks(app, owner, drops=plan.drops):
                    raise HTTPException(503, {"code": "session_choice_unavailable"})
            elif choice.outcome not in {"ask", "hold"}:
                drops = plan.drops
                if snapshot.locks:
                    # Pool exclusions apply across the owner's work types and hosts.
                    excluded_pools = {
                        canonical_pool(pool, request.provider_groups) for pool in request.exclude
                    }
                    drops += tuple(
                        lock
                        for lock in snapshot.locks.values()
                        if canonical_pool(lock.pool, request.provider_groups) in excluded_pools
                    )
                if drops:
                    pending_drops = tuple({lock.key: lock for lock in drops}.values())
        if named:
            if body.agent_id and project is not None:
                from omnigent.errors import ErrorCode, OmnigentError
                from omnigent.native.native_coding_agents import public_agent_name
                from omnigent.project_agent_blocks import assert_agent_allowed
                from omnigent.server.routes._session_create_validation import (
                    validate_session_agent,
                )

                named_agent_store = getattr(app.state, "agent_store", None)
                named_agent = None
                if named_agent_store is not None:
                    try:
                        named_agent = await validate_session_agent(
                            user_id=user_id,
                            agent_id=body.agent_id,
                            agent_store=named_agent_store,
                            permission_store=getattr(app.state, "permission_store", None),
                            conversation_store=conversations,
                        )
                    except OmnigentError as exc:
                        if exc.code not in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN}:
                            raise
                if named_agent is not None:
                    named_host_store = getattr(app.state, "host_store", None)
                    named_host = (
                        await asyncio.to_thread(named_host_store.get_host, block_host)
                        if block_host is not None and named_host_store is not None
                        else None
                    )
                    assert_agent_allowed(
                        project=project,
                        host_id=block_host,
                        agent_id=body.agent_id,
                        agent_label=public_agent_name(named_agent.name) or named_agent.name,
                        host_label=(
                            named_host.name
                            if named_host is not None and named_host.name
                            else block_host
                        ),
                    )
            work, _ = resolve_work_type(settings, body.work_type)
            failure: Skipped | None = None
            named_pool_caps: dict[str, int] | None = None
            if "model_override" not in body.model_fields_set:
                saved_link = _first_named_chain_link(settings, host, work.id, body.agent_id)
                if saved_link is not None and saved_link.model:
                    model_was_omitted = False
                    link = resolved_link(settings, saved_link, request)
                    product = request.products.get(link.agent_id)
                    pool = pool_of(settings, link, product, request.provider_groups)
                    if settings.schema_version == 1:
                        named_pool_caps = _named_pool_caps(
                            settings, link, product, request, host=host, work_type=work.id
                        )
                        if named_pool_caps is None:
                            link = _with_named_pool_cap(
                                settings,
                                link,
                                pool,
                                product,
                                request,
                                host=host,
                                work_type=work.id,
                            )
                else:
                    configured_model = None
                    seed = saved_link if saved_link is not None else Link(agent=body.agent_id)
                    if not needs_route_model(
                        settings,
                        seed,
                        request.products.get(seed.agent_id),
                        request.provider_groups,
                    ):
                        configured_model = await _named_calling_model(
                            app, body, calling_project, user_id, host
                        )
                    if configured_model is not None:
                        probe_link = seed.model_copy(update={"model": configured_model.model})
                        object.__setattr__(probe_link, "_model_resolution", configured_model)
                        if settings.schema_version == 1:
                            product = request.products.get(probe_link.agent_id)
                            pool = pool_of(settings, probe_link, product, request.provider_groups)
                            named_pool_caps = _named_pool_caps(
                                settings,
                                probe_link,
                                product,
                                request,
                                host=host,
                                work_type=work.id,
                            )
                            if named_pool_caps is None:
                                probe_link = _with_named_pool_cap(
                                    settings,
                                    probe_link,
                                    pool,
                                    product,
                                    request,
                                    host=host,
                                    work_type=work.id,
                                )
                    else:
                        probe_link = resolved_link(settings, seed, request)
                    if len(cxrouter_pool_candidates(settings, probe_link, request)) > 1:
                        failure = _paused_skip_v2(settings, probe_link, request, running)
                    else:
                        failure = _paused_skip(settings, probe_link, request, running)
                    if (
                        failure is None
                        and probe_link.model is None
                        and settings.schema_version == 2
                        and (effective_model := request.effective_models.get(body.agent_id))
                        is not None
                    ):
                        probe_link = resolved_link(
                            settings,
                            probe_link.model_copy(update={"model": effective_model}),
                            request,
                        )
                        if len(cxrouter_pool_candidates(settings, probe_link, request)) > 1:
                            failure = _paused_skip_v2(settings, probe_link, request, running)
                        else:
                            failure = _paused_skip(settings, probe_link, request, running)
                    if failure is None and configured_model is None:
                        _named_chain_link(settings, host, work.id, body.agent_id)
                    link = probe_link
                    model_was_omitted = True
                    product = request.products.get(link.agent_id)
                    pool = pool_of(settings, link, product, request.provider_groups)
            else:
                model_was_omitted = False
                link, pool, request = _explicit_named_link(
                    app, body, settings, request, host=host, work_type=work.id
                )
                named_pool_caps = _named_pool_caps(
                    settings,
                    link,
                    request.products.get(link.agent_id),
                    request,
                    host=host,
                    work_type=work.id,
                )
            if (
                link._model_resolution is not None
                and link._model_resolution.target is not None
                and link._model_resolution.outcome in {"missing", "unverified"}
            ):
                from omnigent.errors import ErrorCode, OmnigentError

                target_label = (
                    f"sandbox provider {body.sandbox_provider or 'default'!r}"
                    if body.host_type == "managed"
                    else f"host {host!r}"
                )
                raise OmnigentError(
                    f"Model {link._model_resolution.target!r} (from mapping "
                    f"{link._model_resolution.saved} \u2192 {link._model_resolution.target}) "
                    f"is not offered by {target_label}.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if failure is None and (
                (link.agent_id, link.model) not in request.quota_resolutions
                or state.route_holds.has_routes(owner)
            ):
                request = await asyncio.to_thread(
                    with_resolved_quotas,
                    app,
                    settings,
                    request,
                    floors,
                    now,
                    work_type=work.id,
                    links_override=(link,),
                    check_recoverable_holds=True,
                    user_named=body.user_named,
                )
            judged_raw_pool: str | None = None
            named_cooldowns = (
                state.cooldowns_for(owner, now, host=host, groups=request.provider_groups)
                if not body.user_named
                else {}
            )
            if failure is None:
                failure, pool, judged_raw_pool, _ = evaluate_candidate_limits(
                    settings,
                    work,
                    link,
                    request,
                    readings,
                    running,
                    floors,
                    now,
                    user_named=body.user_named,
                    cooldowns=named_cooldowns,
                    include_admission_and_cooldown=not body.user_named,
                    check_running=not discussion_seat,
                    pool_caps=named_pool_caps,
                )
            if failure is None and not body.user_named and pool is not None:
                cooldowns = state.cooldowns_for(
                    owner, now, host=host, groups=request.provider_groups
                )
                failure = pool_block_skip(
                    link, pool, request, cooldowns, now, raw_pool=judged_raw_pool
                )
            if failure:
                receipt = await asyncio.to_thread(
                    limit_receipt,
                    app,
                    settings,
                    revision,
                    link,
                    request,
                    running,
                    now,
                    pool_override=pool or failure.pool,
                    raw_pool_override=judged_raw_pool or failure.raw_pool,
                )
                code = {
                    "stop": "agent_stopped",
                    "exhausted": "agent_exhausted",
                    "reserve": "agent_reserved",
                    "busy": "agent_busy",
                    "excluded": "agent_excluded",
                    "paused": "agent_paused",
                }.get(failure.why, failure.why)
                raise HTTPException(
                    409,
                    {
                        **receipt,
                        "code": code,
                        **(
                            {"reason": PAUSED_REASON, "paused": True}
                            if failure.why == "paused"
                            else {"reason": failure.message}
                            if failure.message is not None
                            else {}
                        ),
                        **(
                            {"clears_at": failure.clears_at}
                            if failure.clears_at is not None
                            else {}
                        ),
                        **(
                            {"pool": failure.display_pool}
                            if failure.display_pool is not None
                            else {}
                        ),
                        "running": list(failure.running),
                        "next": choice.payload(),
                        "reset": failure.until,
                        **({"pool_state": _pool_state_payload()} if can_see_pool_state else {}),
                    },
                )
            warnings = tuple(
                warning
                for warning in choice.warnings
                if warning != f"{choice.pool}: quota unknown"
            )
            choice = replace(
                choice,
                outcome="pick",
                link=link,
                tier=None,
                pool=pool,
                raw_pool=judged_raw_pool,
                reason="Named by user" if body.user_named else body.choice_reason,
                flags=("user_named" if body.user_named else "choice_reason",),
                warnings=warnings
                + unknown_quota_warning(
                    settings, link, request, readings, floors, now, pool, raw_pool=judged_raw_pool
                ),
                notes=model_notes(link, request),
                model_was_omitted=model_was_omitted,
            )
        if choice.outcome == "ask":
            payload = choice.payload()
            payload["skipped"] = [
                {
                    **item.payload(),
                    **await asyncio.to_thread(
                        limit_receipt,
                        app,
                        settings,
                        revision,
                        item.link,
                        request,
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
                                request,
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
            all_paused_ask = (
                bool(choice.skipped) and all(item.why == "paused" for item in choice.skipped)
            ) or choice.reason.startswith(PAUSED_REASON)
            availability = getattr(app.state, "dispatch_availability", None)
            if (
                availability is not None
                and not named
                and body.parent_session_id is not None
                and not all_paused_ask
                and any(item.why in QUOTA_OR_ROUTE_FAULT_WHYS for item in choice.skipped)
            ):
                from omnigent.db.db_models import current_workspace_id

                blocked_pools = tuple(
                    dict.fromkeys(
                        item.pool
                        for item in choice.skipped
                        if item.why in QUOTA_OR_ROUTE_FAULT_WHYS and item.pool
                    )
                )
                availability.record_dispatch_blocked(
                    app,
                    current_workspace_id(),
                    owner,
                    body.parent_session_id,
                    host,
                    work_type=selected_work_type,
                    pools=blocked_pools,
                    clears_at=choice.clears_at,
                )
            raise HTTPException(
                409,
                {
                    "code": "session_choice_ask",
                    **payload,
                    "savedRevision": revision,
                    **({"pool_state": _pool_state_payload()} if can_see_pool_state else {}),
                    **({"eligible_work_types": eligible_work_types} if require_work_type else {}),
                    **({"paused": True} if all_paused_ask else {}),
                },
            )
        assert choice.link is not None
        link = choice.link
        effort_source: Literal["explicit", "link", "project_host"] | None = None
        persistent_catalog = None
        if (effort := body.reasoning_effort) is not None:
            from omnigent.util.reasoning_effort import CODEX_PERSISTENT_EFFORT

            harness = request.harnesses.get(link.agent_id)
            model = link.model or request.effective_models.get(link.agent_id)
            rows = request.effort_catalogs.get(harness or "", ())
            if body.host_type == "managed" or inherited_snapshot is not None:
                if destination is None:
                    destination = await _destination_effort_catalog(
                        app,
                        body,
                        link.agent_id,
                        harness,
                        inherited_snapshot,
                        user_id or owner,
                        block_host,
                    )
                rows = (destination or {}).get("models") or []
                if effort == CODEX_PERSISTENT_EFFORT:
                    persistent_catalog = rows
                model = link.model or (destination or {}).get("default_model")
            warning = None
            persistent_error = None
            if effort == CODEX_PERSISTENT_EFFORT:
                from omnigent.errors import OmnigentError
                from omnigent.server.routes._session_create_validation import (
                    validate_codex_persistent_effort,
                )

                try:
                    await validate_codex_persistent_effort(
                        effort=effort,
                        harness=harness,
                        model=model,
                        host_id=block_host,
                        catalog_rows=persistent_catalog,
                        catalog_store=getattr(app.state, "host_model_catalog_cache_store", None),
                    )
                except OmnigentError as exc:
                    persistent_error = exc.message
            if effort != CODEX_PERSISTENT_EFFORT or persistent_error is not None:
                effort, warning = _choice_effort(
                    effort,
                    harness,
                    model,
                    rows,
                    named=named or strict_agent,
                    persistent_error=persistent_error,
                )
            if warning:
                choice = replace(choice, warnings=(*choice.warnings, warning))
            link = link.model_copy(update={"effort": effort})
            effort_source = "explicit" if effort is not None else None
        elif "reasoning_effort" in body.model_fields_set:
            link = link.model_copy(update={"effort": None})
        elif link.effort is not None:
            effort_source = "link"
        product = request.products.get(link.agent_id)
        if needs_route_model(settings, link, product, request.provider_groups):
            raise HTTPException(
                409,
                {"code": "session_choice_ask", "reason": "Choose a model for this Codex route"},
            )
        if body.permission_tier is not None or body.permission_mode is not None:
            tier_source: PermissionTierSource = "explicit"
            selected_permission_tier = body.permission_tier
        elif body.parent_session_id is not None and link.permission_tier is not None:
            tier_source = "link"
            selected_permission_tier = link.permission_tier
        else:
            tier_source = "host_default"
            selected_permission_tier = None
        choice = replace(
            choice,
            link=link,
            permission_tier=selected_permission_tier,
            permission_tier_source=tier_source,
            effort_source=effort_source,
        )
        receipt = await asyncio.to_thread(
            limit_receipt,
            app,
            settings,
            revision,
            link,
            request,
            running,
            now,
            pool_override=choice.pool,
            raw_pool_override=choice.raw_pool,
        )
        choice = replace(
            choice,
            saved_revision=receipt["savedRevision"],
            effective_limits=receipt["effectiveLimits"],
            legacy_checks=receipt["legacyChecks"],
        )
        update_fields: dict[str, Any] = {
            "agent_id": link.agent_id,
        }
        # A named pick with a gap leaves that field to the create resolver.
        # A routed pick keeps its model and the compatibility rules for effort.
        if not named or link.model is not None or "model_override" in body.model_fields_set:
            update_fields["model_override"] = link.model
        if not named or link.effort is not None:
            update_fields["reasoning_effort"] = link.effort
        if tier_source == "link":
            update_fields["permission_tier"] = selected_permission_tier
        updated = body.model_copy(update=update_fields)
        pool_route = provider_route(
            host,
            link.agent_id,
            link.model,
            route_pools=settings.codex_route_pools,
            product=product,
            groups=request.provider_groups,
            host_routes=request.host_routes,
            harness=request.harnesses.get(link.agent_id),
            host_capabilities=request.host_capabilities,
        )
        commit_route_admission: Callable[[bool], Awaitable[bool]] | None = None

        def _route_limited() -> HTTPException:
            availability = getattr(app.state, "dispatch_availability", None)
            if availability is not None and not named and body.parent_session_id is not None:
                from omnigent.db.db_models import current_workspace_id

                availability.record_dispatch_blocked(
                    app,
                    current_workspace_id(),
                    owner,
                    body.parent_session_id,
                    host,
                    work_type=selected_work_type,
                    pools=(choice.pool,) if choice.pool else (),
                    routes=(pool_route,),
                    clears_at=route_release_deadline(state, owner, (pool_route,), time.time()),
                )
            return HTTPException(
                409, {"code": "session_choice_ask", "reason": "Provider route is limited"}
            )

        if choice.outcome != "hold":
            admit_now = time.time()
            store = _route_snapshot_store(app)
            cand_link = _candidate_link(settings, link, request)
            admitted_pool = (
                canonical_pool(choice.pool, request.provider_groups)
                if choice.pool
                else pool_of(settings, cand_link, product, request.provider_groups)
            )
            admit_recoverable, clear_recoverable, clear_evidence = _route_admission_evidence(
                settings, request, link, admitted_pool, (pool_route,), product
            )
            quota_bypass_deadlines, quota_bypass_validator = router_group_quota_bypass_plan(
                settings,
                request,
                link,
                admitted_pool,
                (pool_route,),
                state,
                owner,
                admit_now,
                readings=readings,
            )
            if not await asyncio.to_thread(
                state.route_holds.can_admit_routes,
                owner,
                (pool_route,),
                store,
                admit_now,
                recoverable=admit_recoverable,
                clear_recoverable=clear_recoverable,
                clear_evidence=clear_evidence,
                quota_bypass_deadlines=quota_bypass_deadlines,
                quota_bypass_validator=quota_bypass_validator,
            ):
                raise _route_limited()
            route_changed: bool | None = None

            async def _commit_route(allow_commit: bool = True) -> bool:
                nonlocal route_changed
                if route_changed is not None:
                    return route_changed
                if not allow_commit:
                    route_changed = False
                    return False
                outcome = await _admit_routes_joined(
                    state.route_holds,
                    owner,
                    (pool_route,),
                    store,
                    time.time(),
                    recoverable=admit_recoverable,
                    recovery_deadlines=request.recovery_deadlines,
                    clear_recoverable=clear_recoverable,
                    clear_evidence=clear_evidence,
                    quota_bypass_deadlines=quota_bypass_deadlines,
                    quota_bypass_validator=quota_bypass_validator,
                )
                if outcome in ("admitted", "committed"):
                    route_changed = outcome == "committed"
                    return route_changed
                if outcome == "cancelled":
                    raise asyncio.CancelledError()
                raise _route_limited()

            commit_route_admission = _commit_route
        choice_obj = CreateChoice(
            updated,
            choice,
            host,
            stack,
            owner,
            snapshot,
            pool_route,
            plan.lock if not named else None,
            plan.replacing_lock if not named else None,
            permission_tier_source=tier_source,
            inherit_default_effort=(
                not named
                and link.effort is None
                and "reasoning_effort" not in body.model_fields_set
            ),
            choice_source="explicit_agent" if named else "session_choice",
            pool_label=(
                relay_pool_label(settings, choice, request, codex_relay_route(app, owner, host))
                if body.host_type != "managed" and inherited_snapshot is None
                else None
            ),
            pool_state=_pool_state_payload(),
            discussion_seat=discussion_seat,
            persistent_catalog=persistent_catalog,
            # A strict project intersection already used the actual work rows.
            pin=request.pin,
            exclude=tuple(body.exclude),
            differ_from=body.differ_from,
            required_model=body.model_override if not named else None,
            has_explicit_effort=(
                body.reasoning_effort is not None or "reasoning_effort" in body.model_fields_set
            ),
            has_explicit_permission_tier=(
                body.permission_tier is not None or body.permission_mode is not None
            ),
            has_custom_terminal_args=bool(getattr(body, "terminal_launch_args", None)),
            strict_link=request.allowed_links is not None,
            _commit_route_admission=commit_route_admission,
        )
        body_completed = False

        async def _finalize_admission(admitted_slot: bool) -> None:
            if not named:
                _start_exclusions(
                    state, owner, request.exclude, request.provider_groups, choice.pool
                )
            drops = pending_drops
            lock = choice_obj.drain_lock
            if admitted_slot and lock is not None:
                # Keep the observed lock until its replacement wins the same transaction.
                for old in drops:
                    if old.key == lock.key:
                        choice_obj.replacing_drain_lock = old
                        drops = tuple(drop for drop in drops if drop.key != lock.key)
                        break
            if drops and not await _close_drain_locks(app, owner, drops=drops):
                _logger.warning("Could not close excluded drain locks for %s", owner)
            if admitted_slot:
                await choice_obj._persist_drain(app)

        if choice_obj.exclude:
            choice_obj._finalize_admission = _finalize_admission
        try:
            yield choice_obj
            body_completed = True
        finally:
            if body_completed and commit_route_admission is not None:
                await commit_route_admission(True)
            if (
                body_completed
                and choice_obj._finalize_admission is not None
                and choice.outcome != "hold"
            ):
                await await_joined(_finalize_admission(False))


async def resolved_pool_state_for_session(
    app: Any,
    session: Conversation,
    *,
    owner: str,
    now: float | None = None,
) -> list[dict[str, Any]] | None:
    """Build pool_state summary with full live selector inputs when choice is configured."""
    from omnigent.runner.routing import routing_host_id

    host = routing_host_id(session, app.state.conversation_store)
    if not host:
        return None
    choice_state = peek_state_for(app)
    if choice_state is None:
        return None
    try:
        settings, snapshot = await asyncio.to_thread(choice_settings_snapshot, app, owner)
    except HTTPException:
        return None
    check_now = time.time() if now is None else now
    request = await context_request(
        app,
        owner,
        host,
        settings,
        session,
        preview=True,
        load_controls=True,
        refresh_catalogs=False,
        prune_exclusions=False,
    )
    readings, running, floors = await asyncio.to_thread(inputs, app, settings, request, check_now)
    request = await authorize_agents(app, request)
    request = await asyncio.to_thread(
        with_resolved_quotas,
        app,
        settings,
        request,
        floors,
        check_now,
    )
    cooldowns_map = choice_state.cooldowns_for(
        owner, check_now, host=host, groups=request.provider_groups
    )
    entries = build_pool_state_summary(
        settings,
        request,
        readings,
        running,
        floors,
        cooldowns_map,
        now=check_now,
        drain_locks=snapshot.locks,
        settings_revision=snapshot.revision,
        pool_admissions=choice_state.pool_admission.active(owner, check_now, host=host),
        route_holds=choice_state.route_holds.active_for(owner, check_now),
    )
    return [entry.payload() for entry in entries]


_release_retry_slot: ContextVar[list[float] | None] = ContextVar(
    "release_choice_retry", default=None
)


@contextmanager
def capture_release_retry_deadline() -> Iterator[list[float]]:
    """Collect any live admission retry timestamp produced by ``release_choice``."""
    slot: list[float] = []
    token = _release_retry_slot.set(slot)
    try:
        yield slot
    finally:
        _release_retry_slot.reset(token)


def _failure_retry_at(failure: Any, now: float) -> float | None:
    if failure is None:
        return None
    reason = str(getattr(failure, "why", None) or getattr(failure, "reason", None) or "")
    if reason == "busy" or reason.startswith("busy."):
        return None
    candidates = [
        ts
        for attr in ("until", "clears_at")
        if (ts := _finite_future(getattr(failure, attr, None), now)) is not None
    ]
    return max(candidates) if candidates else None


def _record_retry_deadline(failure: Any, now: float) -> None:
    retry_at = _failure_retry_at(failure, now)
    if retry_at is not None and (slot := _release_retry_slot.get()) is not None:
        slot.append(retry_at)


def route_release_deadline(
    state: ChoiceState, owner: str, routes: Sequence[str], now: float
) -> float | None:
    return min(
        (
            deadline
            for route in routes
            if (hold := state.route_holds.get(owner, route)) is not None
            if (deadline := _finite_future(hold.until or hold.probe_after, now)) is not None
        ),
        default=None,
    )


async def plan_release_choice(
    app: Any, session: Conversation, host: str, *, locked_owner: str | None = None
) -> ChoiceReleasePlan:
    """Evaluate full eligibility and return a pure release/abort plan without mutating labels."""
    from omnigent.errors import OmnigentError
    from omnigent.project_agent_blocks import assert_agent_allowed
    from omnigent.server.routes._session_create_validation import validate_session_agent
    from omnigent.server.session_choice import _filter_link
    from omnigent.server.session_collab import collab_owner_for

    marker = session.labels.get(SLOT_LABEL, "")
    if not marker.startswith(("queued@", "releasing@")):
        return ChoiceReleasePlan(action="admit", marker=marker)
    record = choice_record(session)
    if record is None:
        return ChoiceReleasePlan(
            action="abort_denied", marker=marker, fault_reason="missing_choice_record"
        )
    conversations = app.state.conversation_store
    permissions = app.state.permission_store
    owner = locked_owner or await asyncio.to_thread(
        collab_owner_for, session, conversations, permissions
    )
    lock = (
        nullcontext()
        if locked_owner is not None
        else app.state.child_cap_locks.hold(f"owner:{owner}")
    )
    async with lock:
        current = await asyncio.to_thread(conversations.get_conversation, session.id)
        if current is None or current.labels.get(SLOT_LABEL) != marker:
            return ChoiceReleasePlan(action="wait", marker=marker)
        now = time.time()
        if marker.startswith("releasing@"):
            with suppress(ValueError):
                released_at = float(marker.rsplit("@", 1)[-1])
                if now - released_at < 120:
                    return ChoiceReleasePlan(
                        action="wait", marker=marker, retry_at=released_at + 120
                    )
        try:
            settings, snapshot = await asyncio.to_thread(choice_settings_snapshot, app, owner)
            revision = snapshot.revision
        except HTTPException:
            _logger.warning("Session choice release configuration unavailable for %s", session.id)
            return ChoiceReleasePlan(
                action="abort_denied",
                marker=marker,
                owner=owner,
                fault_reason="session_choice_configuration",
            )
        # Effort is already validated and persisted at create. It may be an explicit
        # launch-only value (persistent), which is invalid in saved policy links.
        link_fields = {
            key: record[key] for key in ("agent", "model", "meter", "maxRunning") if key in record
        }
        if record.get("permissionTier") in {"ask", "plan", "accept-edits", "auto"}:
            link_fields["permissionTier"] = record["permissionTier"]
        link = Link.model_validate(link_fields)
        # The label's pool owns the queued session even after a meter edit.
        link = link.model_copy(
            update={"meter": record.get("pool") if record.get("meter") else None}
        )
        if settings.schema_version == 2:
            identity = await asyncio.to_thread(
                session_identity, app, current, settings, owner=owner
            )
            if identity.agent is None or identity.host != host:
                return ChoiceReleasePlan(
                    action="abort_denied",
                    marker=marker,
                    owner=owner,
                    fault_reason="identity_unavailable",
                )
            link = link.model_copy(update={"agent_id": identity.agent, "model": identity.model})
        if settings.work_types:
            work, _ = resolve_work_type(settings, record.get("work_type"))
        else:
            settings = settings.model_copy(
                update={"work_types": (WorkType(id="work", label="Work"),)}
            )
            work = settings.work_types[0]
        project_store = getattr(app.state, "project_store", None)
        project = (
            await asyncio.to_thread(project_store.get, current.project_id, user_id=owner)
            if project_store is not None and current.project_id is not None
            else None
        )
        saved_exclude = record.get("exclude")
        request = await context_request(
            app,
            owner,
            host,
            settings,
            None,
            user_id=owner,
            project_config=project.config if project is not None else None,
            load_controls=True,
            additional_agents=(link.agent_id,),
            pin=record.get("pin") if isinstance(record.get("pin"), str) else None,
            exclude=(
                tuple(str(x) for x in saved_exclude) if isinstance(saved_exclude, list) else ()
            ),
            differ_from=(
                record.get("differ_from") if isinstance(record.get("differ_from"), str) else None
            ),
            independent=False,
        )
        if isinstance(record.get("required_model"), str) and record.get("required_model"):
            request = replace(request, required_model=record["required_model"])
        request = await authorize_agents(app, request)
        agent_store = getattr(app.state, "agent_store", None)
        if agent_store is not None:
            try:
                agent_row = await validate_session_agent(
                    user_id=owner,
                    agent_id=link.agent_id,
                    agent_store=agent_store,
                    permission_store=permissions,
                    conversation_store=conversations,
                )
                if project is not None:
                    assert_agent_allowed(
                        project=project,
                        host_id=host,
                        agent_id=link.agent_id,
                        agent_label=getattr(agent_row, "name", None) or link.agent_id,
                        host_label=host,
                    )
            except OmnigentError as exc:
                return ChoiceReleasePlan(
                    action="abort_denied",
                    marker=marker,
                    owner=owner,
                    work_type=work.id,
                    fault_reason=str(exc.code),
                )
        bound_pool = record.get("pool")
        bound_raw_pool = record.get("rawPool") if isinstance(record.get("rawPool"), str) else None
        bound_route = record.get("poolRoute")
        product = request.products.get(link.agent_id)
        live_route = provider_route(
            host,
            link.agent_id,
            link.model,
            route_pools=settings.codex_route_pools,
            product=product,
            groups=request.provider_groups,
            host_routes=request.host_routes,
            harness=request.harnesses.get(link.agent_id),
            host_capabilities=request.host_capabilities,
        )
        if isinstance(bound_route, str):
            routes = (
                (bound_route, live_route)
                if live_route != bound_route and str(json.loads(live_route)[2]).startswith("ep-")
                else (bound_route,)
            )
            object.__setattr__(link, "_bound_routes", routes)
        elif str(json.loads(live_route)[2]).startswith("ep-"):
            object.__setattr__(link, "_bound_routes", (live_route,))
        if isinstance(bound_pool, str) and bound_pool:
            different_pool = pool_of(
                settings, link, product, request.provider_groups
            ) != canonical_pool(bound_pool, request.provider_groups)
            if different_pool or (
                product == "codex"
                and codex_route_pool(settings, link.model, product, request.provider_groups)
                is not None
            ):
                object.__setattr__(link, "_bound_pool", bound_pool)
                if bound_raw_pool is not None:
                    object.__setattr__(link, "_bound_raw_pool", bound_raw_pool)
            elif bound_raw_pool is not None:
                object.__setattr__(link, "_bound_raw_pool", bound_raw_pool)
            if different_pool and not link._bound_routes:
                # Older labels saved the pool without recording whether the route was mapped.
                prefix = (link.model or "").partition("/")[0]
                object.__setattr__(
                    link,
                    "_bound_routes",
                    (
                        provider_route(host, link.agent_id, link.model),
                        provider_route(
                            host,
                            link.agent_id,
                            link.model,
                            route_pools={prefix: bound_pool},
                            product=product,
                            groups=request.provider_groups,
                        ),
                    ),
                )
        readings, running, floors = await asyncio.to_thread(inputs, app, settings, request, now)
        running = (
            running.without(session.id)
            if isinstance(running, RunningSnapshot)
            else {
                pool: tuple(sid for sid in ids if sid != session.id)
                for pool, ids in running.items()
            }
        )
        state = state_for(app)
        cooldowns = state.cooldowns_for(owner, now, host=host, groups=request.provider_groups)
        # The queued model was already resolved at admission. Apply live model
        # maps only when considering a new candidate, not to that saved identity.
        bound_request = replace(
            request,
            controls=None,
            required_model=(link.model or request.required_model)
            if request.required_model
            else None,
        )
        expected_pool = (
            canonical_pool(bound_pool, request.provider_groups)
            if isinstance(bound_pool, str)
            else canonical_pool(
                pool_of(settings, link, product, request.provider_groups),
                request.provider_groups,
            )
        )

        def _resolve_live_link(item: Link) -> Link:
            if item.model is not None or link.model is None:
                return item
            return resolved_link(
                settings, item.model_copy(update={"model": link.model}), bound_request
            )

        def _matches_bound_pool(live_item: Link) -> bool:
            live_product = request.products.get(live_item.agent_id, live_item.agent_id)
            live_pool = pool_of(settings, live_item, live_product, request.provider_groups)
            if live_pool == expected_pool:
                return True
            prefix, sep, model_name = (live_item.model or "").partition("/")
            return bool(
                isinstance(bound_pool, str)
                and bound_pool
                and sep
                and prefix == "cxrouter"
                and model_name
                and _is_codex_harness_for_link(live_item, request)
            )

        live_tier_links = [
            resolved_link(
                settings,
                item,
                bound_request if item.model == link.model and item.model is not None else request,
            )
            for tier in settings.hosts.get(host, {}).get(work.id, ())
            for row in tier
            for item in row.links
        ]
        live_match = next(
            (
                item
                for item in live_tier_links
                if item.agent_id == link.agent_id
                and (
                    item.model == link.model
                    or (
                        item.model is not None
                        and link.model is not None
                        and canonical_model(item.model, request.provider_groups)
                        == canonical_model(link.model, request.provider_groups)
                    )
                )
                and _matches_bound_pool(item)
            ),
            None,
        ) or next(
            (
                resolved
                for item in live_tier_links
                if item.agent_id == link.agent_id and item.model is None
                for resolved in (_resolve_live_link(item),)
                if _matches_bound_pool(resolved)
            ),
            None,
        )
        if live_match is not None:
            paused_check_link = live_match
            live_product = request.products.get(live_match.agent_id, live_match.agent_id)
            if (
                isinstance(bound_pool, str)
                and bound_pool
                and (
                    pool_of(settings, live_match, live_product, request.provider_groups)
                    != expected_pool
                    or (
                        live_product == "codex"
                        and codex_route_pool(
                            settings, live_match.model, live_product, request.provider_groups
                        )
                        is not None
                    )
                )
            ):
                paused_check_link = live_match.model_copy()
                object.__setattr__(paused_check_link, "_bound_pool", expected_pool)
                if bound_raw_pool is not None:
                    object.__setattr__(paused_check_link, "_bound_raw_pool", bound_raw_pool)
            elif bound_raw_pool is not None:
                paused_check_link = live_match.model_copy()
                object.__setattr__(paused_check_link, "_bound_raw_pool", bound_raw_pool)
            if live_match.max_running == 0 or _paused_skip(
                settings, paused_check_link, request, running
            ):
                return ChoiceReleasePlan(
                    action="wait",
                    marker=marker,
                    owner=owner,
                    work_type=work.id,
                    pool=expected_pool,
                )
        is_user_named = "user_named" in record.get("flags", ())
        route_request = await asyncio.to_thread(
            with_resolved_quotas,
            app,
            settings,
            bound_request,
            floors,
            now,
            work_type=work.id,
            links_override=(link,),
            saved_route=bound_route if isinstance(bound_route, str) else None,
            check_recoverable_holds=True,
            user_named=is_user_named,
        )
        if is_user_named:
            failure = check_candidate_limits(
                settings,
                work,
                link,
                route_request,
                readings,
                running,
                floors,
                now,
                user_named=True,
            )
        else:
            failure = _filter_link(
                settings, work, link, route_request, readings, running, floors, cooldowns, now
            )
        route = link._bound_routes[0] if link._bound_routes else live_route

        async def _route_commit(
            checked: ChoiceRequest,
            candidate: Link,
            pool: str,
            routes: tuple[str, ...],
            candidate_product: str | None,
        ) -> Callable[[], Awaitable[RouteAdmission | Literal["cancelled"]]] | None:
            recoverable, clear_recoverable, clear_evidence = _route_admission_evidence(
                settings, checked, candidate, pool, routes, candidate_product
            )
            store = _route_snapshot_store(app)
            check_now = time.time()
            quota_bypass_deadlines, quota_bypass_validator = router_group_quota_bypass_plan(
                settings,
                checked,
                candidate,
                pool,
                routes,
                state,
                owner,
                check_now,
                readings=readings,
            )
            if not await asyncio.to_thread(
                state.route_holds.can_admit_routes,
                owner,
                routes,
                store,
                check_now,
                recoverable=recoverable,
                clear_recoverable=clear_recoverable,
                clear_evidence=clear_evidence,
                quota_bypass_deadlines=quota_bypass_deadlines,
                quota_bypass_validator=quota_bypass_validator,
            ):
                return None

            async def commit() -> RouteAdmission | Literal["cancelled"]:
                return await _admit_routes_joined(
                    state.route_holds,
                    owner,
                    routes,
                    store,
                    time.time(),
                    recoverable=recoverable,
                    recovery_deadlines=checked.recovery_deadlines,
                    clear_recoverable=clear_recoverable,
                    clear_evidence=clear_evidence,
                    quota_bypass_deadlines=quota_bypass_deadlines,
                    quota_bypass_validator=quota_bypass_validator,
                )

            return commit

        def drain_swap(
            checked: ChoiceRequest,
            candidate: Link,
            admitted_pool: str,
            selected: ChoicePlan | None = None,
        ) -> tuple[DrainLock, DrainLock] | None:
            if not snapshot.locks or not checked.exclude or checked.pin is not None:
                return None
            excluded = {canonical_pool(pool, checked.provider_groups) for pool in checked.exclude}
            # Reuse the work-row planner with the actual admitted candidate. The
            # queued receipt keeps the launch effort, not the original lock proposal.
            picked = selected or plan_choice(
                settings,
                work.id,
                replace(
                    checked,
                    preview=True,
                    only_agent=candidate.agent_id,
                    required_model=candidate.model,
                ),
                state.quota_readings(owner, readings, now, checked.provider_groups),
                running,
                floors,
                {**cooldowns, **dict.fromkeys(excluded, now + POOL_COOLDOWN_SECONDS)},
                {},
                now=now,
                drain_locks=snapshot.locks,
                settings_revision=revision,
            )
            replacement = picked.lock
            if replacement is None or replacement.pool != admitted_pool:
                return None
            existing = snapshot.locks.get(replacement.key)
            if (
                existing is None
                or canonical_pool(existing.pool, checked.provider_groups) not in excluded
            ):
                return None
            return existing, replacement

        def _route_outage(pools: tuple[str, ...], routes: tuple[str, ...]) -> ChoiceReleasePlan:
            return ChoiceReleasePlan(
                action="abort_outage",
                marker=marker,
                owner=owner,
                work_type=work.id,
                fault_reason="route_hold",
                affected_pools=pools,
                affected_routes=routes,
                clears_at=route_release_deadline(state, owner, routes, time.time()),
                pool=expected_pool,
            )

        if failure is None:
            receipt = await asyncio.to_thread(
                limit_receipt,
                app,
                settings,
                revision,
                link,
                route_request,
                running,
                now,
                pool_override=bound_pool if isinstance(bound_pool, str) and bound_pool else None,
                raw_pool_override=bound_raw_pool,
            )
            routes = link._bound_routes or (live_route,)
            commit_route = await _route_commit(route_request, link, expected_pool, routes, product)
            if commit_route is None:
                return _route_outage((expected_pool,), routes)
            return ChoiceReleasePlan(
                action="admit",
                marker=marker,
                next_slot_value=f"releasing@{host}@{record.get('pool')}@{now}",
                payload_labels=_payload_labels(
                    {
                        **record,
                        **link.model_dump(mode="json", by_alias=True, exclude_none=True),
                        **receipt,
                        "poolRoute": route,
                        "outcome": "pick",
                        "reason": "Queued session admitted",
                    }
                ),
                owner=owner,
                work_type=work.id,
                pool=record.get("pool") if isinstance(record.get("pool"), str) else expected_pool,
                affected_pools=(expected_pool,),
                affected_routes=routes,
                drain_swap=drain_swap(route_request, link, expected_pool),
                commit_route=commit_route,
            )

        # Same-agent only (U1-B): check alternate pool/model links on the exact same agent_id.
        rebind_allowed = (
            bool(record.get("rebind_allowed"))
            and not is_user_named
            and "choice_reason" not in record.get("flags", ())
            and current.runner_id is None
        )
        same_agent_skipped: tuple[Skipped, ...] = ()
        if rebind_allowed:
            has_items = await asyncio.to_thread(_has_non_pending_items, conversations, current.id)
            has_conflict = await asyncio.to_thread(
                _pending_input_conflicts_rebind, conversations, current.id
            )
            if not has_items and not has_conflict:
                if current.agent_id is not None:
                    preview_req = replace(request, preview=True, only_agent=current.agent_id)
                    preview_req = await asyncio.to_thread(
                        with_resolved_quotas,
                        app,
                        settings,
                        preview_req,
                        floors,
                        now,
                        work_type=work.id,
                        check_recoverable_holds=True,
                    )
                    alt_plan = state.select(
                        settings,
                        work.id,
                        preview_req,
                        readings,
                        running,
                        floors,
                        now=now,
                        drain_locks=snapshot.locks,
                        settings_revision=revision,
                    )
                    alt = alt_plan.choice
                    same_agent_skipped = alt.skipped
                    if alt.outcome == "pick" and alt.link is not None:
                        alt_link = alt.link
                        if alt_link.agent_id == current.agent_id:
                            alt_product = request.products.get(alt_link.agent_id)
                            alt_route = provider_route(
                                host,
                                alt_link.agent_id,
                                alt_link.model,
                                route_pools=settings.codex_route_pools,
                                product=alt_product,
                                groups=request.provider_groups,
                                host_routes=request.host_routes,
                                harness=request.harnesses.get(alt_link.agent_id),
                                host_capabilities=request.host_capabilities,
                            )
                            alt_pool = alt.pool or pool_of(
                                settings, alt_link, alt_product, request.provider_groups
                            )
                            alt_routes = alt_link._bound_routes or (alt_route,)
                            affected_pools = tuple(dict.fromkeys((expected_pool, alt_pool)))
                            commit_route = await _route_commit(
                                preview_req, alt_link, alt_pool, alt_routes, alt_product
                            )
                            if commit_route is None:
                                return _route_outage(affected_pools, alt_routes)
                            alt_receipt = await asyncio.to_thread(
                                limit_receipt,
                                app,
                                settings,
                                revision,
                                alt_link,
                                preview_req,
                                running,
                                now,
                                pool_override=alt.pool,
                                raw_pool_override=alt.raw_pool,
                            )
                            rebound_from = {
                                "agent": current.agent_id,
                                "model": record.get("model"),
                                "pool": record.get("pool"),
                                "at": now,
                            }
                            updated_record = {
                                **record,
                                **alt_link.model_dump(
                                    mode="json", by_alias=True, exclude_none=True
                                ),
                                **alt_receipt,
                                "pool": alt.pool,
                                "poolRoute": alt_route,
                                "outcome": "pick",
                                "reason": "Queued session switched within same agent",
                                "rebound_from": rebound_from,
                            }
                            if alt.raw_pool is not None and alt.raw_pool != alt.pool:
                                updated_record["rawPool"] = alt.raw_pool
                            else:
                                updated_record.pop("rawPool", None)
                            keep_effort = bool(record.get("has_explicit_effort"))
                            return ChoiceReleasePlan(
                                action="admit",
                                marker=marker,
                                next_slot_value=f"releasing@{host}@{alt.pool}@{now}",
                                payload_labels=_payload_labels(updated_record),
                                owner=owner,
                                work_type=work.id,
                                update_model_override=alt_link.model,
                                update_reasoning_effort=(
                                    _UNSET_REBIND if keep_effort else alt_link.effort
                                ),
                                rebound_from=rebound_from,
                                pool=alt.pool,
                                affected_pools=affected_pools,
                                affected_routes=alt_routes,
                                drain_swap=drain_swap(preview_req, alt_link, alt_pool, alt_plan),
                                commit_route=commit_route,
                            )

        _record_retry_deadline(failure, now)
        fault_skips = tuple(
            item
            for item in (failure, *same_agent_skipped)
            if item.why in QUOTA_OR_ROUTE_FAULT_WHYS
        )
        if fault_skips:
            fault_pools = tuple(
                dict.fromkeys(
                    p
                    for p in (
                        failure.pool or expected_pool,
                        *(
                            item.pool
                            for item in same_agent_skipped
                            if item.why in QUOTA_OR_ROUTE_FAULT_WHYS and item.pool
                        ),
                    )
                    if isinstance(p, str) and p
                )
            )
            clears_candidates = [
                ts
                for item in (failure, *same_agent_skipped)
                if item.why in QUOTA_OR_ROUTE_FAULT_WHYS
                for attr in ("clears_at", "until")
                if (ts := _finite_future(getattr(item, attr, None), now)) is not None
            ]
            return ChoiceReleasePlan(
                action="abort_outage",
                marker=marker,
                owner=owner,
                work_type=work.id,
                fault_reason=fault_skips[0].why,
                affected_pools=fault_pools,
                affected_routes=(route,),
                clears_at=min(clears_candidates) if clears_candidates else None,
                pool=expected_pool,
            )
        if failure.why == "busy":
            slot_expiry = await asyncio.to_thread(
                _admitted_slot_expiry, conversations, host, expected_pool, now
            )
            return ChoiceReleasePlan(
                action="wait",
                marker=marker,
                owner=owner,
                work_type=work.id,
                retry_at=slot_expiry,
                pool=expected_pool,
            )
        if failure.why == "paused":
            return ChoiceReleasePlan(
                action="wait",
                marker=marker,
                owner=owner,
                work_type=work.id,
                pool=expected_pool,
            )
        return ChoiceReleasePlan(
            action="abort_denied",
            marker=marker,
            owner=owner,
            work_type=work.id,
            fault_reason=failure.why,
            pool=expected_pool,
        )


async def release_choice(app: Any, session: Conversation, host: str) -> bool:
    """Backward-compatible boolean wrapper applying ``plan_release_choice`` atomically."""
    from omnigent.server.session_collab import collab_owner_for

    store = app.state.conversation_store
    owner = await asyncio.to_thread(collab_owner_for, session, store, app.state.permission_store)
    async with app.state.child_cap_locks.hold(f"owner:{owner}"):
        return await _apply_release_choice(app, session, host, owner)


async def _apply_release_choice(app: Any, session: Conversation, host: str, owner: str) -> bool:
    plan = await plan_release_choice(app, session, host, locked_owner=owner)
    if plan.action != "admit":
        return False
    if plan.next_slot_value is None:
        return True
    result = await commit_release_reservation(
        app.state.conversation_store,
        session.id,
        expected={SLOT_LABEL: plan.marker},
        upserts={SLOT_LABEL: plan.next_slot_value, **plan.payload_labels},
        plan=plan,
    )
    return result == "admitted"


def _start_exclusions(
    state: ChoiceState,
    owner: str,
    pools: Iterable[str],
    groups: ProviderGroups,
    admitted_pool: str | None,
    admitted_at: float | None = None,
    prior: Mapping[str, float] | None = None,
) -> set[str]:
    """Start a first cooldown only at admission, preserving active aliases and refusals."""
    excluded = {canonical_pool(pool, groups) for pool in pools if pool}
    if admitted_pool:
        excluded.discard(canonical_pool(admitted_pool, groups))
    now = time.time()
    deadline = (now if admitted_at is None else admitted_at) + POOL_COOLDOWN_SECONDS
    active = {canonical_pool(pool, groups) for pool in state.cooldowns_for(owner, now)}
    if prior and admitted_at is not None:
        active.update(
            canonical_pool(pool, groups) for pool, until in prior.items() if until > admitted_at
        )
    if deadline > now:
        for pool in excluded - active:
            state.non_router_cooldowns[owner, pool] = deadline
            state.cooldowns[owner, pool] = deadline
    return excluded


async def admit_held_choice(
    app: Any,
    session: Conversation,
    host: str,
    owner: str,
    admitted_at: float,
    plan: ChoiceReleasePlan | None,
    prior: Mapping[str, float] | None = None,
) -> None:
    """Commit exclusions and refresh the drain while the release holds the owner lock."""

    record = choice_record(session)
    if not isinstance(record, dict):
        return
    pool = record.get("pool")
    route = record.get("poolRoute")
    work_type = record.get("work_type")
    agent_id = record.get("agent")
    if not (
        isinstance(pool, str)
        and pool
        and isinstance(route, str)
        and route
        and isinstance(work_type, str)
        and work_type
        and isinstance(agent_id, str)
        and agent_id
    ):
        return
    prefs = getattr(app.state, "user_preferences_store", None)
    if prefs is None:
        return
    try:
        settings, snapshot = await asyncio.to_thread(choice_settings_snapshot, app, owner)
    except HTTPException:
        return
    excludes = record.get("exclude")
    if not snapshot.locks and not excludes:
        return
    groups = await asyncio.to_thread(read_provider_groups, prefs, owner)
    drops = {}
    flags = record.get("flags") or ()
    if (
        record.get("choice_source") == "session_choice"
        and isinstance(excludes, list)
        and excludes
        and isinstance(flags, (list, tuple))
        and "user_named" not in flags
        and "choice_reason" not in flags
        and active_on(settings, host)
    ):
        excluded = _start_exclusions(
            state_for(app),
            owner,
            (p for p in excludes if isinstance(p, str)),
            groups,
            pool,
            admitted_at,
            prior,
        )
        if record.get("pin") is None:
            drops = {
                lock.key: lock
                for lock in snapshot.locks.values()
                if canonical_pool(lock.pool, groups) in excluded
            }
    admitted_slot = session.labels.get(SLOT_LABEL, "").startswith("admitted@")
    tiers = settings.hosts.get(host, {}).get(work_type, ())
    saved_model = record.get("model") if isinstance(record.get("model"), str) else None
    swap = plan.drain_swap if plan and admitted_slot else None
    if drops and admitted_slot and not (plan and plan.rebound_from):
        # Receipts do not identify a weighted row. Never infer one by replaying
        # a tied selection with a different set of credits.
        plausible = {
            (host, work_type, tier_index, position)
            for tier_index, tier in enumerate(tiers)
            for position, row in enumerate(tier)
            if any(
                item.agent_id == agent_id
                and (
                    not item.model
                    or not saved_model
                    or canonical_model(item.model, groups) == canonical_model(saved_model, groups)
                )
                for item in row.links
            )
        }
        if len(plausible) > 1:
            for key in plausible:
                drops.pop(key, None)
            swap = None
    if swap is not None:
        old, replacement = swap
        # The admission was planned against a particular lock and policy.
        # A concurrent settings change must not turn a failed swap into a delete.
        if drops.pop(old.key, None) == old and replacement.settings_revision == snapshot.revision:
            await _persist_admitted_drain(
                app,
                owner,
                snapshot,
                replacement.model_copy(update={"since": admitted_at}),
                replacing=old,
            )
    canon_pool = canonical_pool(pool, groups)
    scoped = (
        lock
        for lock in snapshot.locks.values()
        if admitted_slot and lock.host_id == host and lock.work_type == work_type
    )
    for key, existing in revalidate_drain_locks(settings, scoped, snapshot.revision).items():
        if swap is not None and key == swap[0].key:
            continue
        row = tiers[key[2]][key[3]]
        slot = drain_position(row, existing.saved_link)
        if slot is None:
            continue
        slot_link = row.links[slot]
        if slot_link.agent_id != agent_id:
            continue
        if (
            slot_link.model is not None
            and saved_model is not None
            and canonical_model(slot_link.model, groups) != canonical_model(saved_model, groups)
        ):
            continue
        if existing.pool == canon_pool and existing.route == route:
            continue
        proposed = existing.model_copy(update={"pool": canon_pool, "route": route})
        updated = revalidate_drain_locks(settings, (proposed,), snapshot.revision).get(key)
        if updated is not None:
            # Replace the old binding in one transaction, even if its pool was excluded.
            drops.pop(key, None)
            await _persist_admitted_drain(app, owner, snapshot, updated, replacing=existing)
    if drops and not await _close_drain_locks(app, owner, drops=tuple(drops.values())):
        _logger.warning("Could not close excluded drain locks for %s", owner)


def _finite_future(value: Any, now: float) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > now
    ):
        return float(value)
    return None


def release_choice_retry_at(
    app: Any,
    session: Conversation,
    host: str,
    *,
    now: float | None = None,
) -> float | None:
    """Return the latest active time-bounded blocker expiry for a held ``SLOT_LABEL`` row."""
    from omnigent.server.session_collab import collab_owner_for

    check_now = time.time() if now is None else now
    marker = session.labels.get(SLOT_LABEL, "")
    if not marker.startswith(("queued@", "releasing@")):
        return None
    candidates: list[float] = []
    if marker.startswith("releasing@"):
        with_ts = marker.rsplit("@", 1)[-1]
        try:
            released_at = float(with_ts)
        except ValueError:
            released_at = 0.0
        if (backoff_until := _finite_future(released_at + 120, check_now)) is not None:
            candidates.append(backoff_until)
    record = choice_record(session)
    if record is None:
        return max(candidates) if candidates else None
    reason = str(record.get("reason") or "")
    if not (reason == "busy" or reason.startswith("busy.")):
        if (record_clears := _finite_future(record.get("clears_at"), check_now)) is not None:
            candidates.append(record_clears)
    state = peek_state_for(app)
    pool = record.get("pool")
    if state is None or not isinstance(pool, str) or not pool:
        return max(candidates) if candidates else None
    conversations = getattr(app.state, "conversation_store", None)
    if conversations is None:
        return max(candidates) if candidates else None
    owner = collab_owner_for(session, conversations, getattr(app.state, "permission_store", None))
    groups = read_provider_groups(getattr(app.state, "user_preferences_store", None), owner)
    canon_pool = canonical_pool(pool, groups)
    for cooldown_pool, until in state.cooldowns_for(
        owner, check_now, host=host, groups=groups
    ).items():
        if canonical_pool(cooldown_pool, groups) == canon_pool:
            if (ts := _finite_future(until, check_now)) is not None:
                candidates.append(ts)
    for (user, exhausted_pool), until in list(state.exhausted.items()):
        if user == owner and canonical_pool(exhausted_pool, groups) == canon_pool:
            if (ts := _finite_future(until, check_now)) is not None:
                candidates.append(ts)
    refusal = state.active_router_refusals(owner, check_now, host=host, groups=groups).get(
        canon_pool
    )
    if refusal is not None and (ts := _finite_future(refusal.clears_at, check_now)) is not None:
        candidates.append(ts)
    for observation in state.pool_admission.active(owner, check_now, host=host):
        if (
            observation.admission == "unavailable"
            and canonical_pool(observation.pool, groups) == canon_pool
        ):
            if (ts := _finite_future(observation.valid_until.timestamp(), check_now)) is not None:
                candidates.append(ts)
    route = record.get("poolRoute")
    if isinstance(route, str) and (hold := state.route_holds.get(owner, route)) is not None:
        if hold.blocks(check_now):
            if not (
                hold.state == "limited"
                and hold.code == "provider_quota_reached"
                and (
                    _session_router_group_quota_bypass_deadline(
                        app,
                        session,
                        host,
                        owner,
                        route,
                        check_now,
                        state,
                        pool_hint=pool,
                    )
                    is not None
                )
            ):
                if (ts := _finite_future(hold.until or hold.probe_after, check_now)) is not None:
                    candidates.append(ts)
    return max(candidates) if candidates else None
