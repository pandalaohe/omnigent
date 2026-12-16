"""Durable observation, arrangement and delivery state for project checks."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.check_handback_models import (
    SqlCheckHandbackCase as Case,
)
from omnigent.db.check_handback_models import (
    SqlCheckHandbackDefault as Default,
)
from omnigent.db.check_handback_models import (
    SqlCheckHandbackDelivery as Delivery,
)
from omnigent.db.check_handback_models import (
    SqlCheckHandbackWatch as Watch,
)
from omnigent.db.db_models import (
    SqlConversation,
    SqlProject,
    SqlProjectShare,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.check_handback_models import (
    FAILURES,
    MAX_DELIVERY_CHECKS,
    Arrangement,
    CheckObservation,
    Source,
    stable_id,
)

_LEASE_SECONDS = 120
_POLL_SECONDS = 120


@dataclass(frozen=True)
class CheckDelivery:
    id: str
    lease: str
    owner: str | None
    project_id: str
    checks: list[dict[str, Any]]
    recovering: bool


def _case(row: Case) -> dict[str, Any]:
    return {
        "id": row.id,
        "version": row.version,
        "source": row.source,
        "original_session_id": row.original_session_id,
        "status": row.status,
        "reason": row.reason,
        "due_at": row.due_at,
        "target_session_id": row.target_session_id,
        "arrangement": row.arrangement,
        "allow_cold": row.allow_cold,
        "source_key": row.source_key,
        "location": row.location,
        **row.observation,
    }


def _watch(row: Watch) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "owner": row.owner_id,
        "original_session_id": row.original_session_id,
        "sequence": row.sequence,
        "url": row.url,
        "reason": row.reason,
    }


def _project(db: Session, project_id: str, owner: str | None) -> SqlProject:
    row = db.get(SqlProject, (current_workspace_id(), project_id), with_for_update=True)
    if row is None or row.user_id != owner or row.archived_at is not None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return row


def _scoped(model: Any, project_id: str, owner: str | None) -> Any:
    return select(model).where(
        model.workspace_id == current_workspace_id(),
        model.project_id == project_id,
        model.owner_id == owner,
    )


def _default(db: Session, project_id: str, source: str) -> Default | None:
    return db.get(
        Default,
        {"workspace_id": current_workspace_id(), "project_id": project_id, "source": source},
    )


def _set_default(
    db: Session, project_id: str, owner: str | None, source: str, arrangement: Arrangement | None
) -> None:
    row = _default(db, project_id, source)
    if arrangement is None:
        if row is not None:
            db.delete(row)
        return
    value = arrangement.model_dump()
    if row is None:
        db.add(Default(project_id=project_id, owner_id=owner, source=source, arrangement=value))
    else:
        row.owner_id = owner
        row.arrangement = value


def _schedule(row: Case, arrangement: Arrangement | None, now: int) -> None:
    row.arrangement = arrangement.model_dump() if arrangement is not None else None
    row.status = "pending"
    row.pending_settlement = None
    row.reason = None
    row.updated_at = now
    row.due_at = None
    row.group_key = None
    row.delivery_id = None
    row.allow_cold = False
    if arrangement is None:
        return
    row.status = "scheduled"
    due_at = arrangement.due_at(now)
    row.due_at = due_at
    if arrangement.mode == "now":
        row.group_key = stable_id(row.id, row.version, "now")
        return
    destination = arrangement.parent_session_id or (
        row.original_session_id if arrangement.target == "original" else "project"
    )
    row.group_key = stable_id(
        row.project_id,
        row.owner_id or "",
        arrangement.target,
        destination,
        row.location,
        row.observation["revision"],
        due_at,
    )


class CheckHandbackStore:
    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._read = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.check_handback"
        )
        self._write = make_named_managed_session_maker(
            engine, immediate=True, query_name_prefix="omnigent.check_handback"
        )

    def inbox(self, project_id: str, owner: str | None) -> dict[str, Any]:
        with self._read("inbox") as db:
            cases = _scoped(Case, project_id, owner).order_by(Case.updated_at.desc(), Case.id)
            active = cases.where(Case.status.in_(("pending", "scheduled", "delivering", "held")))
            history = cases.where(
                Case.status.in_(("queued", "delivered", "unconfirmed", "superseded", "resolved")),
                Case.observation["outcome"].as_string().in_(FAILURES),
            )
            failures = [
                _case(row)
                for query in (active.limit(100), history.limit(30))
                for row in db.scalars(query)
                if row.observation["outcome"] in FAILURES
            ]
            return {
                "checks": failures,
                "defaults": {
                    row.source: row.arrangement
                    for row in db.scalars(_scoped(Default, project_id, owner))
                },
                "watches": [
                    _watch(row) for row in db.scalars(_scoped(Watch, project_id, owner).limit(25))
                ],
            }

    def observe(
        self,
        project_id: str,
        owner: str | None,
        source: Source,
        source_key: str,
        location: str,
        observation: CheckObservation,
        now: int,
        *,
        watch_sequence: int | None = None,
    ) -> dict[str, Any] | None:
        logical_key = stable_id(source_key, observation.check_key)
        case_id = stable_id(logical_key, observation.revision, observation.attempt)

        def write(db: Session) -> dict[str, Any] | None:
            _project(db, project_id, owner)
            if watch_sequence is not None:
                watch = db.scalar(_scoped(Watch, project_id, owner).where(Watch.id == source_key))
                if watch is None or watch.sequence != watch_sequence:
                    return None
            latest = db.scalar(
                _scoped(Case, project_id, owner)
                .where(Case.logical_key == logical_key)
                .order_by(Case.sequence.desc())
                .limit(1)
            )
            if latest is not None and latest.sequence >= observation.sequence:
                return _case(latest) if latest.id == case_id else None
            found = db.get(
                Case,
                {"workspace_id": current_workspace_id(), "project_id": project_id, "id": case_id},
            )
            if found is not None and latest is not None and found.id != latest.id:
                return None
            if (
                latest is not None
                and latest.id != case_id
                and latest.status not in ("queued", "delivered", "unconfirmed")
            ):
                self._settle_observation(db, latest, "superseded", now)
            values = observation.model_dump()
            failure = observation.outcome in FAILURES
            if found is not None:
                was_failure = found.observation["outcome"] in FAILURES
                found.sequence = observation.sequence
                if found.status in ("queued", "delivered", "unconfirmed"):
                    return _case(found)
                if found.observation["outcome"] == observation.outcome:
                    return _case(found)
                if was_failure and not failure:
                    self._settle_observation(db, found, "resolved", now)
                    # Keep the red evidence visible in history once it has been resolved.
                    return _case(found)
                if was_failure and self._admitted(db, found):
                    # Preserve the admitted evidence until we know whether it reached the target.
                    return _case(found)
                found.observation = values
                found.version += 1
                found.updated_at = now
            else:
                found = Case(
                    project_id=project_id,
                    owner_id=owner,
                    id=case_id,
                    source=source,
                    source_key=source_key,
                    logical_key=logical_key,
                    sequence=observation.sequence,
                    original_session_id=observation.original_session_id,
                    observation=values,
                    location=location,
                    updated_at=now,
                    version=1,
                    allow_cold=False,
                    status="resolved",
                )
                db.add(found)
                was_failure = False
            if failure and not was_failure:
                default = _default(db, project_id, source)
                arrangement = (
                    Arrangement.model_validate(default.arrangement)
                    if default is not None and default.owner_id == owner
                    else None
                )
                _schedule(found, arrangement, now)
            return _case(found)

        return run_write_transaction(self._write, "observe", write)

    @staticmethod
    def _admitted(db: Session, row: Case) -> bool:
        if not row.delivery_id:
            return False
        delivery = db.get(
            Delivery,
            {
                "workspace_id": row.workspace_id,
                "project_id": row.project_id,
                "id": row.delivery_id,
            },
        )
        return delivery is not None and delivery.admitted and delivery.state == "delivering"

    def _settle_observation(self, db: Session, row: Case, status: str, now: int) -> None:
        if self._admitted(db, row):
            row.pending_settlement = status
            return
        row.status = status
        row.reason = None
        row.pending_settlement = None
        row.version += 1
        row.updated_at = now

    def arrange(
        self,
        project_id: str,
        owner: str | None,
        case_id: str,
        version: int,
        arrangement: Arrangement | None,
        save_default: bool,
        now: int,
        *,
        wake: bool = False,
    ) -> dict[str, Any]:
        def write(db: Session) -> dict[str, Any]:
            _project(db, project_id, owner)
            row = self._case_for_edit(db, project_id, owner, case_id, version)
            if wake and (row.status != "held" or row.reason != "cold_original"):
                raise OmnigentError(
                    "The original session is not awaiting wake consent", code=ErrorCode.CONFLICT
                )
            row.version += 1
            _schedule(
                row, Arrangement(mode="now", target="original") if wake else arrangement, now
            )
            row.allow_cold = wake
            if save_default:
                _set_default(db, project_id, owner, row.source, arrangement)
            return _case(row)

        return run_write_transaction(self._write, "arrange", write)

    @staticmethod
    def _case_for_edit(
        db: Session, project_id: str, owner: str | None, case_id: str, version: int
    ) -> Case:
        row = db.scalar(_scoped(Case, project_id, owner).where(Case.id == case_id))
        if row is None:
            raise OmnigentError("Check not found", code=ErrorCode.NOT_FOUND)
        if row.version != version or row.status not in (
            "pending",
            "scheduled",
            "held",
            "delivering",
        ):
            raise OmnigentError(
                "The check changed. Refresh before arranging it.", code=ErrorCode.CONFLICT
            )
        if row.delivery_id:
            receipt = db.scalar(
                _scoped(Delivery, project_id, owner).where(Delivery.id == row.delivery_id)
            )
            if receipt is not None and receipt.admitted and row.status == "delivering":
                raise OmnigentError("The delivery is already being sent", code=ErrorCode.CONFLICT)
        return row

    def set_default(
        self, project_id: str, owner: str | None, source: Source, arrangement: Arrangement | None
    ) -> None:
        def write(db: Session) -> None:
            _project(db, project_id, owner)
            _set_default(db, project_id, owner, source, arrangement)

        run_write_transaction(self._write, "default", write)

    def add_watch(
        self, project_id: str, owner: str | None, session_id: str, url: str, now: int
    ) -> str:
        def write(db: Session) -> str:
            _project(db, project_id, owner)
            watch = db.scalar(_scoped(Watch, project_id, owner).where(Watch.url == url))
            if watch is not None:
                if watch.original_session_id != session_id:
                    raise OmnigentError(
                        "This pull request is already watched in this project",
                        code=ErrorCode.CONFLICT,
                    )
                return watch.id
            if len(db.scalars(_scoped(Watch, project_id, owner).limit(25)).all()) >= 25:
                raise OmnigentError(
                    "Remove a watch before adding another", code=ErrorCode.CONFLICT
                )
            watch_id = uuid.uuid4().hex
            db.add(
                Watch(
                    project_id=project_id,
                    owner_id=owner,
                    original_session_id=session_id,
                    id=watch_id,
                    url=url,
                    sequence=0,
                    next_poll=now,
                )
            )
            return watch_id

        return run_write_transaction(self._write, "add_watch", write)

    def watch(self, project_id: str, owner: str | None, watch_id: str) -> dict[str, Any] | None:
        with self._read("watch") as db:
            row = db.scalar(_scoped(Watch, project_id, owner).where(Watch.id == watch_id))
            return _watch(row) if row is not None else None

    def remove_watch(self, project_id: str, owner: str | None, watch_id: str, now: int) -> None:
        def write(db: Session) -> None:
            _project(db, project_id, owner)
            row = db.scalar(_scoped(Watch, project_id, owner).where(Watch.id == watch_id))
            if row is not None:
                self._settle_source(db, project_id, owner, watch_id, None, now)
                db.delete(row)

        run_write_transaction(self._write, "remove_watch", write)

    def _settle_source(
        self,
        db: Session,
        project_id: str,
        owner: str | None,
        watch_id: str,
        head: str | None,
        now: int,
        *,
        current_keys: frozenset[str] | None = None,
    ) -> None:
        rows = db.scalars(
            _scoped(Case, project_id, owner).where(
                Case.source_key == watch_id,
                Case.status.in_(("pending", "scheduled", "held", "delivering")),
            )
        )
        for row in rows:
            if row.observation["revision"] != head or (
                current_keys is not None and row.observation["check_key"] not in current_keys
            ):
                self._settle_observation(db, row, "superseded", now)

    def finish_watch(
        self,
        watch: dict[str, Any],
        head: str | None,
        reason: str | None,
        now: int,
        *,
        closed: bool = False,
        current_keys: frozenset[str] | None = None,
    ) -> None:
        project_id, owner = watch["project_id"], watch["owner"]

        def write(db: Session) -> None:
            _project(db, project_id, owner)
            row = db.scalar(_scoped(Watch, project_id, owner).where(Watch.id == watch["id"]))
            if row is None or row.sequence != watch["sequence"]:
                return
            if closed or head is not None:
                self._settle_source(
                    db, project_id, owner, row.id, head, now, current_keys=current_keys
                )
            row.reason = reason
            if head is not None:
                row.revision = head
            if closed:
                row.next_poll = 2**62

        run_write_transaction(self._write, "finish_watch", write)

    def due_watches(self, now: int, *, limit: int = 12) -> list[tuple[int, str, str | None, str]]:
        with self._read("due_watches") as db:
            return list(
                db.execute(
                    select(Watch.workspace_id, Watch.project_id, Watch.owner_id, Watch.id)
                    .join(
                        SqlProject,
                        (Watch.workspace_id == SqlProject.workspace_id)
                        & (Watch.project_id == SqlProject.id),
                    )
                    .where(Watch.next_poll <= now, SqlProject.archived_at.is_(None))
                    .order_by(Watch.next_poll, Watch.id)
                    .limit(limit)
                ).tuples()
            )

    def claim_watch(
        self, project_id: str, owner: str | None, watch_id: str, now: int
    ) -> dict[str, Any] | None:
        def write(db: Session) -> dict[str, Any] | None:
            _project(db, project_id, owner)
            row = db.scalar(
                _scoped(Watch, project_id, owner).where(
                    Watch.id == watch_id, Watch.next_poll <= now
                )
            )
            if row is None:
                return None
            row.sequence += 1
            row.next_poll = now + _POLL_SECONDS
            return _watch(row)

        return run_write_transaction(self._write, "claim_watch", write)

    def due_deliveries(
        self, now: int, *, limit: int = 24
    ) -> list[tuple[int, str, str | None, str]]:
        with self._read("due_deliveries") as db:
            recoveries = (
                select(Delivery.workspace_id, Delivery.project_id, Delivery.owner_id, Delivery.id)
                .join(
                    SqlProject,
                    (Delivery.workspace_id == SqlProject.workspace_id)
                    & (Delivery.project_id == SqlProject.id),
                )
                .where(
                    Delivery.state == "delivering",
                    Delivery.lease_until <= now,
                    SqlProject.archived_at.is_(None),
                )
            )
            pending = (
                select(Case.workspace_id, Case.project_id, Case.owner_id, Case.group_key)
                .join(
                    SqlProject,
                    (Case.workspace_id == SqlProject.workspace_id)
                    & (Case.project_id == SqlProject.id),
                )
                .where(
                    Case.status == "scheduled",
                    Case.due_at <= now,
                    Case.group_key.is_not(None),
                    SqlProject.archived_at.is_(None),
                )
            )
            return list(db.execute(recoveries.union(pending).limit(limit)).tuples())

    def claim(
        self, project_id: str, owner: str | None, group_key: str, now: int
    ) -> CheckDelivery | None:
        def write(db: Session) -> CheckDelivery | None:
            _project(db, project_id, owner)
            existing = db.scalar(
                _scoped(Delivery, project_id, owner).where(Delivery.id == group_key)
            )
            lease = uuid.uuid4().hex
            if existing is not None and existing.state == "delivering":
                if existing.lease_until > now:
                    return None
                existing.lease, existing.lease_until = lease, now + _LEASE_SECONDS
                if not existing.admitted:
                    checks = self._claim_value(db, existing).checks
                    existing.members = {
                        row["id"]: row["version"]
                        for row in checks
                        if row["status"] == "delivering"
                        and row["version"] == existing.members[row["id"]]
                    }
                    if not existing.members:
                        existing.state = "superseded"
                        return None
                return self._claim_value(db, existing)
            rows = list(
                db.scalars(
                    _scoped(Case, project_id, owner)
                    .where(
                        Case.group_key == group_key, Case.status == "scheduled", Case.due_at <= now
                    )
                    .order_by(Case.updated_at, Case.id)
                )
            )
            if not rows:
                return None
            selected = rows[:MAX_DELIVERY_CHECKS] if existing is None else []
            for row in rows[len(selected) :]:
                assert row.arrangement is not None
                row.version += 1
                _schedule(row, Arrangement.model_validate(row.arrangement), now)
            if not selected:
                return None
            # The database can reorder object keys. Use case ID order for the
            # prompt and receipt while still choosing overflow by age.
            selected.sort(key=lambda row: row.id)
            delivery = Delivery(
                project_id=project_id,
                owner_id=owner,
                id=group_key,
                members={row.id: row.version for row in selected},
                lease=lease,
                lease_until=now + _LEASE_SECONDS,
                state="delivering",
                admitted=False,
            )
            db.add(delivery)
            for row in selected:
                row.status, row.delivery_id = "delivering", group_key
            return CheckDelivery(
                group_key, lease, owner, project_id, [_case(row) for row in selected], False
            )

        return run_write_transaction(self._write, "claim_delivery", write)

    def _claim_value(self, db: Session, delivery: Delivery) -> CheckDelivery:
        if delivery.admitted:
            return CheckDelivery(
                delivery.id,
                delivery.lease,
                delivery.owner_id,
                delivery.project_id,
                delivery.snapshot or [],
                True,
            )
        rows = db.scalars(
            _scoped(Case, delivery.project_id, delivery.owner_id).where(
                Case.id.in_(delivery.members)
            )
        )
        cases = {row.id: _case(row) for row in rows}
        return CheckDelivery(
            delivery.id,
            delivery.lease,
            delivery.owner_id,
            delivery.project_id,
            [cases[key] for key in sorted(delivery.members) if key in cases],
            delivery.admitted,
        )

    def _receipt(self, db: Session, claim: CheckDelivery) -> Delivery | None:
        return db.scalar(
            _scoped(Delivery, claim.project_id, claim.owner).where(
                Delivery.id == claim.id,
                Delivery.lease == claim.lease,
                Delivery.state == "delivering",
            )
        )

    def remove_stale_members(
        self, claim: CheckDelivery, changes: dict[str, tuple[str, str | None]], now: int
    ) -> CheckDelivery | None:
        def write(db: Session) -> CheckDelivery | None:
            _project(db, claim.project_id, claim.owner)
            receipt = self._receipt(db, claim)
            if receipt is None or receipt.admitted:
                return None
            rows = db.scalars(
                _scoped(Case, claim.project_id, claim.owner).where(Case.id.in_(changes))
            )
            for row in rows:
                if row.delivery_id == receipt.id and row.status == "delivering":
                    row.status, row.reason = changes[row.id]
                    row.updated_at, row.version, row.allow_cold = now, row.version + 1, False
            receipt.members = {
                key: version for key, version in receipt.members.items() if key not in changes
            }
            if not receipt.members:
                receipt.state = "superseded"
                return None
            return self._claim_value(db, receipt)

        return run_write_transaction(self._write, "remove_stale_members", write)

    def admit(
        self, claim: CheckDelivery, now: int, *, private_roots: tuple[str, ...] = ()
    ) -> bool:
        def write(db: Session) -> bool:
            _project(db, claim.project_id, claim.owner)
            # The project share writer also holds this project row lock.
            if (
                db.scalar(
                    select(SqlProjectShare.user_id)
                    .where(
                        SqlProjectShare.workspace_id == current_workspace_id(),
                        SqlProjectShare.project_id == claim.project_id,
                    )
                    .limit(1)
                    .with_for_update()
                )
                is not None
            ):
                return False
            for root_id in private_roots:
                # Direct grants lock the same conversation before they write a new audience.
                root = db.get(
                    SqlConversation, (current_workspace_id(), root_id), with_for_update=True
                )
                if root is None or root.archived:
                    return False
                grants = (
                    db.execute(
                        select(SqlSessionPermission.user_id, SqlSessionPermission.level)
                        .where(
                            SqlSessionPermission.workspace_id == current_workspace_id(),
                            SqlSessionPermission.conversation_id == root_id,
                        )
                        .limit(2)
                        .with_for_update()
                    )
                    .tuples()
                    .all()
                )
                if grants != [(claim.owner or RESERVED_USER_LOCAL, LEVEL_OWNER)]:
                    return False
            receipt = self._receipt(db, claim)
            if receipt is None or receipt.lease_until <= now or receipt.admitted:
                return False
            cases = self._claim_value(db, receipt).checks
            if len(cases) != len(receipt.members) or any(
                row["status"] != "delivering" or receipt.members[row["id"]] != row["version"]
                for row in cases
            ):
                return False
            if cases != claim.checks:
                return False
            receipt.snapshot = cases
            receipt.admitted = True
            return True

        return run_write_transaction(self._write, "admit_delivery", write)

    def finish(
        self,
        claim: CheckDelivery,
        status: str,
        reason: str | None,
        session_id: str | None,
        now: int,
    ) -> None:
        def write(db: Session) -> None:
            _project(db, claim.project_id, claim.owner)
            receipt = self._receipt(db, claim)
            if receipt is None:
                return
            members = list(
                db.scalars(
                    _scoped(Case, claim.project_id, claim.owner).where(
                        Case.id.in_(receipt.members),
                        Case.delivery_id == claim.id,
                        Case.status == "delivering",
                    )
                )
            )
            if status == "retry":
                receipt.admitted, receipt.lease_until = False, now + 30
                receipt.snapshot = None
                for row in members:
                    if row.pending_settlement:
                        self._settle_observation(db, row, row.pending_settlement, now)
                return
            receipt.state, receipt.lease_until = status, now
            for row in members:
                row.status, row.reason = status, reason
                row.pending_settlement = None
                row.target_session_id = session_id
                row.updated_at, row.version, row.allow_cold = now, row.version + 1, False

        run_write_transaction(self._write, "finish_delivery", write)
