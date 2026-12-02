"""Runner-owned permission snapshot and one-call execution leases."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from omnigent.permission_tiers import (
    _PI_BUILTIN_TOOLS,
    NativeCallBinding,
    NativeInputSnapshot,
    NativeSupport,
    NativeSupportStatus,
    PermissionTier,
    TierDecision,
    Verdict,
)
from omnigent.permission_tiers.host import (
    HOST_PERMISSION_STATE_FILE,
    HostPermissionState,
    evaluate_host_tool,
    read_host_permission_state,
    trusted_permission_control_paths,
    write_host_permission_state,
)
from omnigent.runner.pi_scopes import (
    PiOriginReceipt,
    PiScopeAdmission,
    PiScopePrincipal,
    PiScopeRecord,
    PiScopeRegistry,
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
        self._pi_control_paths: dict[str, set[str]] = {}
        self._active_full_ops: dict[str, int] = {}
        self.pi_scopes = PiScopeRegistry(PERMISSION_RUNTIME_ID)

    def _clear_session_authority(self, session_id: str) -> None:
        """Drop installed tier state when a session leaves managed permissions."""
        bridge_path = self._paths.get(session_id)
        harness = self._harnesses.get(session_id)
        if bridge_path is not None and harness in ("pi", "pi-native"):
            from omnigent.harnesses.pi_native.bridge import (
                clear_pi_builtin_tool_search_allowance,
            )

            clear_pi_builtin_tool_search_allowance(bridge_path.parent)
        self.pi_scopes.invalidate(session_id)
        self._states.pop(session_id, None)
        self._paths.pop(session_id, None)
        self._harnesses.pop(session_id, None)
        self._leases.pop(session_id, None)
        self._inspected.pop(session_id, None)
        self._pi_control_paths.pop(session_id, None)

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
        *,
        preserve_active_pi_scope: bool = False,
    ) -> bool:
        """Record initial ready tier state for Pi without writing a blocked fence."""
        del preserve_active_pi_scope
        if not permission_tier_active(harness, envelope.snapshot.labels if envelope else {}):
            if envelope is not None:
                self._clear_session_authority(envelope.session_id)
                if harness in ("pi", "pi-native"):
                    from omnigent.harnesses.pi_native.bridge import (
                        clear_pi_builtin_tool_search_allowance,
                    )

                    path = self.state_path(envelope.session_id, harness, envelope.snapshot.labels)
                    clear_pi_builtin_tool_search_allowance(path.parent)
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
        if harness in ("pi", "pi-native"):
            from omnigent.harnesses.pi_native.bridge import (
                clear_pi_builtin_tool_search_allowance,
            )

            clear_pi_builtin_tool_search_allowance(path.parent)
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

    def pi_scope_protocol_active(self, session_id: str) -> bool:
        return self._harnesses.get(session_id) in ("pi", "pi-native") and self.pi_scopes.enabled(
            session_id
        )

    def pi_execution_kind(
        self, session_id: str, receipt: object, *, legacy_local_execution: bool
    ) -> bool:
        """Adapters derive v2 execution placement from the minted receipt."""
        if not self.pi_scope_protocol_active(session_id):
            return legacy_local_execution
        return self.pi_scopes.resolve(session_id, receipt).local_execution

    def begin_pi_scope_launch(
        self, session_id: str, *, native_guard: bool = False
    ) -> PiScopeAdmission:
        """Called by the trusted bootstrap, never by a tool/event payload."""
        state = self.state(session_id)
        if (
            state is None
            or state.status not in ("ready", "blocked")
            or self._harnesses.get(session_id) not in ("pi", "pi-native")
        ):
            raise ValueError("Pi scope launch unavailable")
        if not self.idle(session_id):
            raise ValueError("Pi scope rebind requires idle execution")
        self.pi_scopes.begin_launch(session_id, preparing=state.status == "blocked")
        self._inspected.pop(session_id, None)
        self._finished.pop(session_id, None)
        return self._open_pi_scope(session_id, origin="parent", native_guard=native_guard)

    def open_pi_child_scope(self, session_id: str) -> PiScopeAdmission:
        """Allocate an independent loader installation from the host bootstrap."""
        return self._open_pi_scope(session_id, origin="child")

    def _open_pi_scope(
        self,
        session_id: str,
        *,
        origin: Literal["parent", "child"],
        native_guard: bool = False,
    ) -> PiScopeAdmission:
        state = self.state(session_id)
        if state is None or self._harnesses.get(session_id) not in ("pi", "pi-native"):
            raise ValueError("Pi scope launch unavailable")
        from omnigent.permission_tiers.pi_tools import read_pi_tool_expectation

        expected = read_pi_tool_expectation(self.path(session_id).parent)
        if (
            expected.get("session_id") != session_id
            or expected.get("harness") != self._harnesses[session_id]
        ):
            raise ValueError("Pi enforcement belongs to another launch")
        if native_guard:
            guard = (
                Path(__file__).resolve().parent.parent
                / "resources/pi_native/omnigent_pi_child_extension.js"
            )
            expected = {
                **expected,
                "bridge_extension_path": expected["extension_path"],
                "bridge_extension_sha256": expected["extension_sha256"],
                "extension_path": str(guard),
                "extension_sha256": hashlib.sha256(guard.read_bytes()).hexdigest(),
            }
        return self.pi_scopes.open_scope(
            state,
            self.path(session_id).parent,
            expected,
            origin=origin,
            installation_id=uuid4().hex,
            registry_generation=uuid4().hex,
        )

    def acknowledge_pi_scope(self, session_id: str, credential: object) -> bool:
        """Retry incomplete publication; an existing expectation alone is not readiness."""
        from omnigent.permission_tiers.pi_tools import read_pi_tool_registry

        record = self.pi_scopes.pending(session_id, credential)
        state = self.state(session_id)
        if state is None or not (
            state.status == "ready"
            or (state.status == "blocked" and self.pi_scopes.preparing(session_id))
        ):
            return False
        registry = read_pi_tool_registry(
            record.admission.registry_dir, state, expected_binding=record.expected
        )
        if (
            registry.reason
            or registry.invalid_tools
            or not registry.registration_digest
            or (
                record.registration_digest is not None
                and record.registration_digest != registry.registration_digest
            )
        ):
            if record.status == "ready":
                self.revoke_pi_scope(record.admission.principal)
            return False
        record.registration_digest = registry.registration_digest
        record.status = "ready"
        return True

    def pi_origin_receipt(
        self,
        session_id: str,
        credential: object,
        *,
        call_id: str,
        name: str,
        arguments: dict[str, object],
        local_execution: bool,
    ) -> PiOriginReceipt:
        """Mint only after transport authentication; classification belongs to the adapter."""
        record = self.pi_scopes.authenticate(session_id, credential)
        state = self.state(session_id)
        if state is None:
            raise ValueError("Permission state unavailable")
        return self.pi_scopes.mint(
            record,
            state,
            call_id=call_id,
            name=name,
            arguments=arguments,
            local_execution=local_execution,
        )

    def install_pi_native_classifier(
        self,
        principal: PiScopePrincipal,
        classifier: Callable[[str, NativeCallBinding, Mapping[str, object]], NativeSupport],
    ) -> None:
        """Trusted bootstrap API; a tool or event cannot install a native attestor."""
        record = self.pi_scopes.record(principal)
        if record.status == "revoked" or not callable(classifier):
            raise ValueError("Native bootstrap is unavailable")
        if record.native_classifier is not None and record.native_classifier is not classifier:
            self.revoke_pi_scope(principal)
            raise ValueError("Native bootstrap changed; relaunch required")
        record.native_classifier = classifier

    def _native_support(
        self,
        session_id: str,
        token: object,
        arguments: Mapping[str, object],
    ) -> tuple[NativeCallBinding, NativeSupport] | None:
        if token is None:
            return None
        receipt = self.pi_scopes.resolve(session_id, token)
        record = self.pi_scopes.record(receipt.principal)
        support = self.pi_scopes.classify_native(
            record, receipt.binding.call_id, receipt.native_binding, arguments
        )
        try:
            if support != receipt.native_support:
                raise ValueError("Native support changed")
            if support.status != NativeSupportStatus.FAILED:
                self._verify_native_inputs(session_id, support)
        except (OSError, ValueError, TypeError, RuntimeError):
            support = NativeSupport(
                receipt.native_binding,
                NativeSupportStatus.FAILED,
                reason="Native launch inputs or bootstrap changed; re-prove the call",
            )
        return receipt.native_binding, support

    def _verify_native_inputs(self, session_id: str, support: NativeSupport) -> None:
        from omnigent.permission_tiers.pi_tools import _read_file

        state = self.state(session_id)
        if state is None or not isinstance(support.inputs, tuple) or not support.inputs:
            raise ValueError("Native input proof unavailable")
        workspace = Path(state.workspace).resolve(strict=True)
        package_root = Path(__file__).resolve().parents[1]
        pi_resources = package_root / "resources" / "pi_native"
        roots = [
            Path.home() / ".pi",
            Path.home() / ".agents",
            self.path(session_id).parent,
            pi_resources,
            pi_resources.resolve(),
        ]
        for parent in (workspace, *workspace.parents):
            roots.extend((parent / ".pi", parent / ".agents"))
        protected = self._pi_control_paths.setdefault(session_id, set())
        for item in support.inputs:
            if not isinstance(item, NativeInputSnapshot):
                raise ValueError("Malformed native input proof")
            path = Path(item.path)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Native input path is not canonical")
            if path.is_relative_to(workspace) and not any(
                path.is_relative_to(root) for root in roots
            ):
                raise ValueError("Native input is model-writable")
            if item.sha256 is None:
                if item.resolved_path is not None:
                    raise ValueError("Malformed absent input proof")
                try:
                    path.lstat()
                except FileNotFoundError:
                    protected.add(str(path))
                    continue
                raise ValueError("Native input appeared")
            resolved = Path(item.resolved_path) if isinstance(item.resolved_path, str) else None
            if resolved is None or not resolved.is_absolute():
                raise ValueError("Native input target is missing")
            for candidate in (path, resolved):
                if candidate.is_relative_to(workspace) and not any(
                    candidate.is_relative_to(root) for root in roots
                ):
                    raise ValueError("Native input is model-writable")
            contents = _read_file(path, resolved_target=resolved, require_nofollow=True)
            if hashlib.sha256(contents).hexdigest() != item.sha256:
                raise ValueError("Native input changed")
            protected.update((str(path), str(resolved)))

    def revoke_pi_scope(self, principal: PiScopePrincipal) -> None:
        """Seal before acknowledgement; a delayed approval cannot recreate a lease."""
        for call_id in self.pi_scopes.revoke(principal):
            root = principal.root_session_id
            self._inspected.get(root, {}).pop(call_id, None)
            lease = self._leases.get(root, {}).get(call_id)
            if lease is not None and lease.operation_id is None:
                self._leases[root].pop(call_id)
                self._finished.setdefault(root, set()).add(call_id)

    def pi_settlement_available(self, session_id: str, token: object) -> bool:
        try:
            receipt = self.pi_scopes.resolve(session_id, token, settlement=True)
        except ValueError:
            return False
        call_id = receipt.binding.call_id
        lease = self._leases.get(session_id, {}).get(call_id)
        return (lease is not None and lease.binding == receipt.binding) or (
            call_id in self._finished.get(session_id, set())
        )

    def pi_operation_id(
        self,
        session_id: str,
        operation_id: str,
        permission: object,
        *,
        name: object,
        arguments: object,
    ) -> str:
        """A retained MCP result belongs to one scoped call, including cache hits."""
        metadata = permission if isinstance(permission, Mapping) else {}
        token = metadata.get("pi_origin_receipt")
        state = self.state(session_id)
        if token is None and (
            not self.pi_scope_protocol_active(session_id)
            or (state is not None and state.tier == "full")
        ):
            return operation_id
        receipt = self.pi_scopes.resolve(session_id, token, settlement=True)
        if (
            not isinstance(arguments, Mapping)
            or not isinstance(name, str)
            or metadata.get("call_id") != receipt.binding.call_id
            or metadata.get("revision") != receipt.binding.tier_revision
            or type(metadata.get("revision")) is not int
            or metadata.get("arguments_digest") != receipt.binding.arguments_digest
        ):
            raise ValueError("Pi operation binding does not match")
        actual = BoundToolCall.bind(
            session_id=session_id,
            host_id=receipt.binding.host_id,
            call_id=receipt.binding.call_id,
            name=name,
            arguments=arguments,
            tier_revision=receipt.binding.tier_revision,
        )
        if actual != receipt.binding:
            raise ValueError("Pi operation arguments changed")
        return (
            "pi:"
            + hashlib.sha256(
                (receipt.principal.scope_id + "\0" + actual.call_id + "\0" + operation_id).encode()
            ).hexdigest()
        )

    def _pi_receipt(
        self,
        session_id: str,
        token: object,
        binding: BoundToolCall,
        *,
        local_execution: bool | None = None,
        settlement: bool = False,
    ) -> PiScopeRecord | None:
        state = self.state(session_id)
        required = self.pi_scope_protocol_active(session_id) and (
            state is None or state.tier != "full"
        )
        if token is None and not required:
            return None
        receipt = self.pi_scopes.resolve(session_id, token, settlement=settlement)
        if receipt.binding != binding or (
            local_execution is not None and receipt.local_execution != local_execution
        ):
            raise ValueError("Pi origin receipt does not match this call")
        return self.pi_scopes.record(receipt.principal)

    def _control_paths(self, session_id: str, state: HostPermissionState) -> tuple[str, ...]:
        """Bind policy data and this launch's extension paths on the host."""
        harness = self._harnesses.get(session_id)
        state_path = self._paths[session_id]
        package_root = Path(__file__).resolve().parents[1]
        installed: list[Path] = [
            Path(__file__).resolve(),
            package_root / "runner" / "pi_scopes.py",
            package_root / "runner" / "pi_scope_relay.py",
        ]
        if harness == "antigravity-native":
            installed.extend(
                (
                    package_root / "harnesses" / "antigravity_native" / "guard.py",
                    package_root / "harnesses" / "antigravity_native" / "bridge.py",
                    Path.home() / ".gemini" / "antigravity-cli" / "settings.json",
                )
            )
            if state.tier != "full":
                from omnigent.harnesses.antigravity_native.delegation_proof import control_paths

                installed.extend(Path(path) for path in control_paths(state_path.parent))
        elif harness in ("pi", "pi-native"):
            installed.extend(
                (
                    package_root / "harnesses" / "pi_native" / "bridge.py",
                    package_root / "resources" / "pi_native" / "omnigent_pi_native_extension.js",
                    package_root / "resources" / "pi_native" / "permission_tool_registry.cjs",
                    package_root / "resources" / "pi_native" / "native_support.cjs",
                    package_root / "resources" / "pi_native" / "omnigent_pi_child_extension.js",
                    package_root / "resources" / "pi_native" / "omnigent_pi_bootstrap.mjs",
                    package_root / "inner" / "pi_executor.py",
                    package_root / "inner" / "pi_harness.py",
                    Path.home() / ".pi",
                    Path.home() / ".agents",
                    Path(state.workspace) / ".pi",
                    Path(state.workspace) / ".agents",
                )
            )
            from omnigent.permission_tiers.pi_tools import read_pi_tool_registry

            protected = self._pi_control_paths.setdefault(session_id, set())
            protected.update(read_pi_tool_registry(state_path.parent, state).control_paths)
            installed.extend(Path(path) for path in sorted(protected))
            if harness == "pi":
                from omnigent.harnesses.pi_native.bridge import PERMISSION_EXPECTED_FILE

                expected_path = state_path.parent / PERMISSION_EXPECTED_FILE
                if expected_path.is_symlink():
                    raise ValueError("Pi permission installation is symlinked")
                expected = json.loads(expected_path.read_text(encoding="utf-8"))
                if not isinstance(expected, dict):
                    raise ValueError("Pi permission installation is malformed")
                raw_extension = expected.get("extension_path")
                digest = expected.get("extension_sha256")
                if not isinstance(raw_extension, str) or not isinstance(digest, str):
                    raise ValueError("Pi permission extension is missing")
                extension = Path(raw_extension)
                if (
                    expected.get("version") != 1
                    or expected.get("session_id") != session_id
                    or expected.get("harness") != "pi"
                    or not extension.is_absolute()
                    or ".." in extension.parts
                    or extension.name != "omnigent_tools.js"
                    or not extension.parent.name.startswith("omnigent_pi_")
                    or extension.parent.is_symlink()
                    or extension.is_symlink()
                    or not extension.is_file()
                    or len(digest) != 64
                    or hashlib.sha256(extension.read_bytes()).hexdigest() != digest
                ):
                    raise ValueError("Pi permission extension is unverified")
                installed.append(extension.parent)
        elif is_acp_permission_harness(harness):
            installed.extend(
                (
                    package_root / "inner" / "acp_executor.py",
                    package_root / "inner" / "acp_harness.py",
                    Path.home() / ".gemini",
                    Path(state.workspace) / ".gemini",
                )
            )
        else:
            raise ValueError("Unknown permission harness")
        return trusted_permission_control_paths(state_path, installed_paths=tuple(installed))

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
        pi_scope: PiScopeRecord | None = None,
        native: tuple[NativeCallBinding, NativeSupport] | None = None,
        *,
        registry_tool: bool = False,
        acp_bridge_tool_name: str | None = None,
    ) -> TierDecision:
        del pi_scope, native, acp_bridge_tool_name
        harness = self._harnesses.get(session_id)
        if harness not in ("pi", "pi-native"):
            return TierDecision(Verdict.ALLOW)
        eval_local_execution = local_execution
        if (
            not local_execution
            and not registry_tool
            and "__" not in name
            and name not in _PI_BUILTIN_TOOLS
            and name != "tool_search"
        ):
            eval_local_execution = True
        allow_builtin_tool_search = False
        if name == "tool_search" and eval_local_execution:
            from omnigent.harnesses.pi_native.bridge import pi_builtin_tool_search_expected

            bridge_path = self._paths.get(session_id)
            if bridge_path is not None:
                expected_installation_id: str | None = None
                if self.pi_scope_protocol_active(session_id):
                    try:
                        parent_scope = self.pi_scopes.parent_scope(session_id)
                    except ValueError:
                        parent_scope = None
                    if parent_scope is None:
                        bridge_path = None
                    else:
                        raw_ts_id = parent_scope.expected.get("tool_search_installation_id")
                        if not isinstance(raw_ts_id, str) or not raw_ts_id:
                            bridge_path = None
                        else:
                            expected_installation_id = raw_ts_id
                if bridge_path is not None:
                    allow_builtin_tool_search = pi_builtin_tool_search_expected(
                        bridge_path.parent,
                        session_id=session_id,
                        harness=harness,
                        installation_id=expected_installation_id,
                    )
        return evaluate_host_tool(
            state,
            name,
            arguments,
            control_paths=(),
            local_execution=eval_local_execution,
            registry_tool_name=name if registry_tool else None,
            auto_approval_floor="narrow",
            allow_builtin_tool_search=allow_builtin_tool_search,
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
        if state.tier == "full" and tier != "full" and self.pi_scope_protocol_active(session_id):
            self.pi_scopes.invalidate(session_id)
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
