"""Pure composition of route layers and session-role instructions."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_capabilities import InstructionDelivery
from omnigent.harness_plugins import (
    capability_for_harness,
    harness_labels,
    native_agents,
    product_agent_harnesses,
    valid_harnesses,
)
from omnigent.stores.global_instructions_store import GlobalInstructionRevision

_logger = logging.getLogger(__name__)

INSTRUCTION_SIZE_REMINDER_CHARS = 10_000
# Fits MySQL TEXT (65,535 bytes max) without a migration.
SESSION_PROMPT_MAX_BYTES = 60 * 1024


def validate_session_prompt(text: str | None) -> str | None:
    if text is not None and "\x00" in text:
        raise ValueError("session_prompt cannot contain NUL")
    if text is not None and len(text.encode("utf-8")) > SESSION_PROMPT_MAX_BYTES:
        raise ValueError(
            f"session_prompt exceeds the {SESSION_PROMPT_MAX_BYTES // 1024} KiB limit"
        )
    return text


@dataclass(frozen=True)
class InstructionAgent:
    key: str
    display_name: str
    harnesses: tuple[str, ...]
    subject: tuple[str, str]

    def as_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "display_name": self.display_name,
            "harnesses": list(self.harnesses),
            "subject": {"name": self.subject[0], "harness": self.subject[1]},
        }


def _canonical(harness: str) -> str:
    if harness.startswith("acp:"):
        return harness
    normalized = harness.replace("_", "-")
    return canonicalize_harness(normalized) or normalized


def instruction_agents() -> list[InstructionAgent]:
    """One descriptor set for editable layers, route previews and runtime selection."""
    natives = tuple(agent for agent in native_agents() if len(agent.key) <= 64)
    labels = harness_labels()
    harnesses = set(valid_harnesses())
    from omnigent.onboarding.acp_auth import acp_agents

    try:
        configured = acp_agents()
    except (OSError, ValueError):
        _logger.warning("instruction-agents/acp-config-unavailable")
        configured = []
    for agent in configured:
        harness = f"acp:{agent.slug}"
        harnesses.add(harness)
        labels[harness] = agent.name
    products = {agent.key: agent for agent in natives}
    by_product: dict[str, set[str]] = {agent.key: {agent.harness} for agent in natives}
    remaining = []
    for harness in sorted(harnesses):
        canonical = _canonical(harness)
        # Preserve the existing product layer for native and SDK spellings.
        product = canonical.removeprefix("native-").removesuffix("-native").removesuffix("-sdk")
        if product in products:
            by_product[product].add(canonical)
        else:
            remaining.append(canonical)
    result = [
        InstructionAgent(
            a.key,
            a.display_name,
            tuple(sorted(by_product[a.key], key=lambda h: (h != a.harness, h))),
            (a.agent_name, a.harness),
        )
        for a in natives
    ]
    product_names = {harness: name for name, harness in product_agent_harnesses().items()}
    seen = {harness for agent in result for harness in agent.harnesses}
    for harness in remaining:
        capability = capability_for_harness(harness)
        if (
            harness in seen
            or len(harness) > 64
            or not capability
            or capability.instruction_delivery
            in {InstructionDelivery.UNKNOWN, InstructionDelivery.NOT_DELIVERED}
        ):
            continue
        seen.add(harness)
        result.append(
            InstructionAgent(
                harness,
                labels.get(harness, harness),
                (harness,),
                (product_names.get(harness, harness), harness),
            )
        )
    return result


def agent_key_for_harness(harness: str | None) -> str | None:
    if harness is None:
        return None
    normalized = _canonical(harness)
    descriptors = instruction_agents()
    match = next((a.key for a in descriptors if normalized in a.harnesses), None)
    if match is not None:
        return match
    # Older sessions also used reversed native spellings not in the alias registry.
    product = normalized.removeprefix("native-").removesuffix("-native").removesuffix("-sdk")
    native_keys = {agent.key for agent in native_agents()}
    return next((a.key for a in descriptors if a.key == product and a.key in native_keys), None)


def quota_product_for_harness(
    harness: str | None,
    *,
    host_capabilities: Sequence[str] | None = None,
    acp_command: str | None = None,
) -> str | None:
    """Resolve the quota product a harness draws from without altering GI scopes."""
    if harness is None:
        return None
    normalized = _canonical(harness)
    if normalized == "ag-acp":
        return "antigravity"
    if normalized.startswith("acp:"):
        from omnigent.acp_cli_harnesses import is_antigravity_acp_command
        from omnigent.host.frames import CAP_AGY_ACP_PERMISSIONS_PREFIX

        if acp_command is not None:
            if is_antigravity_acp_command(acp_command):
                return "antigravity"
            return agent_key_for_harness(harness)
        if host_capabilities is not None and (
            f"{CAP_AGY_ACP_PERMISSIONS_PREFIX}{normalized}" in host_capabilities
            or f"{CAP_AGY_ACP_PERMISSIONS_PREFIX}{harness}" in host_capabilities
        ):
            return "antigravity"
        if normalized == "acp:ag":
            from omnigent.onboarding.acp_auth import acp_agents

            try:
                local_cmd = next(
                    (agent.command for agent in acp_agents() if f"acp:{agent.slug}" == normalized),
                    None,
                )
            except (OSError, ValueError):
                local_cmd = None
            if local_cmd is None or is_antigravity_acp_command(local_cmd):
                return "antigravity"
            return agent_key_for_harness(harness)
    return agent_key_for_harness(harness)


@dataclass(frozen=True)
class RouteInstructions:
    """The route text and its contributing, nonblank revisions in received order."""

    text: str
    revisions: tuple[GlobalInstructionRevision, ...]


def compose_route(layers: Sequence[GlobalInstructionRevision]) -> RouteInstructions:
    """Join shared → agent → host, unless a nonblank independent setting replaces them."""
    by_scope = {layer.scope: layer for layer in layers if layer.text.strip()}
    scopes = ("independent",) if "independent" in by_scope else ("shared", "agent", "host")
    revisions = tuple(by_scope[scope] for scope in scopes if scope in by_scope)
    return RouteInstructions("\n\n".join(layer.text for layer in revisions), revisions)


def select_role_layers(
    revisions: Sequence[GlobalInstructionRevision],
    role: Literal["parent", "child"],
    host_id: str | None,
    agent_key: str | None,
) -> list[GlobalInstructionRevision]:
    """Select a role's independent cell, or shared → agent → host revisions."""
    by_key = {
        (revision.agent_key, revision.host_id): revision
        for revision in revisions
        if revision.scope == role and revision.text.strip()
    }
    if agent_key and host_id and (independent := by_key.get((agent_key, host_id))):
        return [independent]
    keys = [("", "")]
    if agent_key:
        keys.append((agent_key, ""))
    if host_id:
        keys.append(("", host_id))
    return [by_key[key] for key in keys if key in by_key]


def compose_role(selected: Sequence[GlobalInstructionRevision]) -> str:
    """Join selected role revisions without trimming their text."""
    return "\n\n".join(revision.text for revision in selected)


def compose_session_text(
    route_text: str,
    *,
    has_parent: bool,
    spawn: bool,
    parent_text: str = "",
    child_text: str = "",
    quota_line: str = "",
    session_text: str = "",
) -> str:
    """Append the session's role block, outside the route's independent override."""
    parts = [route_text]
    if has_parent:
        parts.append(child_text)
    elif spawn and parent_text.strip():
        parts.extend((parent_text, quota_line))
    parts.append(session_text)
    return "\n\n".join(part for part in parts if part.strip())
