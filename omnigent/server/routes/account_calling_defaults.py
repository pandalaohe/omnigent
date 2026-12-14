"""Revisioned edits of the authenticated owner's calling defaults."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from omnigent.calling_defaults import (
    COLUMN_CONCEPTS,
    RESERVED_KEY,
    _catalog_efforts,
    resolve_calling,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_plugins import capability_for_harness
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.model_resolution import ResolutionContext, read_provider_groups
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
)
from omnigent.session_default_modes import valid_mode
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store import project_config_revision
from omnigent.util.reasoning_effort import efforts_for_harness


class AccountDefaultsFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: StrictStr | None = None
    effort: StrictStr | None = None
    speed: StrictStr | None = None
    permission: StrictStr | None = None
    host_wins: StrictBool | None = None


class AccountDefaultsRowPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host_id: str
    harness: str
    fields: AccountDefaultsFields


class AccountDefaultsPatch(AccountDefaultsRowPatch):
    expected_revision: str


class AccountDefaultsBatchPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str
    patches: list[AccountDefaultsRowPatch] = Field(min_length=1, max_length=200)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def account_table(envelope: dict[str, Any] | None) -> dict[str, Any]:
    table = (envelope or {}).get("settings", {}).get("calling_defaults")
    return table if isinstance(table, dict) else {}


def _patch_account_row(
    table: dict[str, Any],
    body: AccountDefaultsRowPatch,
    catalogs: list[dict[str, Any]],
    hosts: list[Any],
) -> None:
    fields = body.fields.model_dump(exclude_unset=True)
    if not fields:
        raise _invalid("Name at least one field")
    harness = body.harness
    selected_hosts = [
        host for host in hosts if body.host_id == RESERVED_KEY or host.host_id == body.host_id
    ]
    clearing = all(value is None for value in fields.values())
    if (
        body.host_id != RESERVED_KEY
        and not selected_hosts
        and not (clearing and harness in (table.get(body.host_id) or {}))
    ):
        raise OmnigentError("Host not found", code=ErrorCode.NOT_FOUND)
    if harness == RESERVED_KEY:
        if fields.keys() - {"permission", "host_wins"}:
            raise _invalid("A host-wide row supports only permission and host_wins")
        if fields.get("permission") is not None and fields["permission"] not in COLUMN_CONCEPTS:
            raise _invalid("Choose a permission concept")
        if body.host_id == RESERVED_KEY and fields.get("host_wins") is not None:
            raise _invalid("host_wins applies to one host")
    else:
        capability = capability_for_harness(harness)
        if not harness.startswith("acp:") and canonicalize_harness(harness) != harness:
            raise _invalid("Choose a canonical harness")
        if (capability is None or capability.calling_defaults is None) and not clearing:
            raise _invalid("Calling defaults are unavailable for this harness")
        if "host_wins" in fields and fields["host_wins"] is not None:
            raise _invalid("host_wins applies to a host-wide row")
        if harness.startswith("acp:") and any(value is not None for value in fields.values()):
            ready_ids = {
                host.host_id
                for host in selected_hosts
                if (host.configured_harnesses or {}).get(harness) is True
            }
            unknown_ids = {
                host.host_id
                for host in selected_hosts
                if harness not in (host.configured_harnesses or {})
                and not any(key.startswith("acp:") for key in (host.configured_harnesses or {}))
            }
            if not ready_ids and not any(
                record["host_id"] in unknown_ids
                and record["harness"] == harness
                and not record.get("error")
                for record in catalogs
            ):
                raise _invalid("Choose a configured ACP harness identity")
    host = table.setdefault(body.host_id, {})
    row = host.setdefault(harness, {})
    for field, value in fields.items():
        if value is None or (field == "host_wins" and value is False):
            row.pop(field, None)
        else:
            if isinstance(value, str) and not value.strip():
                raise _invalid(f"{field} must be non-empty")
            row[field] = value
    if not row:
        host.pop(harness, None)
    if not host:
        table.pop(body.host_id, None)


def _validate_account_row(
    table: dict[str, Any],
    body: AccountDefaultsRowPatch,
    catalogs: list[dict[str, Any]],
    groups: Any,
    controls: Any,
) -> None:
    harness = body.harness
    fields = body.fields.model_dump(exclude_unset=True)
    if harness == RESERVED_KEY:
        return
    pairs = [
        record
        for record in catalogs
        if record["harness"] == harness
        and (body.host_id == RESERVED_KEY or body.host_id == record["host_id"])
        and not record.get("error")
        and record.get("models")
    ]
    if model := fields.get("model"):
        if not pairs or not all(
            ResolutionContext(record["host_id"], {harness: record}, groups, controls=controls)
            .resolve(harness, model, "master")
            .outcome
            in {"exact", "renamed", "pinned", "mapped"}
            for record in pairs
        ):
            raise _invalid("Choose a model from the stored catalog for this scope")
    if fields.keys() & {"model", "effort", "speed"}:
        from omnigent.server.routes.project_settings import _available_speed

        for record in pairs:
            context = ResolutionContext(
                record["host_id"], {harness: record}, groups, controls=controls
            )
            resolved = resolve_calling(
                explicit={"harness_override": harness},
                explicit_fields={"harness_override"},
                project_config=None,
                master=table,
                host_id=record["host_id"],
                agent_harness=lambda _: None,
                model_resolver=context.resolve,
            )
            model_id = (
                resolved.model_resolution.row_id if resolved.model_resolution else resolved.model
            )
            if model_id is None and resolved.model is None:
                default = next((row for row in record["models"] if row.get("isDefault")), None)
                if default is not None:
                    model_id = default.get("model") or default.get("id")
            allowed_effort = _catalog_efforts(record["models"], model_id)
            if (
                resolved.effort
                and allowed_effort is not None
                and resolved.effort not in allowed_effort
            ):
                raise _invalid("Change or clear the incompatible effort first")
            if resolved.speed and resolved.speed not in _available_speed(
                harness, model_id, record
            ):
                raise _invalid("Change or clear the incompatible speed first")
    if effort := fields.get("effort"):
        offered = set(efforts_for_harness(harness) or ())
        for record in pairs:
            resolved = resolve_calling(
                explicit={"harness_override": harness},
                explicit_fields={"harness_override"},
                project_config=None,
                master=table,
                host_id=record["host_id"],
                agent_harness=lambda _: None,
            )
            model = resolved.model
            if model is None:
                default = next((row for row in record["models"] if row.get("isDefault")), None)
                if default is not None:
                    model = default.get("model") or default.get("id")
            offered.update(_catalog_efforts(record["models"], model) or ())
        if effort not in offered:
            raise _invalid("Effort is unavailable for this harness")
    for field in ("speed", "permission"):
        value = fields.get(field)
        if (
            field == "speed"
            and value is not None
            and harness in {"codex", "codex-native"}
            and not pairs
        ):
            raise _invalid("Refresh the model catalog before changing the speed tier")
        if (
            value is not None
            and not valid_mode(value, harness, field, "default")
            and not any(
                valid_mode(value, harness, field, "default", record.get("permission_options"))
                for record in pairs
            )
        ):
            raise _invalid(f"{field} is unavailable for this harness")


def apply_account_batch(
    current, body: AccountDefaultsBatchPatch, catalogs, groups, hosts, controls
):
    table = deepcopy(current) if isinstance(current, dict) else {}
    if project_config_revision(table) != body.expected_revision:
        raise OmnigentError(
            "Calling defaults changed. Read again before updating.", code=ErrorCode.CONFLICT
        )
    for patch in body.patches:
        _patch_account_row(table, patch, catalogs, hosts)
    for patch in body.patches:
        _validate_account_row(table, patch, catalogs, groups, controls)
    return table


def create_account_calling_defaults_router(
    preferences: SqlAlchemyUserPreferencesStore | None,
    host_store: HostStore,
    catalog_store: HostModelCatalogCacheStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    router = APIRouter()

    def store() -> SqlAlchemyUserPreferencesStore:
        if preferences is None:
            raise HTTPException(status_code=503, detail="Calling defaults unavailable")
        return preferences

    async def context(request: Request) -> tuple[str, list[Any], list[dict[str, Any]]]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        hosts = await asyncio.to_thread(host_store.list_hosts, owner)
        catalogs = await asyncio.to_thread(catalog_store.list, [host.host_id for host in hosts])
        return owner, hosts, catalogs

    def response(table: dict[str, Any], hosts: list[Any], catalogs: list[dict[str, Any]]) -> dict:
        rows = []
        for host in hosts:
            own = table.get(host.host_id)
            shared = table.get(RESERVED_KEY)
            harnesses = (
                set(own if isinstance(own, dict) else {})
                | set(shared if isinstance(shared, dict) else {})
                | {record["harness"] for record in catalogs if record["host_id"] == host.host_id}
            ) - {RESERVED_KEY}
            for harness in sorted(harnesses):
                resolved = resolve_calling(
                    explicit={"harness_override": harness},
                    explicit_fields={"harness_override"},
                    project_config=None,
                    master=table,
                    host_id=host.host_id,
                    agent_harness=lambda _: None,
                )
                rows.append(
                    {
                        "host_id": host.host_id,
                        "harness": harness,
                        "effective": {
                            field: getattr(resolved, field)
                            for field in ("model", "effort", "speed", "permission")
                        },
                        "sources": resolved.sources,
                        "levels": resolved.level,
                    }
                )
        return {
            "settings": table,
            "revision": project_config_revision(table),
            "hosts": [
                {
                    "host_id": host.host_id,
                    "name": host.name,
                    "configured_harnesses": host.configured_harnesses,
                }
                for host in hosts
            ],
            "catalogs": catalogs,
            "rows": rows,
        }

    @router.get("/me/calling-defaults")
    async def read(request: Request) -> dict[str, Any]:
        owner, hosts, catalogs = await context(request)
        table = account_table(await asyncio.to_thread(store().get, owner))
        return response(table, hosts, catalogs)

    async def write(request: Request, body: AccountDefaultsBatchPatch) -> dict[str, Any]:
        owner, hosts, catalogs = await context(request)
        groups = await asyncio.to_thread(read_provider_groups, store(), owner)
        controls, unreadable = await asyncio.to_thread(store().read_agent_controls, owner)
        create_if_missing = not (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        try:
            envelope = await asyncio.to_thread(
                store().transform_namespace,
                owner,
                "calling_defaults",
                lambda current: apply_account_batch(
                    current, body, catalogs, groups, hosts, None if unreadable else controls
                ),
                create_if_missing=create_if_missing,
            )
        except UserPreferencesUserNotFoundError as exc:
            raise OmnigentError("Account unavailable", code=ErrorCode.UNAUTHORIZED) from exc
        except UserPreferencesValidationError as exc:
            raise _invalid(str(exc)) from exc
        return response(account_table(envelope), hosts, catalogs)

    @router.patch("/me/calling-defaults")
    async def update(request: Request, body: AccountDefaultsPatch) -> dict[str, Any]:
        return await write(
            request,
            AccountDefaultsBatchPatch(
                expected_revision=body.expected_revision,
                patches=[
                    AccountDefaultsRowPatch(
                        host_id=body.host_id, harness=body.harness, fields=body.fields
                    )
                ],
            ),
        )

    @router.patch("/me/calling-defaults/batch")
    async def update_batch(request: Request, body: AccountDefaultsBatchPatch) -> dict[str, Any]:
        return await write(request, body)

    return router
