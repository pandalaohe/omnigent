"""Transactional persistence; callers perform network effects after commit."""

from typing import Protocol

from omnigent.entities.subagent_retry import (
    InputExecutionClaim,
    InputExecutionReceipt,
    RetryControl,
    RetryInput,
)


class SubagentRetryStore(Protocol):
    """Trusted server boundary; user permissions/routing are checked by its caller.

    Admission receipts describe logical execution admission, never merely
    HTTP/history acceptance.
    """

    def get_control(self, child_id: str) -> RetryControl | None: ...

    def get_input(self, input_id: str) -> RetryInput | None: ...

    def admit_execution(
        self, child_id: str, claim: InputExecutionClaim, *, runner_id: str | None
    ) -> InputExecutionReceipt: ...

    def bind_native_turn(
        self,
        child_id: str,
        *,
        input_id: str,
        turn_id: str,
        runner_id: str,
        native_generation: int | None = None,
    ) -> InputExecutionReceipt: ...

    def resolve_execution(
        self, child_id: str, claim: InputExecutionClaim, *, runner_id: str, close: bool
    ) -> InputExecutionReceipt: ...

    def begin_control(self, child_id: str, input_id: str, *, runner_id: str | None) -> bool: ...

    def finish_control(self, child_id: str, input_id: str, *, accepted: bool) -> bool: ...

    def list_controls(self, child_id: str) -> list[RetryInput]: ...

    def retire_control(self, child_id: str, input_id: str, *, expected_version: int) -> bool: ...
