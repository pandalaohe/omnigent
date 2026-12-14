"""Versioned server-to-runner session initialization payloads."""

from __future__ import annotations

import math
from typing import Literal, TypeAlias
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.entities import Conversation
from omnigent.stores.conversation_store import drop_server_secret_labels

SessionInitProtocolVersion: TypeAlias = Literal[2]
SESSION_INIT_PROTOCOL_VERSION: SessionInitProtocolVersion = 2
SESSION_INIT_PAYLOAD_KEY = "session_init"


class RunnerArchiveState(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """One archive operation's revision in its own stable root namespace."""

    scope_id: str
    revision: int = Field(ge=0)
    archived: bool


class ProjectCodeLocation(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """One of a host's project repositories the agent should know about.

    :param name: The registered repository name.
    :param role: ``"code"`` for the repository the agent changes,
        ``"related"`` for the rest.
    :param folder: The repository folder on this host.
    :param remote_url: Credential-free remote, or ``""``.
    :param default_branch: Default branch, or ``""``.
    """

    name: str
    role: str
    folder: str
    remote_url: str
    default_branch: str


def runner_archive_state(conversation: Conversation) -> RunnerArchiveState:
    """Project one conversation's own archive-operation revision."""
    revision = conversation.archive_revision
    return RunnerArchiveState(
        scope_id=conversation.id,
        revision=revision,
        archived=(
            conversation.archived and conversation.archive_close_requested_revision == revision
        ),
    )


class RunnerSessionInitSnapshot(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """Server-owned session state needed while starting a runner session."""

    model_config = ConfigDict(extra="ignore")

    created_at: int
    updated_at: int
    workspace: str | None = None
    worktree: str | None = None
    host_id: str | None = None
    runner_id: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    reasoning_effort: str | None = None
    model_override: str | None = None
    harness_override: str | None = None
    cost_control_mode_override: str | None = None
    terminal_launch_args: list[str] | None = None
    external_session_id: str | None = None
    parent_session_id: str | None = None
    root_session_id: str | None = None
    archived: bool = False
    archive_revision: int = 0
    archive_fenced: bool = False
    archive_states: list[RunnerArchiveState] = Field(default_factory=list)
    cancel_generation: int = Field(default=0, ge=0)
    peer_messaging_enabled: bool = False
    allow_terminals: bool = True
    global_instructions: str | None = None
    instructions_override: str | None = None
    project_code: list[ProjectCodeLocation] | None = None
    inference_config: dict[str, object] | None = None
    # Recorded cost of this session alone, excluding sessions it spawned; a
    # native harness resumes its running cost total from it.
    own_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


def _own_cost_usd(conversation: Conversation) -> float | None:
    """
    Return the session's own recorded cost for the init snapshot.

    :param conversation: Session whose ``session_usage`` holds its own spend,
        e.g. ``{"total_cost_usd": 1.25}``.
    :returns: The positive cost in USD, or ``None`` when none is recorded.
    """
    cost = (conversation.session_usage or {}).get("total_cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    try:
        value = float(cost)
    except OverflowError:  # an integer too large for a float
        return None
    return value if math.isfinite(value) and value > 0 else None


class RunnerSessionInitEnvelope(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """Metadata a current server can send instead of runner callback reads."""

    model_config = ConfigDict(extra="ignore")

    protocol_version: SessionInitProtocolVersion
    server_version: str
    session_id: str
    agent_id: str
    sub_agent_name: str | None = None
    snapshot: RunnerSessionInitSnapshot
    # When True the runner must skip crash-recovery turn detection on this
    # create_session call.  Set by the server whenever it calls session-init
    # immediately before forwarding a message — the forward carries the
    # message, so a recovery turn started from history would process it twice
    # (once from the recovery path, once from the buffered forward).
    suppress_recovery_turn: bool = False
    # Resume an interrupted task in its existing session.
    resume_interrupted_turn: bool = False
    recovery_id: str | None = None
    recovery_prompt: str | None = None
    # Admit host recovery against durable input after local setup finishes.
    require_recovery_admission: bool = False
    # The relay lets a pane-inferred status only annotate a running turn; an older
    # server would let it reopen one a hook just closed.
    accepts_inferred_status: bool = False
    # The relay records an ``input_only`` failure under its own response id and
    # keeps the tracked turn; an older server would end that turn instead.
    accepts_input_only_failures: bool = False
    # Whether the server can route. The runner holds no routing backends of
    # its own, so this is how it learns to advertise ``sys_advise_models``.
    smart_routing_available: bool = False
    # Extra instructions from registered features, for native launches. The server sends
    # the text, or "" to clear it. It leaves the field out when a provider read fails, and
    # older servers never send it; either way, the runner keeps the text it already has.
    session_instructions: str | None = None


def build_runner_session_init_payload(
    conversation: Conversation,
    *,
    server_version: str,
    suppress_recovery_turn: bool = False,
    archive_states: list[RunnerArchiveState] | None = None,
    peer_messaging_enabled: bool = False,
    allow_terminals: bool | None = True,
    global_instructions: str | None = None,
    instructions_override: str | None = None,
    project_code: list[ProjectCodeLocation] | None = None,
    resume_interrupted_turn: bool = False,
    recovery_id: str | None = None,
    usage_storage_location: str | None = None,
    recovery_prompt: str | None = None,
    require_recovery_admission: bool = False,
    smart_routing_available: bool | None = None,
) -> dict[str, object]:
    """Build the versioned initialization fields appended to the legacy body.

    ``project_code`` appears in the payload only when supplied, so a
    session without one keeps the payload byte-identical to before the
    field existed.

    :param smart_routing_available: The routing answer to stamp. ``None`` stamps
        this process's own answer: the builder runs on the server, the only
        process that can route, so no call site has to remember to pass it.
    """
    from omnigent.inference_config import snapshot_runtime_config

    if usage_storage_location is not None:
        from omnigent.server.routes.usage import _resolve_session_harness
        from omnigent.server.usage_cutover import active_hold

        if active_hold(usage_storage_location, conversation, _resolve_session_harness) is not None:
            suppress_recovery_turn = True
            resume_interrupted_turn = False

    if conversation.agent_id is None:
        raise ValueError("runner session initialization requires an agent_id")
    if smart_routing_available is None:
        from omnigent.runtime import routing_stamp

        smart_routing_available = routing_stamp()
    own_archive_state = runner_archive_state(conversation)
    effective_archive_states = (
        archive_states if archive_states is not None else [own_archive_state]
    )
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version=server_version,
        session_id=conversation.id,
        agent_id=conversation.agent_id,
        sub_agent_name=conversation.sub_agent_name,
        suppress_recovery_turn=suppress_recovery_turn,
        resume_interrupted_turn=resume_interrupted_turn,
        recovery_id=(recovery_id or uuid4().hex) if resume_interrupted_turn else None,
        recovery_prompt=recovery_prompt,
        require_recovery_admission=require_recovery_admission,
        accepts_inferred_status=True,
        accepts_input_only_failures=True,
        smart_routing_available=smart_routing_available,
        snapshot=RunnerSessionInitSnapshot(
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            workspace=conversation.workspace,
            worktree=conversation.worktree,
            host_id=conversation.host_id,
            runner_id=conversation.runner_id,
            labels=drop_server_secret_labels(conversation.labels),
            reasoning_effort=conversation.reasoning_effort,
            model_override=conversation.model_override,
            harness_override=conversation.harness_override,
            cost_control_mode_override=conversation.cost_control_mode_override,
            terminal_launch_args=conversation.terminal_launch_args,
            external_session_id=conversation.external_session_id,
            parent_session_id=conversation.parent_conversation_id,
            root_session_id=conversation.root_conversation_id,
            archived=conversation.archived,
            archive_revision=conversation.archive_revision,
            archive_fenced=own_archive_state.archived,
            archive_states=effective_archive_states,
            cancel_generation=conversation.cancel_generation,
            peer_messaging_enabled=peer_messaging_enabled,
            allow_terminals=True if allow_terminals is None else allow_terminals,
            global_instructions=global_instructions,
            instructions_override=instructions_override,
            project_code=project_code,
            inference_config=snapshot_runtime_config(conversation.inference_snapshot),
            own_cost_usd=_own_cost_usd(conversation),
        ),
    )
    excluded_snapshot_fields: set[str] = set()
    if project_code is None:
        excluded_snapshot_fields.add("project_code")
    if allow_terminals is None:
        excluded_snapshot_fields.add("allow_terminals")
    excluded_fields: dict[str, bool | set[str]] = {"session_instructions": True}
    if excluded_snapshot_fields:
        excluded_fields["snapshot"] = excluded_snapshot_fields
    return {
        "session_id": conversation.id,
        "agent_id": conversation.agent_id,
        "sub_agent_name": conversation.sub_agent_name,
        # Leave the field out, so that with no provider registered the init message is
        # exactly what it was before the field existed. with_session_instructions adds
        # the field when a provider is registered.
        SESSION_INIT_PAYLOAD_KEY: envelope.model_dump(mode="json", exclude=excluded_fields),
    }


class RunnerInferenceConfigMismatch(ValueError):
    """A session cannot share a runner carrying another saved provider configuration."""


def validate_runner_inference_config(expected: dict[str, object] | None) -> None:
    """Require the session to use the provider map the runner loaded at launch."""
    from omnigent.inference_config import load_runtime_inference_config

    actual = load_runtime_inference_config({})
    expected = expected or {}
    if any(actual.get(key, {}) != expected.get(key, {}) for key in ("providers", "inference")):
        raise RunnerInferenceConfigMismatch(
            "This runner has a different saved provider configuration; launch a new runner."
        )


def parse_runner_session_init_envelope(
    body: dict[str, object],
) -> RunnerSessionInitEnvelope | None:
    """Return a supported envelope, or ``None`` for the removable legacy path."""
    raw = body.get(SESSION_INIT_PAYLOAD_KEY)
    if not isinstance(raw, dict):
        return None
    if raw.get("protocol_version") != SESSION_INIT_PROTOCOL_VERSION:
        return None
    try:
        return RunnerSessionInitEnvelope.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("invalid runner session initialization envelope") from exc
