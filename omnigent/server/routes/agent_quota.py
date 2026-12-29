"""Quota reporting and owner-scoped usage readings."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import zlib
from copy import deepcopy
from datetime import date, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from google.protobuf.json_format import ParseError
from google.protobuf.message import DecodeError
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, ValidationError
from sqlalchemy.exc import SQLAlchemyError, StatementError
from starlette.requests import ClientDisconnect

from omnigent.harness_plugins import native_agents
from omnigent.quota_pace import accept_snapshot
from omnigent.server.agent_quota import (
    AgentQuotaService,
    UsageAccountGroupError,
    UsageAccountLimitError,
    UsagePoolConflictError,
    UsagePoolRelationError,
    UsageStorageUnavailableError,
    UsageWriterConflictError,
)
from omnigent.server.auth import (
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
    bind_host_is_loopback,
    effective_admin,
)
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.server_config import UsageRequestSource
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.server.usage_price_source import PriceSourceSelection, UsagePriceSource
from omnigent.server.usage_requests import (
    UsageRequestIngestResult,
    UsageRequestsError,
    UsageRequestsView,
    fetch_usage_requests,
    ingest_usage_requests,
    parse_usage_json_integer,
)
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.usage_hours_store import UsageReadLimit
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore
from omnigent.stores.usage_requests_store import UsageRequestsStore
from omnigent.usage.contract import (
    MAX_USAGE_REQUEST_CURSOR_LENGTH,
    POOL_ADMISSION_CLOCK_SKEW_SECONDS,
    UsageActivityView,
    UsageAnalysisHoursView,
    UsageAnalysisV2View,
    UsageAnalysisView,
    UsageOverview,
    UsagePoolSpendView,
    UsageReport,
    UsageReportV2,
    WriteOutcome,
    parse_usage_report,
)
from omnigent.usage.imports import READERS, ImportFormatError, ImportOptions, read_import
from omnigent.usage.otlp import OtlpReceiver, Signal, decode_export, export_response
from omnigent.usage.ranges import RangeKey, range_spans

_Number = Annotated[StrictFloat | StrictInt, Field(allow_inf_nan=False)]
_Period = Annotated[
    str, Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
]
_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_POOL_ADMISSION_ONLY_FIELDS = frozenset(
    {"schema_version", "observed_at", "source", "pool_admission"}
)
_AccountKey = Annotated[str, Field(pattern=_ACCOUNT_ID.pattern)]
_logger = logging.getLogger(__name__)
_OTLP_CONTENT = {
    "application/x-protobuf": {"schema": {"type": "string", "format": "binary"}},
    "application/json": {"schema": {"type": "object"}},
}
_OTLP_OPENAPI = {
    "requestBody": {"required": True, "content": _OTLP_CONTENT},
    "responses": {
        "200": {"description": "OTLP success or partial success", "content": _OTLP_CONTENT},
        "400": {"description": "Malformed OTLP export"},
        "413": {"description": "Decompressed body too large"},
        "503": {"description": "Storage unavailable; retry later"},
    },
}


async def _usage_report_body(request: Request) -> tuple[Any, dict[str, Any] | None]:
    media = (
        request.headers.get("content-type", "application/json").split(";", 1)[0].strip().lower()
    )
    if media not in {"application/json", "application/cloudevents+json"}:
        raise HTTPException(415, "Expected JSON or a structured CloudEvent")
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > 1024 * 1024:
                raise HTTPException(413, "Usage report is too large")
            data.extend(chunk)
    except ClientDisconnect:
        _logger.warning("Usage upload disconnected after %d bytes", len(data))
        raise HTTPException(499, "Usage upload disconnected") from None
    payload = json.loads(data)
    event = None
    if media == "application/cloudevents+json":
        if not isinstance(payload, dict):
            raise ValueError("CloudEvent must be an object")
        event = {key: payload.get(key) for key in ("specversion", "id", "source", "type", "time")}
        payload = payload.get("data")
    elif any(key.startswith("ce-") for key in request.headers):
        event = {
            key: request.headers.get(f"ce-{key}")
            for key in ("specversion", "id", "source", "type", "time")
        }
    if event is not None:
        if event["specversion"] != "1.0" or event["type"] != "dev.omnigent.usage.report":
            raise ValueError("Unsupported CloudEvent")
        for key in ("id", "source", "type"):
            value = event[key]
            if not isinstance(value, str) or not value or len(value) > 2048:
                raise ValueError("Missing CloudEvent context")
        if event["time"] is not None:
            if not isinstance(event["time"], str):
                raise ValueError("Invalid CloudEvent time")
            stamp = datetime.fromisoformat(event["time"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("CloudEvent time needs an offset")
        event = {
            key: value
            for key, value in event.items()
            if key != "specversion" and value is not None
        }
        if (
            isinstance(payload, dict)
            and payload.get("schema_version") == 2
            and not payload.get("source")
        ):
            payload["source"] = event["source"][:64]
    return payload, event


AnalysisGroup = Literal["account", "pool", "model", "card", "host", "agent"]
AnalysisRange = Literal["today", "h24", "d7", "d30", "d90", "custom"]
AnalysisAccounts = Annotated[list[str] | None, Query(alias="account", max_length=64)]
AnalysisModels = Annotated[list[str] | None, Query(alias="model", max_length=64)]
AnalysisHosts = Annotated[list[str] | None, Query(alias="host", max_length=64)]
AnalysisAgents = Annotated[list[str] | None, Query(alias="agent", max_length=64)]
AnalysisIncludes = Annotated[list[Literal["previous", "rows"]] | None, Query(alias="include")]


def _report_validation_detail(payload: Any, error: ValidationError) -> str:
    if not isinstance(payload, dict) or payload.get("schema_version") != 2:
        return "Invalid usage report"
    for item in error.errors(include_input=False, include_url=False):
        location = item["loc"]
        if not location:
            continue
        if item["type"] == "too_long" and location[0] in {
            "windows",
            "balances",
            "activity",
            "models",
        }:
            limit = (item.get("ctx") or {}).get("max_length")
            return f"{location[0]} allows at most {limit} entries"
        if (
            location[0] == "activity"
            and len(location) == 2
            and item["msg"].endswith(
                "an activity entry without figures requires coverage: partial"
            )
        ):
            return f"activity[{location[1]}] without figures requires coverage: partial"
    return "Invalid usage report"


def _inline_openapi_schema(schema: dict[str, Any]) -> dict[str, Any]:
    definitions = deepcopy(schema.get("$defs", {}))

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            reference = node.get("$ref")
            if reference is not None:
                name = reference.rsplit("/", 1)[-1]
                siblings = {key: value for key, value in node.items() if key != "$ref"}
                return resolve({**deepcopy(definitions[name]), **siblings})
            return {key: resolve(value) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [resolve(value) for value in node]
        return node

    return resolve(schema)


class PriceSourceStatus(BaseModel):
    source: Literal["builtin", "litellm", "openrouter", "modelsdev", "custom"]
    format: Literal["litellm", "openrouter", "modelsdev"] | None
    url: str | None
    can_edit: bool
    model_count: int
    fetched_at: float | None
    last_attempt_at: float | None
    version: str | None
    state: Literal["fresh", "stale", "unavailable"]
    error: str | None


class QuotaReportWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: _Period
    used_percent: Annotated[_Number, Field(ge=0, le=100)]
    duration_mins: Annotated[StrictInt, Field(gt=0, le=2_628_000)]
    resets_at: Annotated[_Number, Field(gt=0)]


class QuotaReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    captured_at: Annotated[_Number, Field(gt=0)]
    windows: Annotated[list[QuotaReportWindow], Field(max_length=16)]
    pinned_period: _Period | None = None


def create_agent_quota_router(
    service: AgentQuotaService,
    *,
    auth_provider: AuthProvider | None,
    host_store: HostStore | None,
    price_source: UsagePriceSource | None = None,
    model_catalogs: HostModelCatalogCacheStore | None = None,
    import_max_body_bytes: int = 5 * 1024 * 1024,
    evidence_service: UsageEvidenceService | None = None,
    evidence_max_body_bytes: int = 1024 * 1024,
    request_source: UsageRequestSource | None = None,
    requests_store: UsageRequestsStore | None = None,
    project_usage_store: UsageProjectRollupStore | None = None,
    requests_retention_days: int = 90,
    requests_max_rows: int = 5000,
    requests_body_limit: int = 4 * 1024 * 1024,
    otlp_max_body_bytes: int = 4 * 1024 * 1024,
) -> APIRouter:
    router = APIRouter()
    from omnigent.server.routes.usage_pricing import create_usage_pricing_router

    router.include_router(create_usage_pricing_router(service, auth_provider, evidence_service))
    if evidence_service is not None:
        from omnigent.server.routes.usage_evidence import create_usage_evidence_router

        router.include_router(
            create_usage_evidence_router(
                evidence_service,
                auth_provider,
                enabled=service.usage_enabled,
                body_limit=evidence_max_body_bytes,
            )
        )
    otlp_receiver = OtlpReceiver(service, evidence_service)

    @router.get("/me/usage/lines")
    async def usage_lines(
        request: Request,
        running: bool = False,
        host_id: str | None = None,
        agent_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        from omnigent.server.agent_quota import QuotaContext
        from omnigent.server.session_choice_runtime import session_products, stop_targets

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        from omnigent.server.session_choice_preview import read_preview_settings

        settings, saved = await asyncio.to_thread(
            read_preview_settings, service.preferences, owner
        )
        from omnigent.server.session_choice import state_for

        now = time.time()
        # One pool read serves both the lines and the running-session targets.
        readings = await asyncio.to_thread(
            service.pool_readings, QuotaContext(owner, None), now=now
        )
        result = await asyncio.to_thread(
            service.tile_lines,
            owner,
            now=now,
            settings=settings,
            choice_state=state_for(request.app),
            readings=readings,
        )
        result["savedRevision"] = saved.revision
        result["limitsVaryByCandidate"] = bool(
            settings.schema_version == 2 and settings.limit_rules
        )
        if host_id is not None or agent_id is not None or model is not None:
            if not host_id or not agent_id:
                raise HTTPException(422, "host_id and agent_id are required for scoped lines")
            hosts = getattr(request.app.state, "host_store", None)
            host = await asyncio.to_thread(hosts.get_host, host_id) if hosts else None
            if host is None or (auth_provider is not None and host.user_id != owner):
                raise HTTPException(404, "Host not found")
            from omnigent.server.session_choice_preview import candidate_preview

            result["scoped"] = await candidate_preview(
                request.app,
                owner,
                host_id,
                settings,
                agent_id,
                model,
                include_running=running,
            )
            result["scoped"]["savedRevision"] = saved.revision
        if running:
            products = await asyncio.to_thread(
                session_products, request.app, settings, owner=owner
            )
            targets = await asyncio.to_thread(
                stop_targets,
                request.app,
                owner,
                settings,
                readings,
                products,
                result["tiles"],
                result["generated_at"],
            )
            for tile, line in result["tiles"].items():
                line["running"] = list(targets.get(tile, ()))
        return result

    @router.post("/me/usage/otlp/v1/metrics", response_class=Response, openapi_extra=_OTLP_OPENAPI)
    async def report_otlp_metrics(request: Request) -> Response:
        return await report_otlp(request, "metrics")

    @router.post("/me/usage/otlp/v1/traces", response_class=Response, openapi_extra=_OTLP_OPENAPI)
    async def report_otlp_traces(request: Request) -> Response:
        return await report_otlp(request, "traces")

    @router.post("/me/usage/otlp/v1/logs", response_class=Response, openapi_extra=_OTLP_OPENAPI)
    async def report_otlp_logs(request: Request) -> Response:
        return await report_otlp(request, "logs")

    async def report_otlp(request: Request, signal: Signal) -> Response:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        media = (
            request.headers.get("content-type", "application/x-protobuf")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if media not in {"application/x-protobuf", "application/json"}:
            raise HTTPException(415, "Expected OTLP protobuf or JSON")
        if signal == "logs":
            return Response(export_response(signal, media), media_type=media)
        encoding = request.headers.get("content-encoding", "identity").strip().lower()
        if encoding not in {"identity", "gzip"}:
            raise HTTPException(415, "Expected identity or gzip encoding")
        limit = otlp_max_body_bytes
        body = bytearray()
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        try:
            async for chunk in request.stream():
                decoded = (
                    decoder.decompress(chunk, max(1, limit + 1 - len(body))) if decoder else chunk
                )
                body.extend(decoded)
                if len(body) > limit or (decoder is not None and decoder.unconsumed_tail):
                    raise HTTPException(413, "OTLP body exceeds the decompressed size limit")
            if decoder is not None and (not decoder.eof or decoder.unused_data):
                raise ValueError("Invalid gzip stream")
            message = decode_export(bytes(body), media, signal)
        except (DecodeError, ParseError, ValueError, TypeError, AttributeError, zlib.error):
            raise HTTPException(400, "Malformed OTLP export") from None
        try:
            result = await asyncio.to_thread(otlp_receiver.receive, owner, message)
        except (SQLAlchemyError, RuntimeError):
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        service.invalidate_read_cache(owner)
        return Response(
            export_response(signal, media, result.rejected, result.reasons), media_type=media
        )

    @router.put("/me/agent-quota/{product}", status_code=204)
    async def report_quota(request: Request, product: str, body: QuotaReport) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if product not in {agent.key for agent in native_agents()}:
            raise HTTPException(422, "Unknown coding-agent product")
        now = time.time()
        if not accept_snapshot(body.captured_at, now=now):
            raise HTTPException(422, "captured_at must be within the last hour or 300s ahead")
        labels = [w.label for w in body.windows]
        if len(set(labels)) != len(labels):
            raise HTTPException(422, "Quota window labels must be unique")
        if body.pinned_period is not None and body.pinned_period not in labels:
            raise HTTPException(422, "pinned_period must name a reported window")
        if body.host_id is not None:
            try:
                host = (
                    await asyncio.to_thread(host_store.get_host, body.host_id)
                    if host_store is not None
                    else None
                )
            except (StatementError, ValueError):
                host = None
            if host is None or (auth_provider is not None and host.user_id != owner):
                raise HTTPException(404, "Host not found")
        await asyncio.to_thread(
            service.report, owner, body.host_id, product, body.model_dump(), now=now
        )
        return Response(status_code=204)

    def require_usage() -> None:
        if not service.usage_enabled:
            raise HTTPException(404, "Not found")

    async def reject_report(owner: str, account_id: str) -> None:
        try:
            await asyncio.to_thread(service.note_rejected, owner, account_id)
        except UsageStorageUnavailableError:
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        except (UsageAccountLimitError, UsageWriterConflictError) as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post(
        "/me/usage/accounts/{account_id}/import",
        response_model=WriteOutcome,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "description": "Unmodified vendor response for the selected format",
                        }
                    }
                },
            }
        },
    )
    async def import_usage_account(
        request: Request,
        account_id: str,
        format: str,
        observed_at: str | None = None,
        units_per_usd: str = "500000",
        correction: str = "0",
    ) -> WriteOutcome:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if _ACCOUNT_ID.fullmatch(account_id) is None:
            raise HTTPException(422, "Invalid usage account id")
        if format not in READERS:
            raise HTTPException(404, "Unknown usage import format")
        media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media != "application/json":
            raise HTTPException(415, "Expected application/json")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > import_max_body_bytes:
                raise HTTPException(413, "Usage import is too large")
            data.extend(chunk)
        now = time.time()
        try:
            if correction not in {"0", "1"}:
                raise ImportFormatError("correction must be 0 or 1")
            try:
                options = ImportOptions(
                    observed_at=None if observed_at is None else float(observed_at),
                    units_per_usd=float(units_per_usd),
                    correction=correction == "1",
                )
            except ValueError:
                raise ImportFormatError(
                    "Invalid import observation time or units_per_usd"
                ) from None
            body = read_import(format, json.loads(data), options, now)
        except (ValueError, OverflowError, RecursionError) as exc:
            try:
                await asyncio.to_thread(
                    service.note_rejected, owner, account_id, now=now, format=format
                )
            except UsageStorageUnavailableError:
                raise HTTPException(503, "Usage storage unavailable; retry later") from None
            except (UsageAccountLimitError, UsageWriterConflictError) as limit:
                raise HTTPException(409, str(limit)) from None
            detail = str(exc) if isinstance(exc, ImportFormatError) else "Invalid vendor JSON body"
            raise HTTPException(422, detail) from None
        try:
            outcome = await asyncio.to_thread(
                service.report_account, owner, account_id, body, now=now, source=format
            )
        except UsageStorageUnavailableError:
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        except (UsageAccountLimitError, UsageWriterConflictError) as exc:
            raise HTTPException(409, str(exc)) from None
        assert outcome is not None
        return outcome

    @router.put(
        "/me/usage/accounts/{account_id}",
        status_code=204,
        responses={200: {"model": WriteOutcome, "description": "Report v2 write outcome"}},
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                _inline_openapi_schema(model.model_json_schema())
                                for model in (UsageReport, UsageReportV2)
                            ]
                        }
                    },
                    "application/cloudevents+json": {
                        "schema": {
                            "type": "object",
                            "required": ["specversion", "id", "source", "type", "data"],
                            "properties": {
                                "data": {
                                    "oneOf": [
                                        _inline_openapi_schema(model.model_json_schema())
                                        for model in (UsageReport, UsageReportV2)
                                    ]
                                }
                            },
                        }
                    },
                },
            }
        },
    )
    async def report_usage_account(request: Request, account_id: str) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if _ACCOUNT_ID.fullmatch(account_id) is None:
            raise HTTPException(422, "Invalid usage account id")
        payload: Any = None
        try:
            payload, event = await _usage_report_body(request)
            if (
                isinstance(payload, dict)
                and "pool_admission" in payload
                and (
                    type(payload.get("schema_version")) is not int
                    or payload["schema_version"] != 2
                )
            ):
                raise HTTPException(422, "pool_admission requires usage schema_version 2")
            body = parse_usage_report(payload)
        except ValidationError as exc:
            admission_error = any(
                error["loc"][:1] == ("pool_admission",)
                for error in exc.errors(include_input=False, include_url=False)
            )
            if not admission_error and not (
                isinstance(payload, dict)
                and "pool_admission" in payload
                and payload.keys() <= _POOL_ADMISSION_ONLY_FIELDS
            ):
                await reject_report(owner, account_id)
            raise HTTPException(422, _report_validation_detail(payload, exc)) from None
        except ValueError:
            await reject_report(owner, account_id)
            raise HTTPException(422, "Invalid usage report") from None
        retirement = body.quota_lockout_retirement if isinstance(body, UsageReportV2) else None
        if retirement is not None and retirement.account_id != account_id:
            await reject_report(owner, account_id)
            raise HTTPException(422, "quota_lockout_retirement_account_mismatch")
        admission = body.pool_admission if isinstance(body, UsageReportV2) else None
        admission_only = (
            admission is not None and body.model_fields_set <= _POOL_ADMISSION_ONLY_FIELDS
        )
        now = time.time()
        if not accept_snapshot(body.observed_at, now=now):
            if not admission_only:
                await reject_report(owner, account_id)
            raise HTTPException(422, "observed_at must be within the last hour or 300s ahead")
        observations = ()
        if admission is not None:
            if any(
                item.observed_at.timestamp() > now + POOL_ADMISSION_CLOCK_SKEW_SECONDS
                for item in admission.observations
            ):
                raise HTTPException(422, "pool_admission observedAt must be within 300s ahead")

            host_ids = dict.fromkeys(item.host for item in admission.observations)

            def authorized_hosts() -> dict[str, str]:
                if host_store is None:
                    raise HTTPException(404, "Host not found")
                resolved = {}
                for host_id in host_ids:
                    try:
                        host = host_store.get_host(host_id)
                    except (StatementError, ValueError):
                        host = None
                    if host is None or host.user_id != owner:
                        raise HTTPException(404, "Host not found")
                    resolved[host_id] = host.host_id
                return resolved

            hosts = await asyncio.to_thread(authorized_hosts)
            observations = tuple(
                item.model_copy(update={"host": hosts[item.host]})
                for item in admission.observations
            )
            if admission_only:
                from omnigent.db.db_models import current_workspace_id
                from omnigent.server.session_choice import state_for

                state_for(request.app).pool_admission.record(owner, observations, time.time())
                availability = getattr(request.app.state, "dispatch_availability", None)
                if availability is not None:
                    ws = current_workspace_id()
                    for obs in observations:
                        if obs.admission == "ready":
                            availability.notify_owner_recovery(
                                request.app,
                                ws,
                                owner,
                                host_id=obs.host,
                                pools=(obs.pool,),
                                reason="pool_admission_ready",
                            )
                return Response(status_code=204)
        products = {agent.key for agent in native_agents()}
        if body.product is not None and body.product not in products:
            await reject_report(owner, account_id)
            raise HTTPException(422, "Unknown coding-agent product")
        route_claim = body.route if isinstance(body, UsageReportV2) else None
        if route_claim is not None and route_claim.product not in products:
            await reject_report(owner, account_id)
            raise HTTPException(422, "Unknown coding-agent product")
        account_group = body.account_group if isinstance(body, UsageReportV2) else None
        declared_hosts: list[str] = []
        for candidate_host in (
            body.host_id,
            route_claim.host_id if route_claim is not None else None,
            *(route_claim.host_ids if route_claim is not None else ()),
            *(account_group.hosts if account_group is not None else ()),
            *(account_group.host_picks.keys() if account_group is not None else ()),
            (
                account_group.scope.host_id
                if account_group is not None and account_group.scope is not None
                else None
            ),
        ):
            if candidate_host is not None and candidate_host not in declared_hosts:
                declared_hosts.append(candidate_host)
        for host_to_check in declared_hosts:
            try:
                host = (
                    await asyncio.to_thread(host_store.get_host, host_to_check)
                    if host_store is not None
                    else None
                )
            except (StatementError, ValueError):
                host = None
            if host is None or (auth_provider is not None and host.user_id != owner):
                raise HTTPException(404, "Host not found")
        try:
            outcome = await asyncio.to_thread(
                service.report_account, owner, account_id, body, now=now, event=event
            )
        except UsageStorageUnavailableError:
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        except UsagePoolConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except (UsagePoolRelationError, UsageAccountGroupError) as exc:
            raise HTTPException(422, str(exc)) from None
        except (UsageAccountLimitError, UsageWriterConflictError) as exc:
            raise HTTPException(409, str(exc)) from None
        if observations:
            from omnigent.db.db_models import current_workspace_id
            from omnigent.server.session_choice import state_for

            state_for(request.app).pool_admission.record(owner, observations, time.time())
            availability = getattr(request.app.state, "dispatch_availability", None)
            if availability is not None:
                ws = current_workspace_id()
                for obs in observations:
                    if obs.admission == "ready":
                        availability.notify_owner_recovery(
                            request.app,
                            ws,
                            owner,
                            host_id=obs.host,
                            pools=(obs.pool,),
                            reason="pool_admission_ready",
                        )
        availability = getattr(request.app.state, "dispatch_availability", None)
        if availability is not None:
            from omnigent.db.db_models import current_workspace_id

            availability.notify_owner_recovery(
                request.app,
                current_workspace_id(),
                owner,
                host_id=body.host_id,
                reason="usage_report",
            )
        if outcome is not None:
            return JSONResponse(outcome.model_dump(mode="json"))
        return Response(status_code=204)

    @router.get("/me/usage", response_model=UsageOverview)
    async def read_usage(request: Request, include_archived: bool = False) -> Response:
        require_usage()
        from fastapi.responses import JSONResponse

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        overview = await asyncio.to_thread(
            service.overview,
            owner,
            include_archived=include_archived,
            record_evidence=False,
        )
        from omnigent.server.session_choice import state_for

        effective = state_for(request.app).quota_readings(
            owner, {account.id: account for account in overview.accounts}, overview.generated_at
        )
        overview.accounts = list(effective.values())
        from omnigent.usage.attention import usage_attention

        overview.attention = usage_attention(overview.accounts) or None
        return JSONResponse(
            overview.model_dump(
                mode="json", exclude={"attention"} if overview.attention is None else None
            ),
            headers={"Cache-Control": "private, no-store"},
        )

    @router.post("/me/usage/accounts/{account_id}/archive", status_code=204)
    async def archive_usage_account(
        request: Request,
        account_id: str,
        reason: str | None = Query(default=None, max_length=128),
    ) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if _ACCOUNT_ID.fullmatch(account_id) is None:
            raise HTTPException(422, "Invalid usage account id")
        archived = await asyncio.to_thread(
            service.archive_account, owner, account_id, reason=reason
        )
        if not archived:
            raise HTTPException(404, "Usage account not found")
        return Response(status_code=204)

    @router.delete("/me/usage/accounts/{account_id}", status_code=204)
    async def delete_usage_account(request: Request, account_id: str) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if _ACCOUNT_ID.fullmatch(account_id) is None:
            raise HTTPException(422, "Invalid usage account id")
        deleted = await asyncio.to_thread(service.delete_account, owner, account_id)
        if not deleted:
            raise HTTPException(404, "Usage account not found")
        return Response(status_code=204)

    @router.get("/me/usage/activity", response_model=UsageActivityView)
    async def read_activity(
        request: Request,
        range_key: Annotated[RangeKey, Query(alias="range")] = "d7",
        from_date: Annotated[date | None, Query(alias="from")] = None,
        to_date: Annotated[date | None, Query(alias="to")] = None,
        tz: str = "UTC",
        account: str | None = None,
        include: Literal["models"] | None = None,
        chart: bool = False,
        board_account: Annotated[list[_AccountKey] | None, Query(max_length=256)] = None,
    ) -> Response:
        return await activity_or_issues(
            request,
            range_key,
            from_date,
            to_date,
            tz,
            account,
            include == "models",
            chart=chart,
            board_accounts=set(board_account) if board_account else None,
        )

    @router.get("/me/usage/activity/spend", response_model=UsagePoolSpendView)
    async def read_activity_spend(
        request: Request,
        board_account: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=64)]],
            Query(min_length=1, max_length=256),
        ],
        tz: str = "UTC",
        include: Literal["board"] | None = None,
        money_range: Literal["today", "h24", "d7", "d30", "d90"] = "d7",
    ) -> Response:
        require_usage()
        from fastapi.responses import JSONResponse

        from omnigent.usage.analysis_v2 import cached_pool_spend

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        try:
            payload = await asyncio.to_thread(
                cached_pool_spend,
                service,
                owner,
                set(board_account),
                tz,
                include_board=include == "board",
                money_range=money_range,
                evidence=evidence_service,
            )
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid usage timezone") from None
        except UsageReadLimit:
            raise HTTPException(503, "Usage spend is unavailable for this selection") from None
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @router.get("/me/usage/issues", operation_id="read_activity_v1_me_usage_issues_get")
    async def read_issues(
        request: Request,
        range_key: Annotated[RangeKey, Query(alias="range")] = "d7",
        from_date: Annotated[date | None, Query(alias="from")] = None,
        to_date: Annotated[date | None, Query(alias="to")] = None,
        tz: str = "UTC",
        account: str | None = None,
        include: Literal["models"] | None = None,
    ) -> Response:
        return await activity_or_issues(
            request, range_key, from_date, to_date, tz, account, include == "models", issues=True
        )

    async def activity_or_issues(
        request: Request,
        range_key: RangeKey,
        from_date: date | None,
        to_date: date | None,
        tz: str,
        account: str | None,
        include_models: bool,
        *,
        chart: bool = False,
        issues: bool = False,
        board_accounts: set[str] | None = None,
    ) -> Response:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if account and board_accounts is not None:
            raise HTTPException(422, "Use account or board_account")
        if chart and not account and not board_accounts:
            raise HTTPException(422, "Usage chart requires selected accounts")
        options: dict[str, Any] = {
            "range_key": range_key,
            "from_date": from_date,
            "to_date": to_date,
            "tz": tz,
            "account": account,
            "include_models": issues or include_models,
        }
        try:
            if issues:
                payload = await asyncio.to_thread(service.issues, owner, **options)
            else:
                from omnigent.db.db_models import current_workspace_id
                from omnigent.usage.analysis_v2 import record_owner_tz

                def read_cached_activity() -> dict[str, Any]:
                    record_owner_tz(service, owner, tz)
                    now_ts = time.time()
                    pricing_rev = (
                        service.pricing_store.read(owner).revision if service.pricing_store else 0
                    )
                    cache_key = (
                        "activity",
                        current_workspace_id(),
                        owner,
                        range_key,
                        from_date,
                        to_date,
                        tz,
                        account,
                        include_models,
                        chart,
                        tuple(sorted(board_accounts)) if board_accounts is not None else None,
                    )
                    return service.read_cache.get_or_compute(
                        cache_key,
                        version_token=(
                            service.read_cache.version(owner),
                            pricing_rev,
                            int(now_ts // 1800),
                        ),
                        ttl_s=360.0,
                        compute=lambda: service.activity(
                            owner,
                            include_chart=chart,
                            board_accounts=board_accounts,
                            record_evidence=False,
                            **options,
                        ),
                    )

                payload = await asyncio.to_thread(read_cached_activity)
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid usage range or timezone") from None
        if issues and price_source is not None and price_source.failures:
            span, _ = range_spans(
                range_key, time.time(), ZoneInfo(tz), from_date=from_date, to_date=to_date
            )
            selected_failures = [
                entry
                for entry in price_source.failures
                if span.counted_from <= entry["at"] < span.until
            ]
            if selected_failures:
                payload["price_source"] = selected_failures
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    async def analysis_v2_response(request: Request, *, hours: bool = False) -> Response:
        require_usage()

        from omnigent.usage.analysis_filters import AnalysisFilter
        from omnigent.usage.analysis_v2 import cached_analysis_v2

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        try:
            filters = AnalysisFilter.parse(request.query_params, time.time())
            if hours and filters.day is None:
                raise ValueError("Use one selection format")
            proxy_configured = (
                request_source is not None
                and owner in request_source.owners
                and bool(request_source.account_ids.get(owner))
            )
            requests_configured = (
                requests_store is not None and service.usage_enabled
            ) or proxy_configured
            raw_json = await asyncio.to_thread(
                cached_analysis_v2,
                service,
                owner,
                filters,
                evidence=evidence_service,
                hours_only=hours,
                requests_configured=requests_configured,
            )
            return Response(
                content=raw_json,
                media_type="application/json",
                headers={"Cache-Control": "private, no-store"},
            )
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise HTTPException(422, str(exc)) from None

    def requests_owner(request: Request) -> str:
        require_usage()
        if auth_provider is not None:
            user = auth_provider.get_user_id(request)
            if user is None and getattr(request.state, "api_key_scope_denied", False):
                raise HTTPException(403, "Usage scope required")
            if user is not None:
                return user
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    @router.post(
        "/me/usage/requests",
        response_model=UsageRequestIngestResult,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object"}}},
            }
        },
    )
    async def ingest_requests(request: Request) -> Response:
        owner = requests_owner(request)
        if owner == RESERVED_USER_LOCAL and (
            request.client is None
            or not bind_host_is_loopback(request.client.host)
            or any(
                name in request.headers for name in ("forwarded", "x-forwarded-for", "x-real-ip")
            )
        ):
            raise HTTPException(401, "Authentication required for usage push")
        if requests_store is None:
            raise HTTPException(503, "Usage storage unavailable; retry later")
        media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media != "application/json":
            raise HTTPException(415, "Expected application/json")
        encoding = request.headers.get("content-encoding", "").strip().lower()
        if encoding not in {"", "identity", "gzip"}:
            raise HTTPException(415, "Expected identity or gzip encoding")
        wire_bytes = 0
        body = bytearray()
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        try:
            async for chunk in request.stream():
                wire_bytes += len(chunk)
                if wire_bytes > requests_body_limit:
                    raise HTTPException(413, "Request body exceeds size limit")
                decoded = (
                    decoder.decompress(chunk, max(1, requests_body_limit + 1 - len(body)))
                    if decoder is not None
                    else chunk
                )
                body.extend(decoded)
                if len(body) > requests_body_limit or (
                    decoder is not None and decoder.unconsumed_tail
                ):
                    raise HTTPException(413, "Request body exceeds size limit")
            if decoder is not None:
                body.extend(decoder.flush(max(1, requests_body_limit + 1 - len(body))))
                if len(body) > requests_body_limit or decoder.unconsumed_tail:
                    raise HTTPException(413, "Request body exceeds size limit")
                if not decoder.eof or decoder.unused_data:
                    raise ValueError("Invalid gzip stream")
            payload = json.loads(bytes(body), parse_int=parse_usage_json_integer)
        except ClientDisconnect:
            _logger.warning("Request usage push disconnected after %d bytes", wire_bytes)
            raise HTTPException(499, "Usage upload disconnected") from None
        except HTTPException:
            raise
        except (ValueError, UnicodeDecodeError, RecursionError, zlib.error):
            raise HTTPException(422, "Malformed JSON or gzip payload") from None

        try:
            result = await asyncio.to_thread(
                ingest_usage_requests,
                requests_store,
                owner,
                payload,
                now=time.time(),
                retention_days=requests_retention_days,
                max_rows=requests_max_rows,
            )
        except UsageRequestsError as exc:
            raise HTTPException(exc.status_code, exc.detail) from None
        except (SQLAlchemyError, RuntimeError):
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        service.invalidate_read_cache(owner)
        return JSONResponse(
            result.model_dump(mode="json"),
            headers={"Cache-Control": "private, no-store"},
        )

    @router.get("/me/usage/requests", response_model=UsageRequestsView)
    async def read_usage_requests(
        request: Request,
        _hour: Annotated[int, Query(alias="hour")],
        _tz: Annotated[str, Query(alias="tz")] = "UTC",
        _account: AnalysisAccounts = None,
        _model: AnalysisModels = None,
        _host: AnalysisHosts = None,
        _agent: AnalysisAgents = None,
        _cursor: Annotated[
            str | None, Query(alias="cursor", max_length=MAX_USAGE_REQUEST_CURSOR_LENGTH)
        ] = None,
        _limit: Annotated[int, Query(alias="limit", ge=1, le=50)] = 8,
    ) -> Response:
        owner = requests_owner(request)
        try:
            view = await fetch_usage_requests(
                service,
                owner,
                request.query_params,
                request_source=request_source,
                now=time.time(),
                requests_store=requests_store,
                requests_retention_days=requests_retention_days,
            )
        except UsageRequestsError as exc:
            raise HTTPException(exc.status_code, exc.detail) from None
        except (SQLAlchemyError, RuntimeError):
            raise HTTPException(503, "Usage storage unavailable; retry later") from None
        return JSONResponse(
            view.model_dump(mode="json"),
            headers={"Cache-Control": "private, no-store"},
        )

    @router.get("/me/usage/projects")
    async def read_project_days(
        request: Request,
        from_day: Annotated[date, Query(alias="from")],
        to_day: Annotated[date, Query(alias="to")],
        project: Annotated[str | None, Query(max_length=64)] = None,
    ) -> Response:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if project_usage_store is None:
            raise HTTPException(404, "Project usage is unavailable")
        if not 0 <= (to_day - from_day).days < 31:
            raise HTTPException(422, "Select up to 31 UTC days")

        def read() -> dict[str, Any]:
            rows, truncated = project_usage_store.list_days(
                owner,
                project_id=project,
                from_day=from_day.isoformat(),
                to_day=to_day.isoformat(),
                limit=5000,
            )
            days: dict[tuple[str, str], dict[str, Any]] = {}
            for row in rows:
                day = days.setdefault(
                    (row.day_utc, row.project_id),
                    {
                        "day": row.day_utc,
                        "project_id": row.project_id,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                        "sessions": 0,
                    },
                )
                day["total_tokens"] += row.total_tokens
                day["cost_usd"] += row.cost_usd
                day["sessions"] += row.project_sessions
            if truncated and rows:
                # The last project/day may be split across the storage scan boundary.
                last = rows[-1]
                days.pop((last.day_utc, last.project_id), None)
            return {"days": list(reversed(days.values())), "truncated": truncated}

        return JSONResponse(
            await asyncio.to_thread(read), headers={"Cache-Control": "private, no-store"}
        )

    @router.get("/me/usage/analysis/hours", response_model=UsageAnalysisHoursView)
    async def read_analysis_hours(
        request: Request,
        _group: Annotated[AnalysisGroup, Query(alias="group")],
        _range: Annotated[AnalysisRange, Query(alias="range")],
        _day: Annotated[date, Query(alias="day")],
        _tz: Annotated[str, Query(alias="tz")] = "UTC",
        _account: AnalysisAccounts = None,
        _model: AnalysisModels = None,
        _host: AnalysisHosts = None,
        _agent: AnalysisAgents = None,
        _slot: Annotated[str | None, Query(alias="slot")] = None,
        _include: AnalysisIncludes = None,
    ) -> Response:
        return await analysis_v2_response(request, hours=True)

    @router.get("/me/usage/analysis", response_model=UsageAnalysisView | UsageAnalysisV2View)
    async def read_analysis(
        request: Request,
        range_key: Annotated[RangeKey, Query(alias="range")] = "d7",
        from_date: Annotated[date | None, Query(alias="from")] = None,
        to_date: Annotated[date | None, Query(alias="to")] = None,
        tz: str = "UTC",
        _account: AnalysisAccounts = None,
        pool: str | None = None,
        _model: AnalysisModels = None,
        card: str | None = None,
        dimension: Literal["account", "pool", "model", "card"] | None = None,
        selection: Annotated[str | None, Query(max_length=131072)] = None,
        share_model: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=512)]] | None, Query(max_length=64)
        ] = None,
        exclude: Annotated[list[str] | None, Query(max_length=256)] = None,
        include_previous: bool = False,
        chart_pool: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
        detail_pool: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
        group: AnalysisGroup | None = None,
        _day: Annotated[str | None, Query(alias="day")] = None,
        _slot: Annotated[str | None, Query(alias="slot")] = None,
        _host: AnalysisHosts = None,
        _agent: AnalysisAgents = None,
        _include: AnalysisIncludes = None,
    ) -> Response:
        """With group, v2 requires an explicit range and accepts repeated filters."""
        require_usage()
        from fastapi.responses import JSONResponse

        if group is not None:
            return await analysis_v2_response(request)

        account = _account[-1] if _account else None
        model = _model[-1] if _model else None
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if chart_pool is not None and not account:
            raise HTTPException(422, "Pool usage chart requires an account")
        if detail_pool is not None and not account:
            raise HTTPException(422, "Pool usage details require an account")
        try:
            keys = json.loads(selection) if selection is not None else []
            if dimension is not None and any(
                item is not None for item in (account, pool, model, card)
            ):
                raise ValueError("Use one selection format")
            if (
                not isinstance(keys, list)
                or len(keys) > 256
                or not all(isinstance(key, str) and len(key) <= 512 for key in keys)
            ):
                raise ValueError("Invalid selection")
            baseline = (
                await asyncio.to_thread(service.pricing_store.read, owner)
                if service.pricing_store is not None
                else None
            )
            cohort = None
            if dimension == "account":
                cohort = set(keys)
            elif dimension == "pool":
                pairs = [json.loads(key) for key in keys]
                if not all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and all(isinstance(part, str) for part in pair)
                    for pair in pairs
                ):
                    raise ValueError("Invalid pool selection")
                cohort = {pair[0] for pair in pairs}
            elif dimension == "card":
                cohort = (
                    {purchase.parent for purchase in baseline.cards if purchase.id in keys}
                    if baseline is not None
                    else set()
                )
            if cohort is not None:
                cohort -= set(exclude or [])
            view = await asyncio.to_thread(
                service.analysis,
                owner,
                range_key=range_key,
                from_date=from_date,
                to_date=to_date,
                tz=tz,
                account=account,
                account_ids=cohort,
                **({"detail_pool": detail_pool} if detail_pool is not None else {}),
            )
            prior = None
            if range_key != "d90" and (
                include_previous
                or baseline is not None
                or dimension is not None
                or chart_pool is not None
            ):
                prior = await asyncio.to_thread(
                    service.analysis,
                    owner,
                    range_key=range_key,
                    from_date=from_date,
                    to_date=to_date,
                    tz=tz,
                    account=account,
                    account_ids=cohort,
                    now=view.generated_at,
                    previous=True,
                    **({"detail_pool": detail_pool} if detail_pool is not None else {}),
                )
            if include_previous:
                view.previous = prior
            if baseline is not None:
                from fastapi.encoders import jsonable_encoder

                from omnigent.usage.pricing_projection import compare_periods, value_usage

                if evidence_service is not None:
                    await asyncio.to_thread(evidence_service.attach_prices, owner, view)
                projection = await asyncio.to_thread(
                    value_usage, view, baseline, pool=pool, model=model, card_id=card
                )
                if prior is not None:
                    if evidence_service is not None:
                        await asyncio.to_thread(evidence_service.attach_prices, owner, prior)
                    previous_values = await asyncio.to_thread(
                        value_usage, prior, baseline, pool=pool, model=model, card_id=card
                    )
                    projection["previous"] = previous_values
                    projection["comparison"] = compare_periods(projection, previous_values)
                else:
                    projection["comparison"] = {"reason": "no_previous_period_for_d90"}
                view.pricing = jsonable_encoder(projection)
            if service.quota_closing_store is not None:
                view.quota_closings = await asyncio.to_thread(
                    service.quota_closing_store.read,
                    owner,
                    int(view.span.counted_from),
                    int(view.span.until),
                    as_of=int(view.generated_at),
                )
                relations = (
                    await asyncio.to_thread(service.pool_store.read_map, owner)
                    if service.pool_store is not None
                    else {}
                )
                for closing in view.quota_closings:
                    relation = relations.get(closing["account_id"])
                    closing["parent_account_id"] = (
                        relation.parent_account_id if relation else closing["account_id"]
                    )
                    closing["pool_id"] = relation.pool_id if relation else None
                if account is not None:
                    view.quota_closings = [
                        item for item in view.quota_closings if item["account_id"] == account
                    ]
            if dimension is not None:
                from fastapi.encoders import jsonable_encoder

                from omnigent.usage.analysis_presentation import present_analysis
                from omnigent.usage.pricing import PricingBaseline

                view.presentation = jsonable_encoder(
                    await asyncio.to_thread(
                        present_analysis,
                        view,
                        prior,
                        baseline or PricingBaseline(),
                        dimension=dimension,
                        keys=keys,
                        excluded=set(exclude or []),
                        share_models=set(share_model) if share_model is not None else None,
                    )
                )
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid usage range, timezone or selection") from None
        omit = {"pool_chart", "pool_activity"} if detail_pool is None else {"pool_chart"}
        payload = view.model_dump(
            mode="json", exclude={**dict.fromkeys(omit, True), "previous": omit}
        )
        if chart_pool is not None and account is not None:
            from omnigent.usage.usage_chart import pool_usage_chart

            payload["pool_chart"] = pool_usage_chart(view, prior, account, chart_pool)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @router.get("/me/usage/price-source", response_model=PriceSourceStatus)
    async def read_price_source(request: Request) -> dict[str, Any]:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if price_source is None:
            raise HTTPException(503, "Price source is unavailable")
        can_edit = (
            auth_provider is None
            or service.permissions is None
            or effective_admin(await asyncio.to_thread(service.permissions.is_admin, owner))
        )
        return {**price_source.status(), "can_edit": can_edit}

    @router.put("/me/usage/price-source", response_model=PriceSourceStatus)
    async def write_price_source(request: Request, body: PriceSourceSelection) -> dict[str, Any]:
        require_usage()
        from omnigent.server.routes.default_policies import _require_admin

        await _require_admin(
            request, auth_provider, service.permissions if auth_provider is not None else None
        )
        if price_source is None:
            raise HTTPException(503, "Price source is unavailable")
        try:
            saved_source = await price_source.select(body)
            if price_source.on_prices_changed is None:
                service.invalidate_read_cache(None)
            return {**saved_source, "can_edit": True}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except (OSError, SQLAlchemyError):
            raise HTTPException(503, "Price source could not be saved") from None

    @router.get("/me/usage/models")
    async def read_models(
        request: Request,
        account: str,
        range_key: Annotated[RangeKey, Query(alias="range")] = "d7",
        from_date: Annotated[date | None, Query(alias="from")] = None,
        to_date: Annotated[date | None, Query(alias="to")] = None,
        tz: str = "UTC",
        host_id: str | None = None,
    ) -> dict[str, Any]:
        require_usage()
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        from omnigent.server.usage_models import usage_models

        try:
            return await asyncio.to_thread(
                usage_models,
                service,
                model_catalogs,
                owner,
                account,
                host_id=host_id,
                range_key=range_key,
                from_date=from_date,
                to_date=to_date,
                tz=tz,
            )
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid usage range or timezone") from None
        except LookupError:
            raise HTTPException(404, "Usage account not found") from None

    @router.get("/sessions/{session_id}/agent-quota", include_in_schema=False)
    async def session_quota(request: Request, session_id: str) -> Response:
        from fastapi.responses import JSONResponse

        user = require_user(request, auth_provider)
        await require_access(
            user, session_id, LEVEL_READ, service.permissions, service.conversations
        )
        conversation = await asyncio.to_thread(service.conversations.get_conversation, session_id)
        if conversation is None:
            raise HTTPException(404, "Session not found")
        from omnigent.server.session_choice import peek_state_for
        from omnigent.server.session_choice_runtime import resolved_pool_state_for_session
        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.session_quota_reads import session_quota_reads

        requester = user or RESERVED_USER_LOCAL
        choice_state = peek_state_for(request.app)
        with session_quota_reads():
            pool_state_override = None
            if choice_state is not None:
                owner = await asyncio.to_thread(
                    collab_owner_for, conversation, service.conversations, service.permissions
                )
                host_row = (
                    await asyncio.to_thread(service.host_store.get_host, conversation.host_id)
                    if service.host_store is not None and conversation.host_id
                    else None
                )
                detail_visible = requester == owner or (
                    host_row is not None and getattr(host_row, "user_id", None) == requester
                )
                if detail_visible:
                    pool_state_override = await resolved_pool_state_for_session(
                        request.app,
                        conversation,
                        owner=owner,
                    )

            payload = await asyncio.to_thread(
                service.payload,
                conversation,
                requester_id=requester,
                agent_store=getattr(request.app.state, "agent_store", None),
                agent_cache=getattr(request.app.state, "agent_cache", None),
                choice_state=choice_state,
                pool_state=pool_state_override,
                include_pool_state=True,
            )
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    return router
