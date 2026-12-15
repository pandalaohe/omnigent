"""Bounded delta Organizer, saved-Agent model borrowing, and independent digest worker."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.errors import OmnigentError
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.llms import Client
from omnigent.llms.routing import PROVIDER_CONFIGS, parse_model_string
from omnigent.llms.summarize import extract_summary_text
from omnigent.server.library_agent_launch import (
    library_agent_lead_harness,
    library_agent_owner_id,
    load_library_agent_bundle,
)
from omnigent.server.model_connections import (
    ConnectionUnavailable,
    resolve_connection,
    resolve_reference,
)
from omnigent.server.task_board.models import ReportError
from omnigent.server.task_board.settings import (
    TaskBoardOrganizerSettings,
    effective_organizer_cadence,
    effective_organizer_cadence_seconds,
    effective_organizer_injections,
    effective_organizer_prompt,
    read_user_organizer_settings,
)
from omnigent.stores.task_board_store import TaskBoardStore

_logger = logging.getLogger(__name__)

_ORGANIZER_OUTPUT_SCHEMA = (
    'Return strict JSON with keys: {"ask_summaries": [{"ask_id": "...", "summary": "..."}], '
    '"suggestions": [{"target_ask_id": "..." | null, "candidate_title": "..." | null, '
    '"item_refs": [{"source_id": "...", "uid": "..."}], "reason": "...", "confidence": 0.0}], '
    '"project_summary": "..." | null}. '
    "Only use provided ask_ids, source_ids, and uids. Use target_ask_id=null with candidate_title "
    "and >=2 item_refs when grouping unlinked tasks into a tentative new Ask."
)


class OrganizerItemRef(BaseModel):
    """Reference to one board task item within Organizer structured output."""

    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=64)
    uid: str = Field(min_length=1, max_length=255)


class OrganizerAskSummary(BaseModel):
    """One concise summary update tied to an Ask."""

    model_config = ConfigDict(extra="forbid")
    ask_id: str = Field(min_length=1, max_length=128)
    summary: str = Field(min_length=1, max_length=600)


class OrganizerSuggestion(BaseModel):
    """Suggested mapping onto an existing Ask or tentative new group of unlinked items."""

    model_config = ConfigDict(extra="forbid")
    target_ask_id: str | None = Field(default=None, max_length=128)
    candidate_title: str | None = Field(default=None, max_length=500)
    item_refs: list[OrganizerItemRef] = Field(min_length=1, max_length=30)
    reason: str | None = Field(default=None, max_length=255)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class OrganizerBatchOutput(BaseModel):
    """Validated JSON structure emitted by one toolless Organizer run."""

    model_config = ConfigDict(extra="forbid")
    ask_summaries: list[OrganizerAskSummary]
    suggestions: list[OrganizerSuggestion]
    project_summary: str | None = Field(default=None, max_length=500)


@dataclass(frozen=True, slots=True)
class ResolvedOrganizerTarget:
    """Model routing and persona resolved for a toolless Responses API call."""

    model: str
    connection_params: dict[str, str] | None
    persona_header: str
    agent_id: str | None = None
    harness: str | None = None


_API_ORGANIZER_HARNESSES = frozenset({"omnigent", "open-responses", "openai-agents"})


def _is_api_organizer_harness(harness: str | None) -> bool:
    """Return True only when the Library Agent uses an in-process API runner."""
    if harness is None or not harness.strip():
        return True
    canonical = canonicalize_harness(harness.strip()) or harness.strip()
    if is_native_harness(canonical):
        return False
    return canonical in _API_ORGANIZER_HARNESSES


def list_organizer_agent_options(
    custom_agents_store: Any | None,
    owner: str,
) -> list[dict[str, Any]]:
    """List selectable Organizer options: built-in default plus saved Library Agents."""
    options: list[dict[str, Any]] = [
        {
            "mode": "builtin",
            "agent_id": "",
            "name": "内置默认整理器",
            "harness": None,
            "model": None,
            "supported": True,
            "disabled_reason": None,
        }
    ]
    if custom_agents_store is None:
        return options
    rows = custom_agents_store.list(library_agent_owner_id(owner), 200, 0)
    for row in rows:
        raw_harness = row.get("harness")
        canonical = canonicalize_harness(raw_harness) if isinstance(raw_harness, str) else None
        supported = _is_api_organizer_harness(canonical)
        disabled_reason = "本地命令行 Agent 不支持无工具后台整理调用" if not supported else None
        options.append(
            {
                "mode": "custom",
                "agent_id": str(row.get("id") or ""),
                "name": str(row.get("name") or row.get("id") or ""),
                "harness": canonical,
                "model": row.get("model"),
                "supported": supported,
                "disabled_reason": disabled_reason,
            }
        )
    return options


def _resolve_server_llm_model(raw_model: str) -> tuple[str, dict[str, str] | None]:
    from omnigent.runtime import get_caps
    from omnigent.runtime.policies.builder import _resolve_server_llm_connection

    caps = get_caps()
    if caps.llm is None:
        raise ReportError("model_unavailable", "model", "Server LLM is not configured", status=422)
    server_provider = parse_model_string(caps.llm.model).provider
    candidate = raw_model.strip() or caps.llm.model
    routed = (
        candidate
        if candidate.split("/", 1)[0] in PROVIDER_CONFIGS
        else f"{server_provider}/{candidate}"
    )
    if parse_model_string(routed).provider != server_provider:
        raise ReportError(
            "model_unavailable",
            "model",
            "Organizer model provider does not match configured server LLM",
            status=422,
        )
    conn = (
        caps.policy_llm_connection_factory()
        if caps.policy_llm_connection_factory is not None
        else _resolve_server_llm_connection(caps.llm)
    )
    return routed, conn


def _resolve_connection_model(
    connection_name: str,
    row_key: str,
    raw_model: str,
) -> tuple[str, dict[str, str] | None]:
    conn_name = (connection_name or "server-llm").strip() or "server-llm"
    if conn_name == "server-llm":
        if row_key or raw_model.strip():
            _, resolved_model, missing = resolve_reference(
                "server-llm", row_key, raw_model.strip()
            )
            target_model = resolved_model if not missing else raw_model.strip()
            if missing and not target_model:
                raise ReportError(
                    "model_unavailable",
                    "model",
                    "Organizer model reference is unavailable",
                    status=422,
                )
            return _resolve_server_llm_model(target_model)
        return _resolve_server_llm_model("")

    _, resolved_model, missing = resolve_reference(conn_name, row_key, raw_model.strip())
    if missing or not resolved_model:
        raise ReportError(
            "model_unavailable",
            "model",
            "Organizer model reference is unavailable",
            status=422,
        )
    try:
        conn = resolve_connection(conn_name)
    except ConnectionUnavailable as exc:
        raise ReportError("model_unavailable", "connection", str(exc), status=422) from None
    provider = "openai" if conn.wire_api == "responses" else "openai-compatible"
    routed = (
        resolved_model
        if resolved_model.split("/", 1)[0] in PROVIDER_CONFIGS
        else f"{provider}/{resolved_model}"
    )
    return routed, {"base_url": conn.base_url, "api_key": conn.api_key}


async def resolve_organizer_target(
    settings: TaskBoardOrganizerSettings,
    *,
    owner: str,
    custom_agents_store: Any | None = None,
    artifact_store: Any | None = None,
    preferences_store: Any | None = None,
    catalog_store: Any | None = None,
) -> ResolvedOrganizerTarget:
    """Resolve model connection and persona header for built-in or saved-Agent mode."""
    if settings.mode != "custom" or not settings.agent_id.strip():
        model, conn = await asyncio.to_thread(
            _resolve_connection_model, settings.connection, settings.model_row, settings.model
        )
        return ResolvedOrganizerTarget(
            model=model,
            connection_params=conn,
            persona_header="",
        )

    agent_id = settings.agent_id.strip()
    if custom_agents_store is None or artifact_store is None:
        raise ReportError(
            "model_unavailable",
            "agent_id",
            "Saved agent library is unavailable",
            status=422,
        )
    try:
        spec, _bundle = await load_library_agent_bundle(
            custom_agents_store=custom_agents_store,
            artifact_store=artifact_store,
            owner=owner,
            agent_id=agent_id,
        )
    except OmnigentError as exc:
        raise ReportError("model_unavailable", "agent_id", str(exc), status=422) from None

    harness = library_agent_lead_harness(spec)
    if not _is_api_organizer_harness(harness):
        raise ReportError(
            "model_unavailable",
            "agent_id",
            "Local CLI agent cannot run toolless organizer calls",
            status=422,
        )

    candidate_model = (spec.executor.model or settings.model or "").strip()
    if candidate_model and (preferences_store is not None or catalog_store is not None):
        from omnigent.server.model_resolution import resolution_context

        ctx = await resolution_context(
            host=None,
            owner=library_agent_owner_id(owner),
            preferences=preferences_store,
            catalogs=catalog_store,
            load_controls=False,
        )
        candidate_model = ctx.resolve(harness, candidate_model, "task_board_organizer").model

    model, conn = await asyncio.to_thread(
        _resolve_connection_model, settings.connection, settings.model_row, candidate_model
    )
    persona_raw = (spec.instructions or "").strip()
    return ResolvedOrganizerTarget(
        model=model,
        connection_params=conn,
        persona_header=persona_raw[:800],
        agent_id=agent_id,
        harness=harness,
    )


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    lines = cleaned.splitlines()
    if len(lines) >= 3 and lines[0].strip() in {"```", "```json"} and lines[-1].strip() == "```":
        inner = "\n".join(lines[1:-1]).strip()
        if inner.startswith("{") and inner.endswith("}"):
            return inner
    return cleaned


def _build_organizer_instructions(
    settings: TaskBoardOrganizerSettings, target: ResolvedOrganizerTarget
) -> str:
    sections: list[str] = []
    if target.persona_header:
        sections.append(f"Agent Persona:\n{target.persona_header}")
    sections.append(effective_organizer_prompt(settings))
    sections.append(f"Injections:\n{effective_organizer_injections(settings)}")
    sections.append(_ORGANIZER_OUTPUT_SCHEMA)
    return "\n\n".join(sections)


def _partition_suggestions(
    output: OrganizerBatchOutput,
    *,
    allowed_ask_ids: Collection[str],
    allowed_items: Collection[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    candidate_links: list[dict[str, Any]] = []
    candidate_groups: list[dict[str, Any]] = []
    for sug in output.suggestions:
        valid_refs = [ref for ref in sug.item_refs if (ref.source_id, ref.uid) in allowed_items]
        if not valid_refs:
            continue
        if sug.target_ask_id:
            if sug.target_ask_id not in allowed_ask_ids or sug.target_ask_id.startswith("cand_"):
                continue
            for ref in valid_refs:
                candidate_links.append(
                    {
                        "ask_id": sug.target_ask_id,
                        "source_id": ref.source_id,
                        "uid": ref.uid,
                        "reason": sug.reason,
                        "confidence": sug.confidence,
                    }
                )
        elif sug.candidate_title and sug.candidate_title.strip() and len(valid_refs) >= 2:
            candidate_groups.append(
                {
                    "title": sug.candidate_title.strip(),
                    "reason": sug.reason,
                    "confidence": sug.confidence,
                    "items": [{"source_id": ref.source_id, "uid": ref.uid} for ref in valid_refs],
                }
            )
    return candidate_links, candidate_groups


async def run_organizer_batch(
    *,
    store: TaskBoardStore,
    workspace_id: int,
    owner: str,
    project: str,
    settings: TaskBoardOrganizerSettings,
    dry_run: bool = False,
    force: bool = False,
    now: float | None = None,
    custom_agents_store: Any | None = None,
    artifact_store: Any | None = None,
    preferences_store: Any | None = None,
    catalog_store: Any | None = None,
    llm_client: Any | None = None,
) -> dict[str, Any]:
    """Execute one bounded, toolless Organizer batch for ``(owner, project)``."""

    def _cur_ts() -> float:
        return float(now) if now is not None else time.time()

    with workspace_scope(workspace_id):
        claim_ts = _cur_ts()
        claim_dt = datetime.fromtimestamp(claim_ts, tz=UTC)
        lease: dict[str, Any] | None = None
        if not dry_run:
            lease = await asyncio.to_thread(
                store.claim_organizer_lease,
                owner,
                project,
                lease_seconds=max(90.0, float(settings.timeout_seconds) + 30.0),
                force=force,
                now=claim_dt,
            )
            if lease is None:
                return {
                    "ran": False,
                    "dry_run": False,
                    "skipped_reason": "clean_or_leased",
                    "llm_calls": 0,
                }

        committed = False
        try:
            inputs = await asyncio.to_thread(
                store.read_organizer_inputs,
                owner,
                project,
                max_asks=20,
                max_items=30,
                backfill_days=settings.backfill_days,
                ignore_item_cursor=False,
                now=claim_dt,
            )
            if dry_run and not inputs["dirty_asks"] and not inputs["unlinked_items"]:
                inputs = await asyncio.to_thread(
                    store.read_organizer_inputs,
                    owner,
                    project,
                    max_asks=20,
                    max_items=30,
                    backfill_days=settings.backfill_days,
                    ignore_item_cursor=True,
                    now=claim_dt,
                )
            dirty_asks = inputs["dirty_asks"]
            unlinked_items = inputs["unlinked_items"]
            context_asks = inputs["context_asks"]
            remaining_backlog = int(inputs["remaining_backlog"])
            next_item_cursor = None if dry_run else inputs.get("next_item_cursor")

            if not dirty_asks and not unlinked_items and not (force and context_asks):
                if dry_run:
                    return {
                        "ran": False,
                        "dry_run": True,
                        "skipped_reason": "no_changes",
                        "llm_calls": 0,
                        "proposed": {
                            "ask_summaries": [],
                            "candidate_links": [],
                            "candidate_groups": [],
                            "project_summary": None,
                        },
                        "remaining_backlog": remaining_backlog,
                    }
                assert lease is not None
                done_ts = _cur_ts()
                done_dt = datetime.fromtimestamp(done_ts, tz=UTC)
                cadence_s = effective_organizer_cadence_seconds(settings, project)
                next_due = (done_ts + cadence_s) if cadence_s is not None else None
                res = await asyncio.to_thread(
                    store.commit_organizer_result,
                    owner,
                    project,
                    lease_id=str(lease["lease_id"]),
                    base_dirty_rev=int(lease["base_dirty_rev"]),
                    next_due_at=next_due,
                    remaining_backlog=0,
                    item_cursor=next_item_cursor,
                    now=done_dt,
                )
                committed = True
                return {
                    "ran": False,
                    "dry_run": False,
                    "skipped_reason": "no_changes",
                    "llm_calls": 0,
                    **res,
                }

            target = await resolve_organizer_target(
                settings,
                owner=owner,
                custom_agents_store=custom_agents_store,
                artifact_store=artifact_store,
                preferences_store=preferences_store,
                catalog_store=catalog_store,
            )

            expected_revs = {
                str(ask["ask_id"]): int(ask["evidence_rev"])
                for ask in (*dirty_asks, *context_asks)
            }
            allowed_items = {(str(item["source_id"]), str(item["uid"])) for item in unlinked_items}
            payload_input = {
                "project_key": inputs["project_key"],
                "project_name": inputs["project_name"],
                "dirty_asks": dirty_asks,
                "existing_asks": context_asks,
                "unlinked_items": unlinked_items,
                "rejected_links": inputs["rejected_links"],
                "previous_project_summary": inputs["last_summary"],
            }
            response = await (llm_client or Client()).responses.create(
                model=target.model,
                instructions=_build_organizer_instructions(settings, target),
                input=[
                    {
                        "role": "user",
                        "content": json.dumps(payload_input, ensure_ascii=False),
                    }
                ],
                tools=[],
                connection_params=target.connection_params,
                timeout=int(settings.timeout_seconds),
                max_output_tokens=2048,
            )
            if getattr(response, "status", None) != "completed":
                raise RuntimeError("Organizer model response did not complete")
            extracted = extract_summary_text(response) if hasattr(response, "output") else ""
            fallback_text = getattr(response, "output_text", None)
            if not extracted and isinstance(fallback_text, str):
                extracted = fallback_text
            raw_output = _strip_json_fences(extracted)
            try:
                parsed = OrganizerBatchOutput.model_validate_json(raw_output)
            except ValidationError as exc:
                raise ValueError("Invalid JSON emitted by organizer model") from exc

            summary_updates = [
                {
                    "ask_id": item.ask_id,
                    "summary_text": item.summary,
                    "expected_evidence_rev": expected_revs.get(item.ask_id),
                }
                for item in parsed.ask_summaries
                if item.ask_id in expected_revs
            ]
            candidate_links, candidate_groups = _partition_suggestions(
                parsed,
                allowed_ask_ids=expected_revs,
                allowed_items=allowed_items,
            )

            if dry_run:
                return {
                    "ran": True,
                    "dry_run": True,
                    "llm_calls": 1,
                    "model": target.model,
                    "proposed": {
                        "ask_summaries": summary_updates,
                        "candidate_links": candidate_links,
                        "candidate_groups": candidate_groups,
                        "project_summary": parsed.project_summary,
                    },
                    "remaining_backlog": remaining_backlog,
                }

            assert lease is not None
            commit_ts = _cur_ts()
            commit_dt = datetime.fromtimestamp(commit_ts, tz=UTC)
            cadence_s = effective_organizer_cadence_seconds(settings, project)
            next_due = (commit_ts + cadence_s) if cadence_s is not None else None
            commit_res = await asyncio.to_thread(
                store.commit_organizer_result,
                owner,
                project,
                lease_id=str(lease["lease_id"]),
                base_dirty_rev=int(lease["base_dirty_rev"]),
                next_due_at=next_due,
                summary_updates=summary_updates,
                candidate_links=candidate_links,
                candidate_groups=candidate_groups,
                project_summary=parsed.project_summary,
                remaining_backlog=remaining_backlog,
                item_cursor=next_item_cursor,
                now=commit_dt,
            )
            committed = True
            return {
                "ran": True,
                "dry_run": False,
                "llm_calls": 1,
                "model": target.model,
                **commit_res,
            }
        except Exception as exc:
            if not dry_run and lease is not None and not committed:
                err_ts = _cur_ts()
                err_dt = datetime.fromtimestamp(err_ts, tz=UTC)
                if isinstance(exc, asyncio.CancelledError):
                    with suppress(Exception):
                        await asyncio.to_thread(
                            store.release_organizer_lease,
                            owner,
                            project,
                            lease_id=str(lease["lease_id"]),
                            now=err_dt,
                        )
                    raise
                with suppress(Exception):
                    await asyncio.to_thread(
                        store.commit_organizer_result,
                        owner,
                        project,
                        lease_id=str(lease["lease_id"]),
                        base_dirty_rev=int(lease["base_dirty_rev"]),
                        next_due_at=err_ts + 300.0,
                        error=str(exc) or exc.__class__.__name__,
                        now=err_dt,
                    )
                    committed = True
            raise
        finally:
            if not dry_run and lease is not None and not committed:
                fin_dt = datetime.fromtimestamp(_cur_ts(), tz=UTC)
                with workspace_scope(workspace_id), suppress(Exception):
                    store.release_organizer_lease(
                        owner,
                        project,
                        lease_id=str(lease["lease_id"]),
                        now=fin_dt,
                    )


class TaskBoardDigestWorker:
    """Independent 60s expiry sweep and bounded async Organizer dispatcher."""

    def __init__(
        self,
        store: TaskBoardStore,
        *,
        sweep_interval_seconds: float = 60.0,
        max_concurrent_batches: int = 2,
        llm_client: Any | None = None,
    ) -> None:
        self._store = store
        self._interval = max(1.0, float(sweep_interval_seconds))
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrent_batches)))
        self._llm_client = llm_client
        self._app: FastAPI | None = None
        self._stop = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._inflight: dict[tuple[int, str, str], asyncio.Task[Any]] = {}

    async def start(self, app: FastAPI) -> None:
        self._app = app
        self._stop.clear()
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(
                self._run_loop(), name="task-board-digest-worker"
            )

    async def shutdown(self) -> None:
        self._stop.set()
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._loop_task
        self._loop_task = None
        tasks = list(self._inflight.values())
        self._inflight.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("TaskBoardDigestWorker sweep failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                continue

    def _state_attr(self, name: str) -> Any:
        if self._app is None:
            return None
        return getattr(self._app.state, name, None)

    async def _run_job(
        self,
        *,
        workspace_id: int,
        owner: str,
        project_key: str,
        settings: TaskBoardOrganizerSettings,
        now_ts_val: float | None,
    ) -> Any:
        key = (workspace_id, owner, project_key)
        try:
            async with self._semaphore:
                return await run_organizer_batch(
                    store=self._store,
                    workspace_id=workspace_id,
                    owner=owner,
                    project=project_key,
                    settings=settings,
                    dry_run=False,
                    force=False,
                    now=now_ts_val,
                    custom_agents_store=self._state_attr("custom_agents_store"),
                    artifact_store=self._state_attr("artifact_store"),
                    preferences_store=self._state_attr("user_preferences_store"),
                    catalog_store=self._state_attr("host_model_catalog_cache_store"),
                    llm_client=self._llm_client,
                )
        finally:
            self._inflight.pop(key, None)

    async def sweep_once(
        self,
        *,
        now: float | None = None,
        wait_for_dispatched: bool = False,
    ) -> dict[str, Any]:
        """Run one synchronous expiry sweep across workspaces and launch due Organizer batches."""
        explicit_now = float(now) if now is not None else None
        as_of = explicit_now if explicit_now is not None else time.time()
        dt = datetime.fromtimestamp(as_of, tz=UTC)
        workspaces = await asyncio.to_thread(self._store.list_organizer_workspaces)
        if DEFAULT_WORKSPACE_ID not in workspaces:
            workspaces.append(DEFAULT_WORKSPACE_ID)

        total_settled = 0
        dispatched: list[asyncio.Task[Any]] = []
        prefs_store = self._state_attr("user_preferences_store")
        max_dispatch = 20

        for ws_id in workspaces:
            with workspace_scope(ws_id):
                settled = await asyncio.to_thread(
                    self._store.settle_expired_offers_for_workspace,
                    now=dt,
                )
                total_settled += settled
                seen_pairs: set[tuple[str, str]] = set()
                for _page in range(5):
                    if len(dispatched) >= max_dispatch:
                        break
                    due = await asyncio.to_thread(
                        self._store.list_due_organizer_queues,
                        now=dt,
                        limit=max_dispatch,
                        exclude=seen_pairs,
                    )
                    if not due:
                        break
                    skipped_any = False
                    for owner, project_key in due:
                        seen_pairs.add((owner, project_key))
                        key = (ws_id, owner, project_key)
                        existing = self._inflight.get(key)
                        if existing is not None and not existing.done():
                            continue
                        settings = await asyncio.to_thread(
                            read_user_organizer_settings, prefs_store, owner
                        )
                        if effective_organizer_cadence(settings, project_key) in {"manual", "off"}:
                            skipped_any = True
                            with suppress(Exception):
                                await asyncio.to_thread(
                                    self._store.disable_organizer_queue,
                                    owner,
                                    project_key,
                                    now=dt,
                                )
                            continue
                        task = asyncio.create_task(
                            self._run_job(
                                workspace_id=ws_id,
                                owner=owner,
                                project_key=project_key,
                                settings=settings,
                                now_ts_val=explicit_now,
                            ),
                            name=f"task-digest-org-{ws_id}-{project_key[:24]}",
                        )
                        self._inflight[key] = task
                        dispatched.append(task)
                        if len(dispatched) >= max_dispatch:
                            break
                    if not skipped_any:
                        break

        results: Sequence[Any] = ()
        if wait_for_dispatched and dispatched:
            results = await asyncio.gather(*dispatched, return_exceptions=True)

        return {
            "workspaces": workspaces,
            "expired_settled": total_settled,
            "dispatched": len(dispatched),
            "results": list(results),
        }
