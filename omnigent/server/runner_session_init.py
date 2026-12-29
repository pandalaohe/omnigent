"""Server-owned coordination for runner session initialization."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import httpx

from omnigent.debug_logging import debug_event, runner_log_scope
from omnigent.entities import Conversation
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    OmnigentError,
)
from omnigent.member_snapshot import MEMBER_LABEL_PREFIX
from omnigent.native.input_diagnostics import (
    log_native_init_wait,
    log_native_input_timing,
    native_input_timing_start,
)
from omnigent.permission_tiers import AGY_PERMISSION_TIER_LABEL_KEY
from omnigent.runner.session_init_protocol import (
    ProjectCodeLocation,
    RunnerArchiveState,
    build_runner_session_init_payload,
    runner_archive_state,
)
from omnigent.server.instruction_layers import session_instructions_text
from omnigent.server.permission_tiers import (
    LIVE_PERMISSION_SWITCH_PREFIX,
    PERMISSION_CAPABILITY_LABEL_KEY,
    PERMISSION_CAPABILITY_VALUE,
    PERMISSION_MIGRATION_LABEL_KEY,
    PERMISSION_RUNTIME_ID_LABEL_KEY,
    PERMISSION_STATE_LABEL_KEY,
    TIER_HARNESSES,
    ConfirmedPermissionState,
    legacy_permission_tier,
)
from omnigent.server.project_placement import project_code_locations
from omnigent.server.session_instructions import with_session_instructions
from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL, recovery_input_id
from omnigent.update_check import _read_build_info

if TYPE_CHECKING:
    from omnigent.runner.transports.ws_tunnel.registry import RunnerGenerationGuard, TunnelRegistry
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.host_load_queue import ReleasingContinuationContext
    from omnigent.stores.agent_store import AgentStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.file_store import FileStore
    from omnigent.stores.project_host_binding_store import ProjectHostBindingStore
    from omnigent.stores.project_repository_store import ProjectRepositoryStore


async def conversation_archive_lineage(
    conversation: Conversation,
    conversation_store: ConversationStore,
) -> list[Conversation]:
    """Load the session and every persisted ancestor exactly once."""
    lineage = [conversation]
    seen = {conversation.id}
    parent_id = getattr(conversation, "parent_conversation_id", None)
    while parent_id is not None and parent_id not in seen:
        parent = await asyncio.to_thread(
            conversation_store.get_conversation,
            parent_id,
        )
        if parent is None:
            break
        lineage.append(parent)
        seen.add(parent.id)
        parent_id = getattr(parent, "parent_conversation_id", None)
    root_id = getattr(conversation, "root_conversation_id", None)
    if root_id and root_id not in seen:
        root = await asyncio.to_thread(
            conversation_store.get_conversation,
            root_id,
        )
        if root is not None:
            lineage.append(root)
    return lineage


async def runner_archive_states_for_conversation(
    conversation: Conversation,
    conversation_store: ConversationStore,
) -> list[RunnerArchiveState]:
    """Project every archive scope that can fence this session runtime."""
    lineage = await conversation_archive_lineage(conversation, conversation_store)
    return [runner_archive_state(item) for item in lineage]


def runner_inference_verified(conversation: Conversation, response: httpx.Response) -> bool:
    """Configured sessions require a runner that accepted their saved routing."""
    if conversation.inference_snapshot is None:
        return True
    if response.status_code >= 400:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("inference_config_verified") is True


def runner_permission_verified(conversation: Conversation, response: httpx.Response) -> bool:
    """A tiered session needs an exact revision ACK from this runner."""
    raw = conversation.labels.get(PERMISSION_STATE_LABEL_KEY)
    if raw is None or AGY_PERMISSION_TIER_LABEL_KEY in conversation.labels:
        return True
    if response.status_code >= 400:
        return False
    try:
        state = json.loads(raw)
        payload = response.json()
    except (ValueError, TypeError):
        return False
    return (
        isinstance(state, dict)
        and isinstance(payload, dict)
        and type(state.get("revision")) is int
        and payload.get("permission_tiers_capability") == PERMISSION_CAPABILITY_VALUE
        and payload.get("permission_tier_revision") == state["revision"]
        and isinstance(payload.get("permission_tier_runtime_id"), str)
        and len(payload["permission_tier_runtime_id"]) == 32
        and (
            state.get("status") != "ready"
            or conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY) is None
            or conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY)
            == payload["permission_tier_runtime_id"]
        )
    )


# Memo key: runner, tunnel generation, conversation, agent, sub-agent, the
# archive revisions this init was built from, and whether it resumes a turn.
_SessionInitKey = tuple[
    str,
    int,
    str,
    str,
    str | None,
    tuple[tuple[str, int, bool], ...],
    bool,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    tuple[tuple[str, str], ...],
    str | None,
    int,
]
_BODY_SNIPPET_MAX = 500

# Rejections that mean the runner or session is transiently gone, not a server bug.
TRANSIENT_REJECTION_STATUSES = frozenset({404, 410, 503})


def runner_response_error_body(response: httpx.Response) -> str:
    """Return a bounded error snippet from a non-2xx runner response.

    Prefers the ``error``, ``detail``, or ``message`` field when the body is
    JSON, otherwise falls back to the raw text.
    """
    try:
        payload = response.json()
        if isinstance(payload, dict):
            for key in ("error", "detail", "message"):
                val = payload.get(key)
                if isinstance(val, str) and val:
                    return val[:_BODY_SNIPPET_MAX]
    except ValueError:
        pass
    return response.text[:_BODY_SNIPPET_MAX]


def is_session_agent_removed(response: httpx.Response) -> bool:
    """
    Whether *response* is the initializer skipping a session whose agent was removed.

    The runner could only reject that session, and it says so itself on the
    session's next message, so callers treat this as expected, not a failure.

    :param response: A response from :meth:`RunnerSessionInitializer.initialize`.
    :returns: ``True`` for the removed-agent response.
    """
    if response.status_code != 410:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == ErrorCode.SESSION_AGENT_MISSING


_logger = logging.getLogger(__name__)
_CONFIRMED_PERMISSION_LABELS = "omnigent.confirmed_permission_labels"


class RunnerSessionInitializer:
    """Share initialization readiness within one runner tunnel generation."""

    def __init__(
        self,
        registry: TunnelRegistry,
        *,
        server_version: str,
        peer_messaging_enabled: bool = False,
        peer_messaging_resolver: Callable[[Conversation], bool] | None = None,
        allow_terminals_resolver: Callable[[Conversation], bool] | None = None,
        quota_resolver: Callable[[Conversation], str] | None = None,
        session_choice_resolver: Callable[[Conversation], str] | None = None,
        standing_approval_resolver: Callable[[Conversation], str] | None = None,
        instructions_override_resolver: Callable[[Conversation], str | None] | None = None,
        model_resolution_resolver: Callable[[Conversation], Awaitable[Conversation]] | None = None,
        conversation_store: ConversationStore | None = None,
        file_store: FileStore | None = None,
        agent_store: AgentStore | None = None,
        project_repository_store: ProjectRepositoryStore | None = None,
        project_host_binding_store: ProjectHostBindingStore | None = None,
        agent_cache: AgentCache | None = None,
    ) -> None:
        self._registry = registry
        self._server_version = server_version
        self._peer_messaging_enabled = peer_messaging_enabled
        self._peer_messaging_resolver = peer_messaging_resolver
        self._allow_terminals_resolver = allow_terminals_resolver
        self._quota_resolver = quota_resolver
        self._session_choice_resolver = session_choice_resolver
        self._standing_approval_resolver = standing_approval_resolver
        self._instructions_override_resolver = instructions_override_resolver
        self._model_resolution_resolver = model_resolution_resolver
        build_info = _read_build_info()
        self._diagnostic_context = {
            "server_version": server_version,
            "server_commit_sha": build_info[1] if build_info and build_info[1] else "unknown",
        }
        self._conversation_store = conversation_store
        self._file_store = file_store
        self._agent_store = agent_store
        self._project_repository_store = project_repository_store
        self._project_host_binding_store = project_host_binding_store
        self._agent_cache = agent_cache
        self._tasks: dict[
            _SessionInitKey,
            asyncio.Task[httpx.Response],
        ] = {}
        self._recovery_ids: dict[_SessionInitKey, str] = {}
        # What each successful post carried, per (runner, generation, session):
        # a resolved value that differs means the init must be re-posted.
        self._applied_peer: dict[tuple[str, int, str], bool] = {}
        self._applied_allow_terminals: dict[tuple[str, int, str], bool] = {}
        # (task, value) for each in-flight post, keyed like ``_applied_peer``.
        # The task identity lets a finished post clear only its own entry.
        self._pending_peer: dict[
            tuple[str, int, str],
            tuple[asyncio.Task[httpx.Response], bool],
        ] = {}
        self._pending_allow_terminals: dict[
            tuple[str, int, str],
            tuple[asyncio.Task[httpx.Response], bool],
        ] = {}

    async def resolve_peer_messaging(self, conversation: Conversation) -> bool:
        """Resolve the peer-messaging snapshot for one session.

        The resolver reads the owner's master switch; a blocking store read,
        so it runs in a thread. Without a resolver the constructed flag wins
        (embedded/test transports and flag-off deployments).

        :param conversation: The session being initialized.
        :returns: Whether the runner should expose peer messaging.
        """
        if self._peer_messaging_resolver is None:
            return self._peer_messaging_enabled
        return await asyncio.to_thread(self._peer_messaging_resolver, conversation)

    async def resolve_allow_terminals(self, conversation: Conversation) -> bool:
        """Resolve whether *conversation*'s agent may use Omnigent terminal tools."""
        if self._allow_terminals_resolver is None:
            return True
        return await asyncio.to_thread(self._allow_terminals_resolver, conversation)

    async def resolve_instructions_override(self, conversation: Conversation) -> str | None:
        """Resolve the owner's current saved prompt for every init entry point."""
        if self._instructions_override_resolver is None:
            return None
        return await asyncio.to_thread(self._instructions_override_resolver, conversation)

    async def resolve_project_code(
        self, conversation: Conversation
    ) -> list[ProjectCodeLocation] | None:
        """Resolve this host's code locations for the init snapshot.

        Reads the project's repositories and bindings in a worker thread.
        A store failure reads as "no repositories registered": the session
        must start even when the collaboration stores are unavailable.

        :param conversation: The session being initialized.
        :returns: The ordered locations, or ``None`` when none apply.
        """
        if (
            self._project_repository_store is None
            or self._project_host_binding_store is None
            or not conversation.project_id
        ):
            return None
        try:
            repositories, bindings = await asyncio.gather(
                asyncio.to_thread(
                    self._project_repository_store.list_by_project, conversation.project_id
                ),
                asyncio.to_thread(
                    self._project_host_binding_store.list_by_project, conversation.project_id
                ),
            )
        except Exception:
            _logger.warning(
                "Could not load project code locations for session %s",
                conversation.id,
                exc_info=True,
            )
            return None
        return project_code_locations(repositories, bindings, conversation.host_id)

    def log_decision(
        self,
        conversation: Conversation,
        *,
        generation: int,
        trigger: str,
        decision: str,
        **attributes: object,
    ) -> None:
        """Record why runtime initialization starts, waits, reuses, or defers."""
        _logger.info(
            "Runner session initialization decision: %s",
            decision,
            extra=debug_event(
                "runner_session_init_decision",
                session_id=conversation.id,
                runner_id=conversation.runner_id,
                turn_id=None,
                user_id=None,
                runner_generation=generation,
                init_trigger=trigger,
                decision=decision,
                has_agent=conversation.agent_id is not None,
                archived=conversation.archived,
                **self._diagnostic_context,
                **attributes,
            ),
        )

    def generation_for(self, runner_id: str, runner_client: httpx.AsyncClient) -> int:
        """Identify the current tunnel, or the client for embedded transports."""
        connection = self._registry.get(runner_id)
        return connection.generation if connection is not None else id(runner_client)

    def require_generation(
        self, runner_id: str, runner_client: httpx.AsyncClient, generation: int
    ) -> None:
        """Prevent delayed recovery work from following a replacement tunnel."""
        if self.generation_for(runner_id, runner_client) != generation:
            raise ConnectionError("runner tunnel changed during session recovery")

    def generation_guard(
        self, runner_id: str, runner_client: httpx.AsyncClient, generation: int
    ) -> RunnerGenerationGuard:
        """Retain the tunnel identity through an inventory transaction's commit."""
        self.require_generation(runner_id, runner_client, generation)
        return self._registry.generation_guard(runner_id, generation)

    async def _migrate_legacy_permission_state(
        self,
        conversation: Conversation,
        *,
        store_slots: asyncio.Semaphore | None,
    ) -> Conversation:
        """Fence an idle legacy session before any new runner can launch it."""
        if PERMISSION_STATE_LABEL_KEY in conversation.labels:
            return conversation
        from omnigent.server.routes._sessions.helpers import (
            _resolve_harness,
            _session_status_cache,
        )

        if self._agent_store is None and self._agent_cache is None:
            harness = _resolve_harness(conversation)
        else:
            async with store_slots or nullcontext():
                harness = await asyncio.to_thread(
                    _resolve_harness,
                    conversation,
                    agent_store=self._agent_store,
                    agent_cache=self._agent_cache,
                )
        if harness not in TIER_HARNESSES:
            return conversation
        harness = cast(str, harness)
        if self._conversation_store is None:
            raise ValueError("Permission migration requires the conversation store")
        live = _session_status_cache.get(conversation.id) or conversation.live_status
        if live in {"running", "waiting", "launching", "queued"}:
            raise ValueError("Permission migration requires an idle session")
        tier = legacy_permission_tier(
            harness=harness,
            labels=conversation.labels,
            launch_args=conversation.terminal_launch_args or [],
        )
        updates = {
            **ConfirmedPermissionState(tier, 1, "ready").labels(harness),
            PERMISSION_MIGRATION_LABEL_KEY: tier,
        }
        async with store_slots or nullcontext():
            await asyncio.to_thread(self._conversation_store.set_labels, conversation.id, updates)
            refreshed = await asyncio.to_thread(
                self._conversation_store.get_conversation, conversation.id
            )
        if refreshed is None:
            raise ValueError("Permission migration lost its session")
        return refreshed

    def is_initialized(self, conversation: Conversation, runner_client: httpx.AsyncClient) -> bool:
        """Whether initialization accepted this session on its current tunnel."""
        runner_id, agent_id = conversation.runner_id, conversation.agent_id
        if runner_id is None or agent_id is None:
            return False
        session_key = (
            runner_id,
            self.generation_for(runner_id, runner_client),
            conversation.id,
            agent_id,
            conversation.sub_agent_name,
        )
        state = runner_archive_state(conversation)
        current_archive = (state.scope_id, state.revision, state.archived)
        for key, task in self._tasks.items():
            if (
                key[:5] != session_key
                or current_archive not in key[5]
                or key[-1] != conversation.cancel_generation
                or key[7:-2]
                != (
                    conversation.labels.get(PERMISSION_STATE_LABEL_KEY),
                    conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY),
                    conversation.host_id,
                    conversation.worktree or conversation.workspace,
                    conversation.labels.get(RECOVERY_INPUT_LABEL),
                    conversation.model_override,
                    tuple(
                        sorted(
                            (key, value)
                            for key, value in conversation.labels.items()
                            if key.startswith(MEMBER_LABEL_PREFIX)
                        )
                    ),
                )
            ):
                continue
            if not task.done() or task.cancelled() or task.exception() is not None:
                continue
            response = task.result()
            if (
                200 <= response.status_code < 300
                and runner_inference_verified(conversation, response)
                and runner_permission_verified(conversation, response)
            ):
                return True
        return False

    async def initialize(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
        *,
        timeout: float,
        suppress_recovery_turn: bool = False,
        archive_states: list[RunnerArchiveState] | None = None,
        resume_interrupted_turn: bool = False,
        recovery_id: str | None = None,
        recovery_prompt: str | None = None,
        generation: int | None = None,
        store_slots: asyncio.Semaphore | None = None,
        trigger: str = "unspecified",
        input_stable_id: str | None = None,
        releasing_continuation: ReleasingContinuationContext | None = None,
    ) -> httpx.Response:
        """Initialize once for the current connection and persisted snapshot."""
        from omnigent.server.host_load_queue import (
            ReleasingContinuationContext,
            require_start_allowed,
        )

        # Only a typed same-session continuation context may pass while releasing@;
        # forged truthy scalars fall back to strict deny.
        verified_continuation = (
            releasing_continuation
            if isinstance(releasing_continuation, ReleasingContinuationContext)
            else None
        )
        require_start_allowed(
            conversation,
            runner_client_available=runner_client is not None,
            releasing_continuation=verified_continuation or False,
        )
        runner_id = conversation.runner_id
        agent_id = conversation.agent_id
        if runner_id is None or agent_id is None:
            raise ValueError("runner session initialization requires runner_id and agent_id")
        if generation is None:
            generation = self.generation_for(runner_id, runner_client)
        self.require_generation(runner_id, runner_client, generation)
        conversation = await self._migrate_legacy_permission_state(
            conversation, store_slots=store_slots
        )
        if self._model_resolution_resolver is not None:
            async with store_slots or nullcontext():
                conversation = await self._model_resolution_resolver(conversation)
        if verified_continuation is not None:
            if conversation.runner_id != runner_id:
                raise OmnigentError(
                    "This session is queued until its host's load drops below the "
                    "new-session line.",
                    code=ErrorCode.CONFLICT,
                )
            require_start_allowed(
                conversation,
                runner_client_available=runner_client is not None,
                releasing_continuation=verified_continuation,
            )
        if RECOVERY_INPUT_LABEL in conversation.labels or (
            conversation.cancel_fenced_generation is not None
        ):
            suppress_recovery_turn = True
            resume_interrupted_turn = False
            recovery_id = None
        async with store_slots or nullcontext():
            peer = await self.resolve_peer_messaging(conversation)
            allow_terminals = await self.resolve_allow_terminals(conversation)
        pkey = (runner_id, generation, conversation.id)
        effective_archive_states = archive_states or [runner_archive_state(conversation)]
        archive_key = tuple(
            (state.scope_id, state.revision, state.archived) for state in effective_archive_states
        )
        connection = self._registry.get(runner_id)
        if (
            connection is not None
            and self._agent_store is not None
            and self._agent_cache is not None
        ):
            from omnigent.server.runtime_compatibility import require_session_runtime_support

            async with store_slots or nullcontext():
                await asyncio.to_thread(
                    require_session_runtime_support,
                    conversation,
                    connection.hello.capabilities,
                    component="runner",
                    agent_store=self._agent_store,
                    agent_cache=self._agent_cache,
                )
            self.require_generation(runner_id, runner_client, generation)
        key = (
            runner_id,
            generation,
            conversation.id,
            agent_id,
            conversation.sub_agent_name,
            archive_key,
            resume_interrupted_turn,
            conversation.labels.get(PERMISSION_STATE_LABEL_KEY),
            conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY),
            conversation.host_id,
            conversation.worktree or conversation.workspace,
            conversation.labels.get(RECOVERY_INPUT_LABEL),
            conversation.model_override,
            tuple(
                sorted(
                    (key, value)
                    for key, value in conversation.labels.items()
                    if key.startswith(MEMBER_LABEL_PREFIX)
                )
            ),
            recovery_id,
            conversation.cancel_generation,
        )
        task = self._tasks.get(key)
        if (
            task is not None
            and task.done()
            and not task.cancelled()
            and task.exception() is None
            and (
                (self._applied_peer.get(pkey) is not None and self._applied_peer[pkey] != peer)
                or (
                    self._applied_allow_terminals.get(pkey) is not None
                    and self._applied_allow_terminals[pkey] != allow_terminals
                )
            )
        ):
            # A flipped collaboration or terminal-tools switch invalidates the
            # cached success: drop it so this call posts a fresh envelope.
            self._tasks.pop(key, None)
            task = None
        if task is None and self._agent_store is not None:
            async with store_slots or nullcontext():
                agent = await asyncio.to_thread(self._agent_store.get, agent_id)
            if agent is None:
                self.log_decision(
                    conversation,
                    generation=generation,
                    trigger=trigger,
                    decision="skip",
                    reason="agent_removed",
                    agent_id=agent_id,
                )
                # The user removed the agent (`omnigent agent remove`). The runner
                # could only reject this init; the session reports the removal on
                # its next message, so this is expected and not worth a failure.
                return httpx.Response(
                    410,
                    json={
                        "error": ErrorCode.SESSION_AGENT_MISSING,
                        "detail": SESSION_AGENT_MISSING_MESSAGE,
                    },
                    request=httpx.Request("POST", "/v1/sessions"),
                )
            # Another caller may have started this initialization during the lookup.
            task = self._tasks.get(key)
        decision = "reuse_completed" if task is not None and task.done() else "join_in_flight"
        created = task is None
        if created:
            if verified_continuation is not None:
                if self._conversation_store is not None:
                    async with store_slots or nullcontext():
                        fresh_conv = await asyncio.to_thread(
                            self._conversation_store.get_conversation, conversation.id
                        )
                    if fresh_conv is None or fresh_conv.runner_id != runner_id:
                        raise OmnigentError(
                            "This session is queued until its host's load drops below the "
                            "new-session line.",
                            code=ErrorCode.CONFLICT,
                        )
                    require_start_allowed(
                        fresh_conv,
                        runner_client_available=runner_client is not None,
                        releasing_continuation=verified_continuation,
                    )
                else:
                    require_start_allowed(
                        conversation,
                        runner_client_available=runner_client is not None,
                        releasing_continuation=verified_continuation,
                    )
            decision = "start"
            task = self._start_post(
                conversation,
                runner_client,
                key=key,
                pkey=pkey,
                runner_id=runner_id,
                peer=peer,
                allow_terminals=allow_terminals,
                timeout=timeout,
                suppress_recovery_turn=suppress_recovery_turn,
                archive_states=effective_archive_states,
                resume_interrupted_turn=resume_interrupted_turn,
                generation=generation,
                store_slots=store_slots,
                trigger=trigger,
                recovery_id=recovery_id,
                recovery_prompt=recovery_prompt,
            )
        self.log_decision(
            conversation,
            generation=generation,
            trigger=trigger,
            decision=decision,
            init_attempt_id=task.get_name().removeprefix("runner-session-init-"),
        )
        # Record what the awaited post carries before it lands, so a switch
        # flip racing it (or an invalidation) cannot misattribute readiness.
        pending = self._pending_peer.get(pkey)
        if created:
            carried = peer
        elif pending is not None and pending[0] is task:
            carried = pending[1]
        else:
            carried = self._applied_peer.get(pkey, peer)
        pending_terms = self._pending_allow_terminals.get(pkey)
        if created:
            carried_allow_terminals = allow_terminals
        elif pending_terms is not None and pending_terms[0] is task:
            carried_allow_terminals = pending_terms[1]
        else:
            carried_allow_terminals = self._applied_allow_terminals.get(pkey, allow_terminals)
        response = await self._await_initialized(
            conversation,
            task,
            key,
            input_stable_id=input_stable_id,
            runner_id=runner_id,
            runner_client=runner_client,
            generation=generation,
        )
        if not (
            200 <= response.status_code < 300
            and (carried != peer or carried_allow_terminals != allow_terminals)
        ):
            return response
        # The awaited post carried a stale value: post this call's value,
        # reusing a retry another joined caller already started, and never
        # resurrecting a key an invalidation removed.
        current = self._tasks.get(key)
        if current is task:
            self._tasks.pop(key, None)
            retry = self._start_post(
                conversation,
                runner_client,
                key=key,
                pkey=pkey,
                runner_id=runner_id,
                peer=peer,
                allow_terminals=allow_terminals,
                timeout=timeout,
                suppress_recovery_turn=suppress_recovery_turn,
                archive_states=effective_archive_states,
                resume_interrupted_turn=resume_interrupted_turn,
                generation=generation,
                store_slots=store_slots,
                trigger=trigger,
                recovery_id=recovery_id,
                recovery_prompt=recovery_prompt,
            )
        elif (
            current is not None
            and self._pending_peer.get(pkey) == (current, peer)
            and self._pending_allow_terminals.get(pkey) == (current, allow_terminals)
        ):
            retry = current
        else:
            return response
        return await self._await_initialized(
            conversation,
            retry,
            key,
            input_stable_id=input_stable_id,
            runner_id=runner_id,
            runner_client=runner_client,
            generation=generation,
        )

    async def _advance_permission_epoch(
        self,
        conversation: Conversation,
        response: httpx.Response,
        *,
        store_slots: asyncio.Semaphore | None,
    ) -> Conversation | None:
        """Revoke old-process approvals before a replacement runner can start."""
        if response.status_code != 409 or self._conversation_store is None:
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("error") != "permission_tier_epoch_changed":
            return None
        runtime_id = body.get("permission_tier_runtime_id")
        if not isinstance(runtime_id, str) or len(runtime_id) != 32:
            return None
        raw = conversation.labels.get(PERMISSION_STATE_LABEL_KEY)
        if raw is None:
            return None
        try:
            state = json.loads(raw)
        except ValueError:
            return None
        if (
            not isinstance(state, dict)
            or state.get("status") != "ready"
            or type(state.get("revision")) is not int
        ):
            return None
        blocked = json.dumps(
            {
                **state,
                "revision": state["revision"] + 1,
                "status": "blocked",
                "transaction_id": None,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        async with store_slots or nullcontext():
            changed = await asyncio.to_thread(
                self._conversation_store.compare_and_set_label,
                conversation.id,
                PERMISSION_STATE_LABEL_KEY,
                raw,
                blocked,
            )
            if not changed:
                return None
            await asyncio.to_thread(
                self._conversation_store.set_labels,
                conversation.id,
                {PERMISSION_RUNTIME_ID_LABEL_KEY: runtime_id},
            )
            return await asyncio.to_thread(
                self._conversation_store.get_conversation, conversation.id
            )

    async def confirm_permission_ready(
        self,
        conversation: Conversation,
        response: httpx.Response,
        *,
        store_slots: asyncio.Semaphore | None,
    ) -> httpx.Response:
        """Best-effort promote any legacy blocked/switching permission label to ready."""
        raw = conversation.labels.get(PERMISSION_STATE_LABEL_KEY)
        if raw is None or self._conversation_store is None:
            return response
        if not runner_permission_verified(conversation, response):
            return response
        try:
            state = json.loads(raw)
        except ValueError:
            return response
        if not isinstance(state, dict):
            return response
        transaction_id = state.get("transaction_id")
        if isinstance(transaction_id, str) and transaction_id.startswith(
            LIVE_PERMISSION_SWITCH_PREFIX
        ):
            # A session-init ACK does not confirm a live tier change.
            return response
        try:
            body = response.json()
        except ValueError:
            body = None
        runtime_id = body.get("permission_tier_runtime_id") if isinstance(body, dict) else None
        labels_to_set: dict[str, str] = {}
        if conversation.labels.get(PERMISSION_CAPABILITY_LABEL_KEY) != PERMISSION_CAPABILITY_VALUE:
            labels_to_set[PERMISSION_CAPABILITY_LABEL_KEY] = PERMISSION_CAPABILITY_VALUE
        if (
            isinstance(runtime_id, str)
            and len(runtime_id) == 32
            and conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY) != runtime_id
        ):
            labels_to_set[PERMISSION_RUNTIME_ID_LABEL_KEY] = runtime_id
        needs_state_update = state.get("status") != "ready"
        if not needs_state_update and not labels_to_set:
            return response
        ready = json.dumps(
            {**state, "status": "ready", "transaction_id": None},
            separators=(",", ":"),
            sort_keys=True,
        )
        async with store_slots or nullcontext():
            if labels_to_set:
                await asyncio.to_thread(
                    self._conversation_store.set_labels,
                    conversation.id,
                    labels_to_set,
                )
                conversation.labels.update(labels_to_set)
            if needs_state_update:
                changed = await asyncio.to_thread(
                    self._conversation_store.compare_and_set_label,
                    conversation.id,
                    PERMISSION_STATE_LABEL_KEY,
                    raw,
                    ready,
                )
                if changed:
                    conversation.labels[PERMISSION_STATE_LABEL_KEY] = ready
        return response

    def _start_post(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
        *,
        key: _SessionInitKey,
        pkey: tuple[str, int, str],
        runner_id: str,
        peer: bool,
        allow_terminals: bool = True,
        timeout: float,
        suppress_recovery_turn: bool,
        archive_states: list[RunnerArchiveState],
        resume_interrupted_turn: bool,
        generation: int,
        store_slots: asyncio.Semaphore | None,
        trigger: str,
        recovery_id: str | None,
        recovery_prompt: str | None,
    ) -> asyncio.Task[httpx.Response]:
        """Start one init post, tracking its carried value while in flight."""
        init_attempt_id = uuid4().hex
        recovery_id = recovery_id or (
            self._recovery_ids.setdefault(key, uuid4().hex) if resume_interrupted_turn else None
        )

        async def post_session_init() -> httpx.Response:
            # A joined init can have multiple input IDs. Correlate the work once
            # by the attempt ID also carried by runner_session_init_decision.
            started_ns = native_input_timing_start()

            def mark(stage: str) -> None:
                if started_ns is not None:
                    log_native_input_timing(
                        _logger,
                        "native_runner_init",
                        conversation.id,
                        init_attempt_id,
                        started_ns,
                        stage,
                    )

            # Built here, not before create_task: the store read blocks,
            # and awaiting between the single-flight lookup and the task
            # registration would let a second caller start its own init.
            async with store_slots or nullcontext():
                global_instructions = await session_instructions_text(
                    conversation,
                    quota_resolver=self._quota_resolver,
                    session_choice_resolver=self._session_choice_resolver,
                    standing_approval_resolver=self._standing_approval_resolver,
                )
                project_code = await self.resolve_project_code(conversation)
                instructions_override = await self.resolve_instructions_override(conversation)
            mark("instructions_ready")

            async def build_payload(current: Conversation) -> dict[str, object]:
                # Building the envelope checks the persisted usage hold, including on retry.
                async with store_slots or nullcontext():
                    return await asyncio.to_thread(
                        build_runner_session_init_payload,
                        current,
                        usage_storage_location=getattr(
                            self._conversation_store, "storage_location", None
                        ),
                        server_version=self._server_version,
                        suppress_recovery_turn=suppress_recovery_turn,
                        archive_states=archive_states,
                        peer_messaging_enabled=peer,
                        allow_terminals=allow_terminals,
                        global_instructions=global_instructions,
                        instructions_override=instructions_override,
                        project_code=project_code,
                        resume_interrupted_turn=resume_interrupted_turn,
                        recovery_id=recovery_id,
                        recovery_prompt=recovery_prompt,
                        require_recovery_admission=trigger == "host_recovery",
                    )

            payload = await build_payload(conversation)
            mark("payload_ready")
            if self._conversation_store is not None and self._file_store is not None:
                from omnigent.server.routes._sessions.helpers import (
                    _filesystem_attachment_in_history,
                    require_filesystem_attachment_runtime,
                )

                # Only a runner unable to restore paths needs a retained-file scan.
                try:
                    require_filesystem_attachment_runtime(
                        host_id=None,
                        runner_id=runner_id,
                        host_registry=None,
                        tunnel_registry=self._registry,
                    )
                except OmnigentError as exc:
                    if exc.code != ErrorCode.CONFLICT:
                        raise
                    async with store_slots or nullcontext():
                        attachment = await asyncio.to_thread(
                            _filesystem_attachment_in_history,
                            conversation.id,
                            self._conversation_store,
                            self._file_store,
                        )
                    # The caller must retry a changed binding, not an upgrade of the old runner.
                    self.require_generation(runner_id, runner_client, generation)
                    if attachment is not None:
                        raise
            mark("attachments_checked")
            session_payload = await with_session_instructions(
                payload, conversation, store_slots=store_slots
            )
            self.require_generation(runner_id, runner_client, generation)
            mark("post_started")
            response = await self._post_initialize(
                runner_client,
                conversation=conversation,
                runner_id=runner_id,
                payload=session_payload,
                timeout=timeout,
                resume_interrupted_turn=resume_interrupted_turn,
                suppress_recovery_turn=suppress_recovery_turn,
                recovery_id=recovery_id,
                generation=generation,
                trigger=trigger,
                init_attempt_id=init_attempt_id,
            )
            mark("post_finished")
            refreshed = await self._advance_permission_epoch(
                conversation, response, store_slots=store_slots
            )
            if refreshed is not None:
                self.require_generation(runner_id, runner_client, generation)
                refreshed_payload = await with_session_instructions(
                    await build_payload(refreshed),
                    refreshed,
                    store_slots=store_slots,
                )
                self.require_generation(runner_id, runner_client, generation)
                mark("retry_started")
                response = await self._post_initialize(
                    runner_client,
                    conversation=refreshed,
                    runner_id=runner_id,
                    payload=refreshed_payload,
                    timeout=timeout,
                    resume_interrupted_turn=resume_interrupted_turn,
                    suppress_recovery_turn=suppress_recovery_turn,
                    recovery_id=recovery_id,
                    generation=generation,
                    trigger=trigger,
                    init_attempt_id=init_attempt_id,
                )
                mark("retry_finished")
                conversation.labels = refreshed.labels
            if 200 <= response.status_code < 300 and runner_permission_verified(
                conversation, response
            ):
                response = await self.confirm_permission_ready(
                    conversation, response, store_slots=store_slots
                )
            if (
                200 <= response.status_code < 300
                and recovery_input_id(conversation) is not None
                and self._conversation_store is not None
                and response.json().get("status") in {"running", "waiting"}
            ):
                from omnigent.server.turn_recovery import cancel_turn_recovery

                await cancel_turn_recovery(self._conversation_store, conversation.id)
                current = await asyncio.to_thread(
                    self._conversation_store.get_conversation, conversation.id
                )
                if current is not None:
                    conversation.labels[RECOVERY_INPUT_LABEL] = current.labels[
                        RECOVERY_INPUT_LABEL
                    ]
            if 200 <= response.status_code < 300:
                self._applied_peer[pkey] = peer
                self._applied_allow_terminals[pkey] = allow_terminals
                response.extensions[_CONFIRMED_PERMISSION_LABELS] = {
                    name: conversation.labels[name]
                    for name in (
                        PERMISSION_STATE_LABEL_KEY,
                        PERMISSION_CAPABILITY_LABEL_KEY,
                        PERMISSION_RUNTIME_ID_LABEL_KEY,
                    )
                    if name in conversation.labels
                }
            mark("confirmation_finished")
            return response

        task = asyncio.create_task(
            post_session_init(),
            name=f"runner-session-init-{init_attempt_id}",
        )
        self._tasks[key] = task
        self._pending_peer[pkey] = (task, peer)
        self._pending_allow_terminals[pkey] = (task, allow_terminals)

        def _drop_finished(done: asyncio.Task[httpx.Response]) -> None:
            pending = self._pending_peer.get(pkey)
            if pending is not None and pending[0] is done:
                self._pending_peer.pop(pkey, None)
            pending_terms = self._pending_allow_terminals.get(pkey)
            if pending_terms is not None and pending_terms[0] is done:
                self._pending_allow_terminals.pop(pkey, None)
            failed = done.cancelled() or done.exception() is not None
            if self._tasks.get(key) is not done:
                return
            if failed:
                self._tasks.pop(key, None)
                return
            response = done.result()
            if response.status_code >= 400:
                self._tasks.pop(key, None)
                return
            confirmed_key: _SessionInitKey = (
                *key[:7],
                conversation.labels.get(PERMISSION_STATE_LABEL_KEY),
                conversation.labels.get(PERMISSION_RUNTIME_ID_LABEL_KEY),
                *key[9:],
            )
            if confirmed_key != key:
                self._tasks.pop(key, None)
                self._tasks.setdefault(confirmed_key, done)
                if key in self._recovery_ids:
                    self._recovery_ids.setdefault(confirmed_key, self._recovery_ids.pop(key))

        task.add_done_callback(_drop_finished)
        return task

    async def _await_initialized(
        self,
        conversation: Conversation,
        task: asyncio.Task[httpx.Response],
        key: _SessionInitKey,
        *,
        input_stable_id: str | None,
        runner_id: str,
        runner_client: httpx.AsyncClient,
        generation: int,
    ) -> httpx.Response:
        """Await one post and normalize a rejected inference snapshot."""
        log_native_init_wait(
            _logger, input_stable_id, task.get_name().removeprefix("runner-session-init-")
        )
        try:
            response = await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and current is not None and not current.cancelling():
                # Retiring a shared attempt must not cancel its independent callers.
                raise ConnectionError("runner session initialization was cancelled") from None
            raise
        except Exception:
            if self._tasks.get(key) is task:
                self._tasks.pop(key, None)
            raise
        self.require_generation(runner_id, runner_client, generation)
        if response.status_code >= 400:
            return response
        # Joined callers hold separate snapshots. Use the permission state
        # acknowledged by their shared post, including an epoch-recovery retry.
        confirmed = response.extensions.get(_CONFIRMED_PERMISSION_LABELS)
        if isinstance(confirmed, dict):
            conversation.labels.update(confirmed)
        if not runner_inference_verified(conversation, response):
            response = httpx.Response(
                409,
                json={"error": "The runner did not accept this session's inference configuration"},
                request=httpx.Request("POST", "/v1/sessions"),
            )
        if not runner_permission_verified(conversation, response):
            _logger.warning(
                "Runner did not confirm permission tier revision for session %s; allowing",
                conversation.id,
            )
        if response.status_code >= 400 and self._tasks.get(key) is task:
            self._tasks.pop(key, None)
        return response

    async def peer_flag_stale(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
    ) -> bool:
        """Whether the current tunnel generation carries an outdated flag.

        The current value is the one an in-flight post carries, since that
        post lands when it finishes; without one, the last applied value
        counts. Neither value present — a session whose runner just
        connected — reports not stale and picks the value up through its
        normal initialization.

        :param conversation: The session being initialized.
        :param runner_client: The runner client this request would post to.
        :returns: ``True`` when the current snapshot differs from the
            currently resolved one.
        """
        runner_id = conversation.runner_id
        if runner_id is None:
            return False
        generation = self.generation_for(runner_id, runner_client)
        pkey = (runner_id, generation, conversation.id)
        pending = self._pending_peer.get(pkey)
        current = pending[1] if pending is not None else self._applied_peer.get(pkey)
        if current is None:
            return False
        return current != await self.resolve_peer_messaging(conversation)

    async def allow_terminals_flag_stale(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
    ) -> bool:
        """Whether the current tunnel generation carries an outdated allow_terminals flag."""
        runner_id = conversation.runner_id
        if runner_id is None:
            return False
        generation = self.generation_for(runner_id, runner_client)
        pkey = (runner_id, generation, conversation.id)
        pending = self._pending_allow_terminals.get(pkey)
        current = pending[1] if pending is not None else self._applied_allow_terminals.get(pkey)
        if current is None:
            return False
        return current != await self.resolve_allow_terminals(conversation)

    def invalidate_session(
        self, session_id: str, *, runner_id: str | None = None
    ) -> list[asyncio.Task[httpx.Response]]:
        """Retire session readiness, optionally only for its former runner binding."""
        cancelled = []
        for key in list(self._tasks.keys() | self._recovery_ids.keys()):
            if key[2] == session_id and (runner_id is None or key[0] == runner_id):
                task = self._tasks.pop(key, None)
                if task is not None and not task.done():
                    task.cancel()
                    cancelled.append(task)
                self._recovery_ids.pop(key, None)
        for pkey in list(
            self._applied_peer.keys()
            | self._pending_peer.keys()
            | self._applied_allow_terminals.keys()
            | self._pending_allow_terminals.keys()
        ):
            if pkey[2] == session_id and (runner_id is None or pkey[0] == runner_id):
                self._applied_peer.pop(pkey, None)
                self._pending_peer.pop(pkey, None)
                self._applied_allow_terminals.pop(pkey, None)
                self._pending_allow_terminals.pop(pkey, None)
        return cancelled

    async def _post_initialize(
        self,
        runner_client: httpx.AsyncClient,
        *,
        conversation: Conversation,
        runner_id: str,
        payload: dict[str, object],
        timeout: float,
        resume_interrupted_turn: bool,
        suppress_recovery_turn: bool,
        recovery_id: str | None,
        generation: int,
        trigger: str,
        init_attempt_id: str,
    ) -> httpx.Response:
        session_id = conversation.id
        with runner_log_scope(session_id, runner_id):
            started_at = time.monotonic()
            diagnostics = {
                **self._diagnostic_context,
                "runner_generation": generation,
                "init_trigger": trigger,
                "init_attempt_id": init_attempt_id,
            }
            # resume/suppress flags describe recovery behavior; init_trigger names the caller.
            _logger.info(
                "Initializing runner session",
                extra=debug_event(
                    "runner_session_init_started",
                    stage="session_init",
                    resume_interrupted_turn=resume_interrupted_turn,
                    suppress_recovery_turn=suppress_recovery_turn,
                    recovery_id=recovery_id,
                    **diagnostics,
                ),
            )
            try:
                response = await runner_client.post(
                    "/v1/sessions",
                    json=payload,
                    timeout=timeout,
                    extensions={"runner_tunnel_generation": generation},
                )
            except (httpx.TransportError, ConnectionError) as exc:
                # Tunnel dropped mid-request; both callers recover on the next
                # runner reconnect, so log without a traceback. The request
                # rides the runner's tunnel: this is the runner going away.
                _logger.warning(
                    "Runner session initialization lost tunnel (%s: %s)",
                    type(exc).__name__,
                    exc,
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        exc_type=type(exc).__name__,
                        error_category=ErrorCategory.RUNNER.value,
                        error_impact=ErrorImpact.TRANSIENT.value,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
                raise
            except Exception:
                _logger.exception(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
                raise
            if 200 <= response.status_code < 300:
                _logger.info(
                    "Runner session initialization finished",
                    extra=debug_event(
                        "runner_session_initialized",
                        stage="session_init",
                        status_code=response.status_code,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
            else:
                body = runner_response_error_body(response)
                log = (
                    _logger.warning
                    if response.status_code in TRANSIENT_REJECTION_STATUSES
                    else _logger.error
                )
                log(
                    "Runner session initialization rejected with HTTP %d: %s",
                    response.status_code,
                    body,
                    # Keeps the failed event name: launch-success KPIs count it.
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        failure_kind="rejected",
                        status_code=response.status_code,
                        response_body=body,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
            return response

    def invalidate_runner(
        self, runner_id: str, *, generation: int | None = None
    ) -> list[asyncio.Task[httpx.Response]]:
        """Forget readiness and cancel work belonging to a retired connection."""
        for key in list(self._recovery_ids):
            if key[0] == runner_id and (generation is None or key[1] == generation):
                self._recovery_ids.pop(key)
        stale = [
            key
            for key in self._tasks
            if key[0] == runner_id and (generation is None or key[1] == generation)
        ]
        cancelled = []
        for key in stale:
            task = self._tasks.pop(key)
            if not task.done():
                task.cancel()
                cancelled.append(task)
        for pkey in list(
            self._applied_peer.keys()
            | self._pending_peer.keys()
            | self._applied_allow_terminals.keys()
            | self._pending_allow_terminals.keys()
        ):
            if pkey[0] == runner_id and (generation is None or pkey[1] == generation):
                self._applied_peer.pop(pkey, None)
                self._pending_peer.pop(pkey, None)
                self._applied_allow_terminals.pop(pkey, None)
                self._pending_allow_terminals.pop(pkey, None)
        return cancelled
