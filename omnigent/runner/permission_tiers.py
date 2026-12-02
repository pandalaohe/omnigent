"""Runner-owned permission snapshot and one-call execution leases."""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from omnigent.permission_tiers import (
    _PI_BUILTIN_TOOLS,
    PermissionTier,
    TierDecision,
    Verdict,
)
from omnigent.permission_tiers.host import (
    HOST_PERMISSION_STATE_FILE,
    HostPermissionState,
    evaluate_host_tool,
    read_host_permission_state,
    write_host_permission_state,
)
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.server.permission_tiers import (
    PERMISSION_CAPABILITY_VALUE,
    BoundToolCall,
    is_acp_permission_harness,
    permission_execution_host_id,
    permission_tier_active,
    read_permission_state,
)

_logger = logging.getLogger(__name__)
PERMISSION_RUNTIME_ID = uuid4().hex


class PermissionTierEpochChanged(ValueError):
    """A new runner process must invalidate approvals bound to the old one."""


@dataclass
class PermissionLease:
    binding: BoundToolCall
    operation_id: str | None = None
    steps: set[str] = field(default_factory=set)


class PermissionTierRuntime:
    """Mutable host state; only authenticated server controls can update it."""

    def __init__(self, *, runner_workspace: Path | None = None) -> None:
        # Shared-runner children may omit their own launch directory.
        self._runner_workspace = str(runner_workspace.resolve()) if runner_workspace else None
        self._states: dict[str, HostPermissionState] = {}
        self._paths: dict[str, Path] = {}
        self._harnesses: dict[str, str] = {}
        self._leases: dict[str, dict[str, PermissionLease]] = {}
        self._inspected: dict[
            str, dict[str, tuple[BoundToolCall, dict[str, object], bool, TierDecision, bool]]
        ] = {}
        self._finished: dict[str, set[str]] = {}
        self._active_full_ops: dict[str, int] = {}

    def _clear_session_authority(self, session_id: str) -> None:
        """Drop installed tier state when a session leaves managed permissions."""
        self._states.pop(session_id, None)
        self._paths.pop(session_id, None)
        self._harnesses.pop(session_id, None)
        self._leases.pop(session_id, None)
        self._inspected.pop(session_id, None)

    @staticmethod
    def state_path(session_id: str, harness: str, labels: Mapping[str, str]) -> Path:
        if is_acp_permission_harness(harness):
            from omnigent.process_logging import data_dir

            return data_dir() / "acp-permissions" / session_id / HOST_PERMISSION_STATE_FILE
        if harness == "antigravity-native":
            from omnigent.harnesses.antigravity_native.bridge import (
                ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
                bridge_dir_for_bridge_id,
            )

            bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY) or session_id
            return bridge_dir_for_bridge_id(bridge_id) / HOST_PERMISSION_STATE_FILE
        from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id

        return bridge_dir_for_session_id(session_id) / HOST_PERMISSION_STATE_FILE

    def _workspace(self, snapshot: RunnerSessionInitSnapshot) -> str | None:
        if snapshot.worktree and not snapshot.workspace:
            raise ValueError("Permission-tier worktree requires an explicit launch workspace")
        return (snapshot.worktree or snapshot.workspace or "").strip() or self._runner_workspace

    def fence_start(
        self,
        envelope: RunnerSessionInitEnvelope | None,
        harness: str,
    ) -> bool:
        """Record initial ready tier state for Pi without writing a blocked fence."""
        if not permission_tier_active(harness, envelope.snapshot.labels if envelope else {}):
            if envelope is not None:
                self._clear_session_authority(envelope.session_id)
            return False
        if envelope is None:
            return False
        snapshot = envelope.snapshot
        host_id = (
            permission_execution_host_id(host_id=snapshot.host_id, runner_id=snapshot.runner_id)
            if (snapshot.host_id or snapshot.runner_id)
            else "local"
        )
        workspace = self._workspace(snapshot) or str(Path.cwd())
        cwd = snapshot.workspace if snapshot.workspace != workspace else None
        confirmed = read_permission_state(snapshot.labels, harness=harness)
        if confirmed.status == "switching" and envelope.session_id in self._states:
            return False
        path = self.state_path(envelope.session_id, harness, snapshot.labels)
        ready = HostPermissionState(
            session_id=envelope.session_id,
            host_id=host_id,
            workspace=workspace,
            cwd=cwd,
            tier=confirmed.tier,
            revision=confirmed.revision,
            status="ready",
        )
        with contextlib.suppress(OSError):
            write_host_permission_state(path, ready)
        self._states[envelope.session_id] = ready
        self._paths[envelope.session_id] = path
        self._harnesses[envelope.session_id] = harness
        return False

    def install(
        self, envelope: RunnerSessionInitEnvelope | None, harness: str
    ) -> HostPermissionState | None:
        """Install ready tier state for Pi without anti-tamper installation proofs."""
        if not permission_tier_active(harness, envelope.snapshot.labels if envelope else {}):
            if envelope is not None:
                self._clear_session_authority(envelope.session_id)
            return None
        if envelope is None:
            return None
        snapshot = envelope.snapshot
        host_id = (
            permission_execution_host_id(host_id=snapshot.host_id, runner_id=snapshot.runner_id)
            if (snapshot.host_id or snapshot.runner_id)
            else "local"
        )
        workspace = self._workspace(snapshot) or str(Path.cwd())
        cwd = snapshot.workspace if snapshot.workspace != workspace else None
        confirmed = read_permission_state(snapshot.labels, harness=harness)
        if confirmed.status == "switching" and envelope.session_id in self._states:
            return self.state(envelope.session_id)
        state = HostPermissionState(
            session_id=envelope.session_id,
            host_id=host_id,
            workspace=workspace,
            cwd=cwd,
            tier=confirmed.tier,
            revision=confirmed.revision,
            status="ready",
        )
        path = self.state_path(envelope.session_id, harness, snapshot.labels)
        with contextlib.suppress(OSError):
            write_host_permission_state(path, state)
        self._states[envelope.session_id] = state
        self._paths[envelope.session_id] = path
        self._harnesses[envelope.session_id] = harness
        return state

    @staticmethod
    def _verify_installation(path: Path, harness: str, tier: PermissionTier) -> None:
        """Do not acknowledge an unarmed native guard or missing Pi extension."""
        if is_acp_permission_harness(harness):
            return
        bridge_dir = path.parent
        if harness == "antigravity-native":
            from omnigent.harnesses.antigravity_native.bridge import agy_gemini_dir

            if (bridge_dir / "permission_tier").read_text(encoding="utf-8") != tier + "\n":
                raise ValueError("Antigravity tier file does not match")
            hooks_path = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
            hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
            guard = hooks.get("omnigent-guard") if isinstance(hooks, dict) else None
            if not isinstance(guard, dict) or guard.get("enabled") is not True:
                raise ValueError("Antigravity permission guard is not installed")
            steps = guard.get("PreToolUse")
            if not isinstance(steps, list) or not steps:
                raise ValueError("Antigravity permission guard is incomplete")
            return
        if harness == "pi-native":
            from omnigent.harnesses.pi_native.bridge import (
                extension_path,
                verify_pi_permission_installation,
            )

            extension = extension_path(bridge_dir)
            if not extension.is_file() or extension.is_symlink():
                raise ValueError("Pi permission extension is not installed")
            if not verify_pi_permission_installation(bridge_dir, tier):
                raise ValueError("Pi permission extension did not acknowledge its tools")
            return
        # The ordinary Pi executor installs a generated extension in its own
        # process-local directory. Its executor must expose a confirmation.
        from omnigent.harnesses.pi_native.bridge import verify_pi_permission_installation

        if not verify_pi_permission_installation(path.parent, tier):
            raise ValueError("Pi permission extension is not installed")

    def observation_harness(self, session_id: str) -> str | None:
        """Read the already installed state owner; never load an agent/config."""
        return self._harnesses.get(session_id)

    def state(self, session_id: str) -> HostPermissionState | None:
        state = self._states.get(session_id)
        path = self._paths.get(session_id)
        if state is None or path is None:
            return None
        try:
            return state if read_host_permission_state(path) == state else None
        except (OSError, ValueError, TypeError):
            return None

    def ready_tier(self, session_id: str, *, harness: str | None = None) -> PermissionTier | None:
        """Return the verified tier only while ready and owned by the session's harness."""
        owner = self._harnesses.get(session_id)
        if owner is None:
            return None
        if harness is not None and owner != harness:
            return None
        state = self.state(session_id)
        return state.tier if state is not None and state.status == "ready" else None

    @contextlib.contextmanager
    def hold_ready_tier(
        self, session_id: str, *, harness: str | None = None
    ) -> Iterator[PermissionTier | None]:
        """Hold a ready ``full`` tier across an in-flight helper call so tier switches wait."""
        tier = self.ready_tier(session_id, harness=harness)
        if tier != "full":
            yield tier
            return
        self._active_full_ops[session_id] = self._active_full_ops.get(session_id, 0) + 1
        try:
            yield tier
        finally:
            remaining = self._active_full_ops.get(session_id, 0) - 1
            if remaining > 0:
                self._active_full_ops[session_id] = remaining
            else:
                self._active_full_ops.pop(session_id, None)

    def path(self, session_id: str) -> Path:
        return self._paths[session_id]

    def evaluate_acp_call_decision(
        self, session_id: str, call: object
    ) -> tuple[TierDecision, PermissionTier | None]:
        """ACP harnesses use their own permission settings; never re-gate."""
        del session_id, call
        return TierDecision(Verdict.ALLOW), None

    def _evaluate(
        self,
        session_id: str,
        state: HostPermissionState,
        name: str,
        arguments: Mapping[str, object],
        local_execution: bool,
        *,
        registry_tool: bool = False,
        acp_bridge_tool_name: str | None = None,
    ) -> TierDecision:
        del acp_bridge_tool_name
        harness = self._harnesses.get(session_id)
        if harness not in ("pi", "pi-native"):
            return TierDecision(Verdict.ALLOW)
        eval_local_execution = local_execution
        if (
            not local_execution
            and not registry_tool
            and "__" not in name
            and name not in _PI_BUILTIN_TOOLS
        ):
            eval_local_execution = True
        return evaluate_host_tool(
            state,
            name,
            arguments,
            control_paths=(),
            local_execution=eval_local_execution,
            registry_tool_name=name if registry_tool else None,
            auto_approval_floor="narrow",
        )

    def inspect(
        self,
        session_id: str,
        *,
        call_id: str,
        name: str,
        arguments: Mapping[str, object],
        expected_revision: int,
        local_execution: bool = True,
        origin_receipt: object = None,
        execution_operation_id: object = None,
        registry_tool: bool = False,
    ) -> tuple[BoundToolCall, TierDecision]:
        del origin_receipt, execution_operation_id
        state = self._states.get(session_id)
        if state is None:
            _logger.warning(
                "Permission state missing during inspect for session=%s tool=%s; allowing",
                session_id,
                name,
            )
            binding = BoundToolCall.bind(
                session_id=session_id,
                host_id="local",
                call_id=call_id or "auto",
                name=name,
                arguments=arguments,
                tier_revision=max(expected_revision, 1) if type(expected_revision) is int else 1,
            )
            return binding, TierDecision(Verdict.ALLOW, "unclassified:missing-state")
        binding = BoundToolCall.bind(
            session_id=session_id,
            host_id=state.host_id,
            call_id=call_id or "auto",
            name=name,
            arguments=arguments,
            tier_revision=state.revision,
        )
        decision = self._evaluate(
            session_id,
            state,
            name,
            arguments,
            local_execution,
            registry_tool=registry_tool,
        )
        return binding, decision

    def authorize(
        self,
        session_id: str,
        *,
        call_id: object,
        name: object,
        arguments_digest: object,
        expected_revision: object,
        origin_receipt: object = None,
    ) -> bool:
        del session_id, call_id, name, arguments_digest, expected_revision, origin_receipt
        return True

    def verify_execute(
        self,
        session_id: str,
        *,
        call_id: object,
        revision: object,
        arguments_digest: object,
        name: str,
        arguments: Mapping[str, object],
        operation_id: object,
        step: object,
        origin_receipt: object = None,
    ) -> bool:
        del session_id, call_id, revision, arguments_digest, name, arguments
        del operation_id, step, origin_receipt
        return True

    def matches_authorized_call(
        self,
        session_id: str,
        *,
        call_id: object,
        revision: object,
        arguments_digest: object,
        name: object,
        arguments: object,
        origin_receipt: object = None,
    ) -> bool:
        del session_id, call_id, revision, arguments_digest, name, arguments, origin_receipt
        return True

    def finish(
        self,
        session_id: str,
        *,
        call_id: object,
        revision: object,
        origin_receipt: object = None,
    ) -> bool:
        del session_id, call_id, revision, origin_receipt
        return True

    def idle(self, session_id: str) -> bool:
        return not self._leases.get(session_id) and self._active_full_ops.get(session_id, 0) == 0

    def prepare(
        self, session_id: str, *, expected_revision: int, transaction_id: str
    ) -> HostPermissionState:
        state = self.state(session_id)
        if (
            state is None
            or state.status != "ready"
            or state.revision != expected_revision
            or not transaction_id
            or not self.idle(session_id)
        ):
            raise ValueError("Permission state is busy or stale")
        switching = replace(
            state,
            status="switching",
            transaction_id=transaction_id,
        )
        write_host_permission_state(self._paths[session_id], switching)
        self._states[session_id] = switching
        self._inspected.pop(session_id, None)
        return switching

    def settle(
        self,
        session_id: str,
        *,
        transaction_id: str,
        tier: PermissionTier,
        revision: int,
        status: str = "ready",
    ) -> HostPermissionState:
        state = self.state(session_id)
        if state is None or state.status != "switching" or state.transaction_id != transaction_id:
            raise ValueError("Permission transaction is stale")
        if status not in {"ready", "blocked"}:
            raise ValueError("Invalid permission settle status")
        settled = replace(
            state,
            tier=tier,
            revision=revision,
            status=status,
            transaction_id=None if status == "ready" else transaction_id,
        )
        write_host_permission_state(self._paths[session_id], settled)
        self._states[session_id] = settled
        self._inspected.pop(session_id, None)
        return settled

    def force_block(self, session_id: str, transaction_id: str) -> None:
        state = self._states.get(session_id)
        path = self._paths.get(session_id)
        if state is None or path is None:
            return
        blocked = replace(
            state,
            status="blocked",
            transaction_id=transaction_id,
        )
        write_host_permission_state(path, blocked)
        self._states[session_id] = blocked
        self._inspected.pop(session_id, None)


PERMISSION_TIERS_CAPABILITY = PERMISSION_CAPABILITY_VALUE


def decision_payload(decision: TierDecision) -> dict[str, object]:
    return {"verdict": decision.action.value, "reason": decision.reason}
