"""Durable input-admission receipts and control orderings for child sessions."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field


class RetryControl(BaseModel):
    model_config = ConfigDict(frozen=True)

    child_id: str
    generation: int = Field(strict=True, ge=0)
    turn_id: str | None
    input_id: str | None


class RetryInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    input_id: str
    chain_id: str | None
    target_id: str
    kind: Literal["human", "control"]
    attempt: int
    state: Literal["prepared", "reserved", "accepted", "closed", "rejected"]
    payload: dict[str, Any]
    version: int
    expected_input_generation: int | None = Field(default=None, strict=True, ge=0)
    turn_id: str | None
    input_generation: int | None
    reason: dict[str, Any] | None


class InputExecutionClaim(BaseModel):
    """The receiver's final consumption boundary, authenticated by its runner."""

    # Older runners still send the retired ``retry`` / ``native_*`` keys as null.
    model_config = ConfigDict(frozen=True, extra="ignore")

    input_id: str = Field(min_length=1, max_length=256)
    kind: Literal["ordinary", "recovery"] = "ordinary"
    turn_id: str | None = Field(default=None, min_length=1, max_length=256)
    native_generation: int | None = Field(default=None, strict=True, ge=1)
    admission_deadline: float | None = Field(default=None, allow_inf_nan=False)
    boundary: Literal[
        "receiver",
        "native_delivery",
        "injection_reserve",
        "injection_accept",
        "injection_refuse",
    ] = "receiver"
    delivery_attempt_id: str | None = Field(
        default=None, min_length=1, max_length=128, exclude_if=lambda value: value is None
    )
    workflow_answer_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )


class InputExecutionReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: Literal["reserved", "accepted", "refused", "pending"] = "refused"
    reason: str
    receipt: RetryInput | None = None

    @computed_field
    @property
    def accepted(self) -> bool:
        return self.state == "accepted"


class ControlInputReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(min_length=1)
    input_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ControlInputResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["accepted", "refused", "retired"]
    expected_version: int = Field(strict=True, ge=0)
