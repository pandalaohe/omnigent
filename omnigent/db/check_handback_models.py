"""Project check inbox and dispatch receipts."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, BigInteger, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase, Uuid16, current_workspace_id


class _ProjectScope:
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    owner_id: Mapped[str | None] = mapped_column(String(128))


class SqlCheckHandbackCase(_ProjectScope, OmnigentBase):
    __tablename__ = "check_handback_cases"

    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    source: Mapped[str] = mapped_column(String(8))
    source_key: Mapped[str] = mapped_column(Uuid16())
    logical_key: Mapped[str] = mapped_column(Uuid16())
    original_session_id: Mapped[str] = mapped_column(Uuid16())
    sequence: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    observation: Mapped[dict[str, Any]] = mapped_column(JSON)
    location: Mapped[str] = mapped_column(Uuid16())
    status: Mapped[str] = mapped_column(String(16))
    pending_settlement: Mapped[str | None] = mapped_column(String(16))
    arrangement: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    due_at: Mapped[int | None] = mapped_column(BigInteger)
    group_key: Mapped[str | None] = mapped_column(Uuid16())
    allow_cold: Mapped[bool]
    reason: Mapped[str | None] = mapped_column(String(80))
    target_session_id: Mapped[str | None] = mapped_column(Uuid16())
    delivery_id: Mapped[str | None] = mapped_column(Uuid16())

    __table_args__ = (
        Index("ix_check_case_list", "workspace_id", "project_id", "updated_at", "id"),
        Index("ix_check_case_logical", "workspace_id", "project_id", "logical_key", "sequence"),
        Index("ix_check_case_due", "status", "due_at", "workspace_id", "project_id", "id"),
        Index("ix_check_case_group", "workspace_id", "project_id", "group_key", "status", "id"),
        Index("ix_check_case_source", "workspace_id", "project_id", "source_key", "status"),
    )


class SqlCheckHandbackDefault(_ProjectScope, OmnigentBase):
    __tablename__ = "check_handback_defaults"

    source: Mapped[str] = mapped_column(String(8), primary_key=True)
    arrangement: Mapped[dict[str, Any]] = mapped_column(JSON)


class SqlCheckHandbackWatch(_ProjectScope, OmnigentBase):
    __tablename__ = "check_handback_watches"

    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    original_session_id: Mapped[str] = mapped_column(Uuid16())
    url: Mapped[str] = mapped_column(String(512))
    revision: Mapped[str | None] = mapped_column(String(64))
    next_poll: Mapped[int] = mapped_column(BigInteger)
    sequence: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(80))

    __table_args__ = (
        Index("ix_check_watch_due", "next_poll", "workspace_id", "project_id", "id"),
    )


class SqlCheckHandbackDelivery(_ProjectScope, OmnigentBase):
    __tablename__ = "check_handback_deliveries"

    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    members: Mapped[dict[str, int]] = mapped_column(JSON)
    snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON(none_as_null=True))
    lease: Mapped[str] = mapped_column(Uuid16())
    lease_until: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16))
    admitted: Mapped[bool]

    __table_args__ = (
        Index("ix_check_delivery_due", "state", "lease_until", "workspace_id", "project_id", "id"),
    )
