"""Source evidence receipts, freshness and opaque event pagination."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.errors import OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostConnection
from omnigent.stores.usage_evidence_store import EVIDENCE_TABLES, UsageEvidenceStore
from omnigent.stores.usage_hours_store import UsageHoursStore
from omnigent.stores.usage_requests_store import UsageRequestsStore
from omnigent.usage.contract import UsageAnalysisView
from omnigent.usage.evidence import EvidenceBody, Rejected, SourceEvent, SourceStatus
from omnigent.usage.prices import PriceAliases, PriceEstimate, PriceEvidence, aggregate_prices
from omnigent.usage.ranges import RangeKey, range_spans
from omnigent.usage.source_events import change_event_id, report_log_event
from omnigent.usage.speed import aggregate_speed

logger = logging.getLogger(__name__)


def run_usage_cleanup(**operations: Callable[[], object]) -> dict[str, object]:
    """Attempt every cleanup, then retry failed operations once."""
    results: dict[str, object] = {}
    retry = {}
    for name, operation in operations.items():
        try:
            results[name] = operation()
        except (SQLAlchemyError, OmnigentError, RuntimeError) as exc:
            retry[name] = exc

    failures = []
    for name, first_error in retry.items():
        try:
            results[name] = operations[name]()
        except (SQLAlchemyError, OmnigentError, RuntimeError) as exc:
            exc.add_note(f"Usage cleanup failed for {name}")
            if exc is not first_error:
                exc.__cause__ = first_error
            failures.append(exc)
    if failures:
        raise ExceptionGroup("Usage cleanup failed", failures)
    return results


class UsageEvidenceService:
    def __init__(
        self,
        store: UsageEvidenceStore,
        retention_days: int = 400,
        *,
        hours_store: UsageHoursStore | None = None,
        requests_store: UsageRequestsStore | None = None,
        requests_retention_days: int = 90,
        on_prices_changed: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.retention_days = retention_days
        self.hours_store = hours_store
        self.requests_store = requests_store
        self.requests_retention_days = requests_retention_days
        self.on_prices_changed = on_prices_changed

    def host_connection(self, conn: HostConnection, connected: bool) -> None:
        with workspace_scope(conn.workspace_id):
            self.report_events(
                conn.owner or RESERVED_USER_LOCAL,
                [
                    SourceEvent.model_validate(
                        {
                            "specversion": "1.0",
                            "id": change_event_id(),
                            "source": f"host:{conn.host_id}",
                            "type": "connection",
                            "severity": "recover" if connected else "error",
                            "time": datetime.now(UTC).isoformat(),
                            "data": {"host": conn.hello.name},
                        }
                    )
                ],
            )

    def import_report_logs(self) -> None:
        for workspace, owner in self.store.report_log_scopes():
            with workspace_scope(workspace):
                for key, record in self.store.sessions.read(owner).items():
                    if key.startswith("usage.account."):
                        account = record.get("account_id") or key.removeprefix("usage.account.")
                        self.report_events(
                            owner,
                            [
                                event
                                for entry in record.get("report_log", [])
                                if (event := report_log_event(account, entry)) is not None
                            ],
                        )

    def load_price_index(
        self, owner: str, start: int, until: float
    ) -> dict[tuple[str, int, str], PriceEstimate]:
        """Load one owner window's stored price evidence in a single query."""
        rows, _ = self.store.read_prices(owner, start, until, keys=None, include_aliases=False)
        index: dict[tuple[str, int, str], PriceEstimate] = {}
        for row in rows:
            if row["state"] is None:
                continue
            index[(row["account_id"], row["hour_utc"], row["model"])] = (
                PriceEstimate.model_validate({key: row[key] for key in PriceEstimate.model_fields})
            )
        return index

    def attach_prices(
        self,
        owner: str,
        view: UsageAnalysisView,
        *,
        bounded: bool = False,
        price_index: dict[tuple[str, int, str], PriceEstimate] | None = None,
    ) -> None:
        """Join exact account/hour/model evidence without relabelling native history."""
        if bounded and not view.rows:
            return
        if price_index is None:
            start = min(row.hour for row in view.rows) if bounded else int(view.span.counted_from)
            until = max(row.hour for row in view.rows) + 3600 if bounded else view.span.until
            keys = (
                {(row.account_id, row.hour, row.model) for row in view.rows} if bounded else None
            )
            # Large windows exceed a single tuple IN batch anyway; fetch the span in one query.
            if keys is not None and len(keys) > 250:
                keys = None
            rows, _ = self.store.read_prices(
                owner,
                start,
                until,
                keys=keys,
                include_aliases=not bounded,
            )
            prices = {
                (row["account_id"], row["hour_utc"], row["model"]): PriceEstimate.model_validate(
                    {key: row[key] for key in PriceEstimate.model_fields}
                )
                for row in rows
                if row["state"] is not None
            }
        else:
            prices = price_index
        cohorts = Counter(
            (row.account_id, row.hour, row.model) for row in view.rows if row.contributes_usage
        )
        for row in view.rows:
            estimate = prices.get((row.account_id, row.hour, row.model))
            if estimate is not None:
                if cohorts[(row.account_id, row.hour, row.model)] > 1:
                    # Hour-wide evidence cannot be split across host/basis buckets.
                    estimate = estimate.model_copy(
                        update={"missing": [*estimate.missing, "ambiguous_hour_cohort"]}
                    )
                row.price_estimate = estimate

    def report_sources(self, owner: str, body: EvidenceBody) -> dict[str, Any]:
        rows = []
        skipped = []
        cutoff = now_epoch() - self.retention_days * 86400
        for index, raw in enumerate(body.sources):
            try:
                row = SourceStatus.model_validate(raw)
            except ValidationError:
                skipped.append({"section": "sources", "index": index, "reason": "invalid_value"})
                continue
            if row.observed_at is not None and row.observed_at < cutoff:
                skipped.append({"section": "sources", "index": index, "reason": "out_of_range"})
                continue
            rows.append(row)
        prices = []
        aliases = []
        for section, raws, schema, target in (
            ("prices", body.prices, PriceEvidence, prices),
            ("price_aliases", body.price_aliases, PriceAliases, aliases),
        ):
            for index, raw in enumerate(raws):
                try:
                    row = schema.model_validate(raw)
                except ValidationError:
                    skipped.append({"section": section, "index": index, "reason": "invalid_value"})
                    continue
                stamp = row.hour if isinstance(row, PriceEvidence) else row.observed_at
                if stamp is not None and (
                    stamp < cutoff
                    or (isinstance(row, PriceEvidence) and stamp + 3600 > now_epoch())
                ):
                    skipped.append({"section": section, "index": index, "reason": "out_of_range"})
                    continue
                target.append(row)
        if prices or aliases:
            self.store.upsert_prices(owner, prices, aliases)
            if self.on_prices_changed is not None:
                self.on_prices_changed(owner)
        applied = self.store.upsert_status(owner, rows) if rows else 0
        return {
            "applied": {"prices": len(prices), "price_aliases": len(aliases), "sources": applied},
            "skipped": skipped,
        }

    def report_events(
        self, owner: str, entries: Sequence[SourceEvent | Rejected]
    ) -> dict[str, Any]:
        now = now_epoch()
        events = []
        rejected = []
        for index, entry in enumerate(entries):
            if isinstance(entry, Rejected):
                rejected.append(entry.model_dump())
                continue
            reason = None
            if entry.time_utc < now - self.retention_days * 86400:
                reason = "out_of_range"
            elif entry.time_utc > now + 300:
                reason = "future_time"
            if reason:
                rejected.append({"index": index, "reason": reason})
            else:
                events.append(entry)
        result = (
            self.store.insert_events(owner, events) if events else {"accepted": 0, "duplicates": 0}
        )
        return dict(result, rejected=rejected)

    def read_prices(
        self,
        owner: str,
        range_key: RangeKey = "h24",
        tz: str = "UTC",
        account: str | None = None,
        model: str | None = None,
        detail: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> dict[str, Any]:
        if range_key == "period":
            raise ValueError("Invalid price range")
        now = now_epoch()
        try:
            span, _ = range_spans(
                range_key, now, ZoneInfo(tz), from_date=from_date, to_date=to_date
            )
        except KeyError:
            raise ValueError("Invalid timezone") from None
        rows, aliases = self.store.read_prices(
            owner, span.counted_from, span.until, account, model
        )
        return {
            "generated_at": now,
            "range": range_key,
            "span": {
                "requested_from": span.requested_from,
                "counted_from": span.counted_from,
                "until": span.until,
                "approx": span.approx,
            },
            "rows": aggregate_prices(rows, detail == "hours"),
            "aliases": aliases,
        }

    def read_speed(
        self,
        owner: str,
        range_key: RangeKey = "h24",
        tz: str = "UTC",
        account: str | None = None,
        model: str | None = None,
        by: str = "model",
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> dict[str, Any]:
        if range_key == "period" or by not in {"model", "account"}:
            raise ValueError("Invalid speed range or grouping")
        now = now_epoch()
        try:
            span, _ = range_spans(
                range_key, now, ZoneInfo(tz), from_date=from_date, to_date=to_date
            )
        except KeyError:
            raise ValueError("Invalid timezone") from None
        points = self.store.read_speed(owner, span.counted_from, span.until, account, model)
        return {
            "generated_at": now,
            "range": range_key,
            "span": {
                "requested_from": span.requested_from,
                "counted_from": span.counted_from,
                "until": span.until,
                "approx": span.approx,
            },
            "rows": aggregate_speed(points, by),
            "last_received_at": max((p["updated_at"] for p in points), default=None),
        }

    def read_sources(self, owner: str, account: str | None = None) -> dict[str, Any]:
        now = now_epoch()
        rows = self.store.read_sources(owner, account)
        for row in rows:
            row["current"] = None if row["fresh_until"] is None else now < row["fresh_until"]
        return {"generated_at": now, "sources": rows}

    def read_events(
        self,
        owner: str,
        account: str | None = None,
        source: str | None = None,
        severity: str | None = None,
        before: str | None = None,
        limit: int = 50,
        kind: str | None = None,
    ) -> dict[str, Any]:
        cursor = None
        if before is not None:
            try:
                decoded = json.loads(base64.b64decode(before, altchars=b"-_", validate=True))
                if (
                    not isinstance(decoded, list)
                    or len(decoded) != 3
                    or type(decoded[0]) is not int
                    or not 0 <= decoded[0] <= 253402300799
                    or any(
                        not isinstance(key, str) or not key or len(key) > 128
                        for key in decoded[1:]
                    )
                ):
                    raise ValueError()
                cursor = (decoded[0], decoded[1], decoded[2])
            except (ValueError, TypeError, UnicodeError):
                raise ValueError("Invalid event cursor") from None
        rows, oldest, stored = self.store.read_events(
            owner,
            account=account,
            source=source,
            severity=severity,
            before=cursor,
            limit=limit,
            kind=kind,
        )
        next_before = None
        if len(rows) > limit:
            row = rows[limit - 1]
            next_before = base64.urlsafe_b64encode(
                json.dumps([row["time"], row["source"], row["id"]], separators=(",", ":")).encode()
            ).decode()
        events = []
        for row in rows[:limit]:
            row["episode"] = None
            if row["severity"] in {"error", "warn", "recover"}:
                neighbor = self.store.event_neighbor(
                    owner, row, after=row["severity"] != "recover"
                )
                if row["severity"] == "recover":
                    if neighbor is not None and neighbor["severity"] in {"error", "warn"}:
                        continue
                elif neighbor is not None and neighbor["severity"] == "recover":
                    row["episode"] = {
                        "recovered_at": neighbor["time"],
                        "recover_event_id": neighbor["id"],
                        "duration_s": max(0, neighbor["time"] - row["time"]),
                    }
            events.append(row)
        return {
            "generated_at": now_epoch(),
            "events": events,
            "next_before": next_before,
            "earliest_time": oldest,
            "stored": stored,
            "history_complete": False,
        }

    def prune(self) -> None:
        now = now_epoch()
        cutoff = now - self.retention_days * 86400
        requests_cutoff = now - self.requests_retention_days * 86400

        def prune_hours() -> None:
            while self.hours_store is not None and self.hours_store.prune_hours(now):
                pass

        def prune_requests() -> None:
            while (
                self.requests_store is not None
                and self.requests_store.prune_requests(cutoff_epoch=requests_cutoff).selected
            ):
                # A full batch may have been refreshed between selection and deletion.
                pass

        run_usage_cleanup(
            evidence=lambda: self.store.prune(
                {table.__tablename__: cutoff for table in EVIDENCE_TABLES}
            ),
            hours=prune_hours,
            requests=prune_requests,
        )

    async def run_retention(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.prune)
            except Exception:
                logger.exception("Usage evidence retention failed")
            await asyncio.sleep(86400)
