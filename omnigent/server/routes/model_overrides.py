"""Preview and clear saved models in the authenticated owner's projects."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from omnigent.calling_defaults import (
    _catalog_efforts,
    default_agent_for_host_or_legacy,
    resolve_calling,
)
from omnigent.db.db_models import (
    InvalidUuidError,
    SqlHostModelCatalogCache,
    SqlPreference,
    current_workspace_id,
)
from omnigent.db.utils import now_epoch
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.models.model_reference import ALIASES_NAMESPACE, alias_pairs, provider_groups
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.model_resolution import (
    ResolutionContext,
    read_provider_groups,
    resolve_catalog_model,
    usable_catalog,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.account_calling_defaults import account_table
from omnigent.server.user_preferences_store import _ENVELOPE_VERSION_KEY, _read_settings
from omnigent.stores.host_model_catalog_cache_store import _to_record
from omnigent.stores.project_store import project_config_revision


class ModelOverrideTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    project_id: str
    host_id: str | None = None
    harness: str | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> ModelOverrideTarget:
        if (self.host_id is None) != (self.harness is None):
            raise ValueError("Specify both host and harness, or neither for the legacy model")
        return self


class ModelOverrideSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: Annotated[list[ModelOverrideTarget], Field(min_length=1, max_length=200)]

    @model_validator(mode="after")
    def unique_targets(self) -> ModelOverrideSelection:
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("Duplicate override targets")
        return self


class ModelOverrideClear(ModelOverrideSelection):
    expected_revisions: dict[str, str] = Field(max_length=200)
    confirmation: dict[str, str] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_preview(self) -> ModelOverrideClear:
        ids = {target.project_id for target in self.targets}
        if ids != set(self.expected_revisions) or ids != set(self.confirmation):
            raise ValueError("Preview every selected project")
        if sum(len(text) for text in self.confirmation.values()) > 128_000:
            raise ValueError("The confirmation is too large; select fewer overrides")
        return self


class ModelOverrideReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: ModelOverrideTarget
    expected_revision: str
    model: str


def remove_model(config: dict[str, Any], target: ModelOverrideTarget) -> str | None:
    """Remove exactly the selected model leaf, leaving other settings intact."""
    if target.host_id is None:
        return config.pop("model", None)
    defaults = config.get("calling_defaults") or {}
    host = defaults.get(target.host_id) or {}
    harnesses = host.get("harnesses") or {}
    row = harnesses.get(target.harness) or {}
    saved = row.pop("model", None)
    if "harness_wide" in row:
        scoped = [field for field in row["harness_wide"] if field != "model"]
        if scoped:
            row["harness_wide"] = scoped
        else:
            row.pop("harness_wide")
    if not row:
        harnesses.pop(target.harness, None)
    if not harnesses:
        host.pop("harnesses", None)
    if not host:
        defaults.pop(target.host_id, None)
    if not defaults:
        config.pop("calling_defaults", None)
    return saved


def set_model(config: dict[str, Any], target: ModelOverrideTarget, model: str) -> None:
    if target.host_id is None:
        config["model"] = model
    else:
        host = config["calling_defaults"][target.host_id]
        host["harnesses"][target.harness]["model"] = model


def project_targets(project: Project) -> list[ModelOverrideTarget]:
    result = []
    if isinstance(project.config.get("model"), str) and project.config.get("model"):
        result.append(ModelOverrideTarget(project_id=project.id))
    defaults = project.config.get("calling_defaults")
    for host_id, host in defaults.items() if isinstance(defaults, dict) else ():
        harnesses = host.get("harnesses") if isinstance(host, dict) else None
        for harness, fields in harnesses.items() if isinstance(harnesses, dict) else ():
            if (
                isinstance(fields, dict)
                and isinstance(fields.get("model"), str)
                and fields["model"]
            ):
                result.append(
                    ModelOverrideTarget(project_id=project.id, host_id=host_id, harness=harness)
                )
    return result


@dataclass
class OverrideContext:
    master: dict[str, Any]
    hosts: dict[str, Any]
    models: dict[str, ResolutionContext]
    agent_harness: Callable[[str], str | None]
    refresh_interval: int

    def guard_dependencies(self, session: Session, owner: str, rows: list[dict]) -> None:
        """Check inherited inputs inside the project configuration transaction."""
        workspace = current_workspace_id()
        # Preference writers take this row before editing the namespace.
        session.get(SqlPreference, (workspace, owner, _ENVELOPE_VERSION_KEY), with_for_update=True)
        settings, _ = _read_settings(session, owner)
        current = settings.get("calling_defaults")
        groups = provider_groups(alias_pairs(settings.get(ALIASES_NAMESPACE, {"pairs": []})))
        controls = settings.get("agent_controls")
        if (current or {}) != self.master:
            raise OmnigentError("Inherited calling defaults changed", code=ErrorCode.CONFLICT)
        destinations = {
            (item["host_id"], item["harness"]) for row in rows for item in row["destinations"]
        }
        for host, harness in sorted(destinations):
            context = self.models.get(host)
            catalog = session.get(
                SqlHostModelCatalogCache, (workspace, host, harness), with_for_update=True
            )
            if (
                context is None
                or context.groups != groups
                or context.controls != controls
                or catalog is None
                or _to_record(catalog) != context.records.get(harness)
                or self.catalog(host, harness) is None
            ):
                raise OmnigentError("Inherited model catalog changed", code=ErrorCode.CONFLICT)

    def catalog(self, host_id: str, harness: str) -> dict[str, Any] | None:
        context = self.models.get(host_id)
        record = context.records.get(harness) if context else None
        if not record or not usable_catalog(record):
            return None
        fetched_at = record.get("fetched_at")
        if fetched_at is None or now_epoch() - fetched_at >= self.refresh_interval:
            return None
        return dict(record)

    def destinations(self, project: Project, target: ModelOverrideTarget) -> list[tuple[str, str]]:
        if target.host_id is not None and target.harness is not None:
            return [(target.host_id, target.harness)]
        agent_id = project.config.get("agent_id")
        harness = self.agent_harness(agent_id) if agent_id else None
        return [(host_id, harness) for host_id in self.hosts if harness]

    def describe(self, host_id: str, harness: str, saved: str) -> dict[str, Any]:
        record = self.catalog(host_id, harness)
        model_context = self.models.get(host_id)
        evidence = (
            resolve_catalog_model(
                saved,
                usable_catalog(record),
                model_context.groups,
                harness,
                agent_controls=model_context.controls,
            )
            if record and model_context
            else None
        )
        return {
            "host_id": host_id,
            "host_name": getattr(self.hosts.get(host_id), "name", host_id),
            "harness": harness,
            "status": "unverified"
            if evidence is None or evidence.outcome == "unverified"
            else "stale"
            if evidence.outcome == "missing"
            else "valid",
            "identity": evidence.row_id if evidence else None,
        }

    def replacements(self, destinations: list[tuple[str, str]]) -> list[str]:
        known = [(host, harness) for host, harness in destinations if self.catalog(host, harness)]
        candidates: set[str] = set()
        for host, harness in known:
            catalog = self.catalog(host, harness)
            candidates.update(usable_catalog(catalog) or ())
        return sorted(
            model
            for model in candidates
            if all(
                self.describe(host, harness, model)["status"] == "valid" for host, harness in known
            )
        )

    def resolve(
        self, config: dict[str, Any], host_id: str, harness: str, legacy_agent: str | None = None
    ):
        agent_id = default_agent_for_host_or_legacy(config, host_id)
        explicit: dict[str, Any] = {"harness_override": harness}
        if legacy_agent is not None:
            explicit["agent_id"] = legacy_agent
        elif agent_id and self.agent_harness(agent_id) != harness:
            # This preview represents a different harness from the default Agent.
            explicit["agent_id"] = None
        context = self.models.get(host_id)
        return resolve_calling(
            explicit=explicit,
            explicit_fields=set(explicit),
            project_config=config,
            master=self.master,
            host_id=host_id,
            agent_harness=self.agent_harness,
            model_resolver=context.resolve if context else None,
        )

    def preview(
        self, project: Project, target: ModelOverrideTarget, inherited: dict[str, Any]
    ) -> dict:
        saved = remove_model(deepcopy(project.config), target)
        if not isinstance(saved, str):
            raise OmnigentError("Model override changed", code=ErrorCode.CONFLICT)
        destinations = []
        legacy_agent = project.config.get("agent_id") if target.host_id is None else None
        for host_id, harness in self.destinations(project, target):
            before = self.resolve(project.config, host_id, harness, legacy_agent)
            after = self.resolve(inherited, host_id, harness, legacy_agent)
            row = self.describe(host_id, harness, saved)
            catalog = self.catalog(host_id, harness)
            fallback = after.model_resolution
            inherited_id = (
                fallback.row_id
                if catalog and fallback and fallback.outcome not in {"missing", "unverified"}
                else None
            )
            compatible = True
            if catalog and inherited_id:
                efforts = _catalog_efforts(catalog["models"], inherited_id)
                if after.effort and efforts is not None and after.effort not in efforts:
                    compatible = False
                if after.speed:
                    from omnigent.server.routes.project_settings import _available_speed

                    compatible &= after.speed in _available_speed(harness, inherited_id, catalog)
            row.update(
                inherited=after.model,
                inherited_source=after.sources["model"],
                inherited_identity=inherited_id,
                effective_before=before.model,
                comparison=(
                    "unknown"
                    if not inherited_id
                    else "equal"
                    if row["identity"] == inherited_id
                    else "different"
                ),
                clearable=bool(inherited_id and compatible),
            )
            destinations.append(row)
        return {
            "kind": "project",
            "target": target.model_dump(),
            "name": project.name,
            "saved": saved,
            "revision": project_config_revision(project.config),
            "destinations": destinations,
            "replacement_ids": self.replacements(self.destinations(project, target)),
            "clearable": bool(destinations) and all(row["clearable"] for row in destinations),
        }

    def account_rows(self) -> list[dict]:
        rows = []
        for host_id, harnesses in self.master.items():
            if not isinstance(harnesses, dict):
                continue
            for harness, fields in harnesses.items():
                if not isinstance(fields, dict):
                    continue
                saved = fields.get("model")
                if not isinstance(saved, str):
                    continue
                ids = (
                    [host_id]
                    if host_id != "*"
                    else [
                        key
                        for key in self.hosts
                        if harness in self.models[key].records
                        or (self.hosts[key].configured_harnesses or {}).get(harness) is True
                    ]
                )
                rows.append(
                    {
                        "kind": "account",
                        "target": {"host_id": host_id, "harness": harness},
                        "name": "Account defaults",
                        "saved": saved,
                        "revision": project_config_revision(self.master),
                        "destinations": [self.describe(key, harness, saved) for key in ids],
                        "replacement_ids": self.replacements([(key, harness) for key in ids]),
                        "clearable": False,
                    }
                )
        return rows


def create_model_overrides_router(
    project_store: Any,
    host_store: Any,
    catalog_store: Any,
    preferences: Any,
    agent_store: Any,
    agent_cache: Any,
    auth_provider: Any,
    refresh_interval: int,
) -> APIRouter:
    router = APIRouter()

    async def context(request: Request) -> tuple[str | None, OverrideContext]:
        user = require_user(request, auth_provider)
        owner = user or RESERVED_USER_LOCAL
        hosts = await asyncio.to_thread(host_store.list_hosts, owner)
        records = await asyncio.to_thread(catalog_store.list, [host.host_id for host in hosts])
        envelope = await asyncio.to_thread(preferences.get, owner) if preferences else None
        groups = await asyncio.to_thread(read_provider_groups, preferences, owner)
        controls = None
        if preferences:
            doc, unreadable = await asyncio.to_thread(preferences.read_agent_controls, owner)
            if not unreadable:
                controls = doc
        models = {
            host.host_id: ResolutionContext(
                host.host_id,
                {r["harness"]: r for r in records if r["host_id"] == host.host_id},
                groups,
                controls=controls,
            )
            for host in hosts
        }

        def agent_harness(agent_id: str) -> str | None:
            from omnigent.server.routes._sessions.orchestration import _create_resolved_harness

            try:
                agent = agent_store.get(agent_id) if agent_store else None
            except (InvalidUuidError, OmnigentError, ValueError):
                return None
            if agent is None or (agent.kind == "user" and agent.created_by != owner):
                return None
            return _create_resolved_harness(agent, None, agent_cache)

        return user, OverrideContext(
            account_table(envelope),
            {h.host_id: h for h in hosts},
            models,
            agent_harness,
            refresh_interval,
        )

    def load_selection(user: str | None, ctx: OverrideContext, targets: list[ModelOverrideTarget]):
        if project_store is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if len(set(targets)) != len(targets):
            raise OmnigentError("Duplicate override targets", code=ErrorCode.INVALID_INPUT)
        projects = {}
        configs = {}
        for target in targets:
            if target.project_id not in projects:
                project = project_store.get(target.project_id, user_id=user)
                if project is None or project.archived_at is not None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                projects[target.project_id] = project
                configs[target.project_id] = deepcopy(project.config)
            if remove_model(configs[target.project_id], target) is None:
                raise OmnigentError("Model override changed", code=ErrorCode.CONFLICT)
        rows = [ctx.preview(projects[t.project_id], t, configs[t.project_id]) for t in targets]
        revisions = {}
        confirmations = {}
        for project_id, project in projects.items():
            selected = [row for row in rows if row["target"]["project_id"] == project_id]
            revisions[project_id] = project_config_revision(
                {"rows": selected, "master": ctx.master}
            )
            lines = []
            for row in selected:
                scope = row["target"]
                prefix = f"{project.name} ({project_id}) / {scope['host_id'] or 'All hosts'} / "
                prefix += scope["harness"] or "legacy model"
                inherited = ", ".join(
                    f"{destination['host_name']}: {destination['inherited'] or 'unverified'}"
                    for destination in row["destinations"]
                )
                lines.append(f"{prefix}: {row['saved']} → {inherited or 'unverified'}")
            confirmations[project_id] = "\n".join(lines)
        return rows, revisions, confirmations, projects, configs

    def list_rows(
        ctx: OverrideContext, projects: list[Project], include_account: bool
    ) -> list[dict]:
        rows = ctx.account_rows() if include_account else []
        for project in projects:
            for target in project_targets(project):
                inherited = deepcopy(project.config)
                remove_model(inherited, target)
                rows.append(ctx.preview(project, target, inherited))
        return rows

    @router.get("/calling-defaults/model-overrides")
    async def read(
        request: Request, after: str | None = None, limit: int = Query(50, ge=1, le=100)
    ):
        user, ctx = await context(request)
        if project_store is None:
            return {"rows": ctx.account_rows(), "next_after": None}
        try:
            projects, more = await asyncio.to_thread(
                project_store.list_page, user_id=user, limit=limit, after_id=after
            )
        except ValueError as exc:
            raise OmnigentError("Unknown project cursor", code=ErrorCode.INVALID_INPUT) from exc
        rows = await asyncio.to_thread(list_rows, ctx, projects, after is None)
        return {"rows": rows, "next_after": projects[-1].id if more and projects else None}

    @router.post("/calling-defaults/model-overrides/preview")
    async def preview(request: Request, body: ModelOverrideSelection):
        user, ctx = await context(request)
        rows, revisions, confirmations, _, _ = await asyncio.to_thread(
            load_selection, user, ctx, body.targets
        )
        return {"rows": rows, "revisions": revisions, "confirmation": confirmations}

    @router.post("/calling-defaults/model-overrides/clear")
    async def clear(request: Request, body: ModelOverrideClear):
        from omnigent.server.routes.sessions import announce_projects_changed

        user = require_user(request, auth_provider)
        grouped: dict[str, list[ModelOverrideTarget]] = {}
        for target in body.targets:
            grouped.setdefault(target.project_id, []).append(target)
        if not set(grouped) == set(body.expected_revisions) == set(body.confirmation):
            raise OmnigentError("Preview every selected project", code=ErrorCode.INVALID_INPUT)
        results = []
        for project_id, targets in grouped.items():
            _, ctx = await context(request)
            try:
                rows, revisions, confirmations, projects, configs = await asyncio.to_thread(
                    load_selection, user, ctx, targets
                )
            except OmnigentError as exc:
                if exc.code not in {ErrorCode.CONFLICT, ErrorCode.NOT_FOUND}:
                    raise
                results.append({"project_id": project_id, "status": "conflict"})
                continue
            if (
                body.expected_revisions[project_id] != revisions[project_id]
                or body.confirmation[project_id] != confirmations[project_id]
            ):
                results.append({"project_id": project_id, "status": "conflict"})
                continue
            if any(not row["clearable"] for row in rows):
                results.append(
                    {
                        "project_id": project_id,
                        "status": "blocked",
                        "reason": "Inherited model or settings unverified",
                    }
                )
                continue
            try:
                project = projects[project_id]
                result = await asyncio.to_thread(
                    project_store.transform_config,
                    project_id,
                    user_id=user,
                    expected_revision=project_config_revision(project.config),
                    transform=lambda _, config=configs[project_id]: config,
                    on_change=lambda session, _previous, _updated, context=ctx, selected=rows: (
                        context.guard_dependencies(session, user or RESERVED_USER_LOCAL, selected)
                    ),
                )
                results.append(
                    {"project_id": project_id, "status": "cleared" if result else "conflict"}
                )
            except OmnigentError as exc:
                if exc.code != ErrorCode.CONFLICT:
                    raise
                results.append({"project_id": project_id, "status": "conflict"})
        if any(row["status"] == "cleared" for row in results):
            announce_projects_changed(user)
        return {"results": results}

    @router.post("/calling-defaults/model-overrides/replace")
    async def replace(request: Request, body: ModelOverrideReplace):
        from omnigent.server.routes.sessions import announce_projects_changed

        user, ctx = await context(request)
        if project_store is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        project = await asyncio.to_thread(project_store.get, body.target.project_id, user_id=user)
        if project is None or project.archived_at is not None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if body.target not in project_targets(project):
            raise OmnigentError("Model override changed", code=ErrorCode.CONFLICT)
        destinations = ctx.destinations(project, body.target)
        known = [
            ctx.describe(host, harness, body.model)
            for host, harness in destinations
            if ctx.catalog(host, harness)
        ]
        if not known or any(row["status"] != "valid" for row in known):
            raise OmnigentError(
                "Choose a model offered by the current catalogs", code=ErrorCode.INVALID_INPUT
            )
        projected = deepcopy(project.config)
        set_model(projected, body.target, body.model)
        for host, harness in destinations:
            catalog = ctx.catalog(host, harness)
            if catalog is None:
                continue
            legacy_agent = project.config.get("agent_id") if body.target.host_id is None else None
            resolved = await asyncio.to_thread(ctx.resolve, projected, host, harness, legacy_agent)
            model = (
                resolved.model_resolution.row_id if resolved.model_resolution else resolved.model
            )
            offered = _catalog_efforts(catalog["models"], model)
            from omnigent.server.routes.project_settings import _available_speed

            if (resolved.effort and offered is not None and resolved.effort not in offered) or (
                resolved.speed and resolved.speed not in _available_speed(harness, model, catalog)
            ):
                raise OmnigentError(
                    "Change or clear the incompatible effort or speed first",
                    code=ErrorCode.INVALID_INPUT,
                )
        result = await asyncio.to_thread(
            project_store.transform_config,
            project.id,
            user_id=user,
            expected_revision=body.expected_revision,
            transform=lambda config: _replace_model(config, body.target, body.model),
        )
        if result is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        announce_projects_changed(user)
        return {"revision": project_config_revision(result.config)}

    return router


def _replace_model(config: dict[str, Any], target: ModelOverrideTarget, model: str) -> dict:
    set_model(config, target, model)
    return config
