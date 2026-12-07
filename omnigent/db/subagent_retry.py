"""Workspace-scoped retry journal; relationships are application-owned."""

from sqlalchemy import JSON, BigInteger, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase, Uuid16, current_workspace_id


class SqlRetryControl(OmnigentBase):
    __tablename__ = "subagent_retry_controls"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    child_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    turn_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    input_id: Mapped[str | None] = mapped_column(String(256), nullable=True)


class SqlRetryInput(OmnigentBase):
    __tablename__ = "subagent_retry_inputs"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    input_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    chain_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    target_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_input_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    turn_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    input_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reason: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (UniqueConstraint("workspace_id", "chain_id", "kind", "attempt"),)
