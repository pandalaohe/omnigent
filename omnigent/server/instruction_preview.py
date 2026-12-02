"""Render the instruction text a route or session receives from Omnigent."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES, is_acp_harness
from omnigent.harness_aliases import canonicalize_harness, native_terminal_name
from omnigent.runtime.instruction_layers import (
    compose_role,
    compose_route,
    compose_session_text,
    select_role_layers,
)
from omnigent.runtime.prompt import (
    WORKSPACE_IMAGE_INSTRUCTION,
    InstructionPart,
    instruction_parts,
    native_startup_instruction_parts,
    opencode_startup_tool_schemas,
    session_instruction_parts,
)
from omnigent.spec import AgentSpec
from omnigent.stores.global_instructions_store import GlobalInstructionRevision


def _route_layers(
    revisions: Sequence[GlobalInstructionRevision], host_id: str | None, agent_key: str | None
) -> list[GlobalInstructionRevision]:
    keys = {("shared", "", "")}
    if agent_key:
        keys.add(("agent", agent_key, ""))
    if host_id:
        keys.add(("host", "", host_id))
    if host_id and agent_key:
        keys.add(("independent", agent_key, host_id))
    return [r for r in revisions if (r.scope, r.agent_key, r.host_id) in keys]


def _layer_part(revision: GlobalInstructionRevision, *, sent: bool) -> dict[str, Any]:
    return {
        "kind": f"{revision.scope}_block"
        if revision.scope in {"parent", "child"}
        else "user_layers",
        "text": revision.text,
        "chars": len(revision.text),
        "scope": revision.scope,
        "agent_key": revision.agent_key,
        "host_id": revision.host_id,
        "revision_id": revision.id,
        "sent": sent,
        "readonly": False,
    }


def _framework_part(part: InstructionPart) -> dict[str, Any]:
    return {
        "kind": part.kind,
        "text": part.text,
        "chars": len(part.text or ""),
        "sent": True,
        "readonly": True,
    }


def _resolve_acp_flags(
    harness: str | None,
    spec: AgentSpec | None,
) -> tuple[bool, bool]:
    """Resolve ``(omnigent_mcp, inject_system_prompt)`` matching ACP startup."""
    canonical = canonicalize_harness(harness)
    acp_row = ACP_CLI_HARNESSES.get(canonical or "")
    omnigent_mcp = acp_row.omnigent_mcp if acp_row is not None else True
    inject_system_prompt = True
    cfg = (
        spec.executor.config if spec is not None and isinstance(spec.executor.config, dict) else {}
    )
    embedded = cfg.get("acp_agent")
    if isinstance(embedded, dict):
        if isinstance(embedded.get("omnigent_mcp"), bool):
            omnigent_mcp = embedded["omnigent_mcp"]
        if isinstance(embedded.get("inject_system_prompt"), bool):
            inject_system_prompt = embedded["inject_system_prompt"]
        return omnigent_mcp, inject_system_prompt
    explicit_mcp = cfg.get("omnigent_mcp") if isinstance(cfg.get("omnigent_mcp"), bool) else None
    explicit_inject = (
        cfg.get("inject_system_prompt")
        if isinstance(cfg.get("inject_system_prompt"), bool)
        else None
    )
    if explicit_mcp is not None:
        omnigent_mcp = explicit_mcp
    if explicit_inject is not None:
        inject_system_prompt = explicit_inject
    if acp_row is None and canonical == "acp":
        raw_harness = harness if isinstance(harness, str) and harness.startswith("acp:") else None
        if raw_harness is None:
            cfg_harness = cfg.get("harness")
            if isinstance(cfg_harness, str) and cfg_harness.startswith("acp:"):
                raw_harness = cfg_harness
        slug = raw_harness.removeprefix("acp:").strip() if raw_harness else ""
        entry: Any = None
        try:
            from omnigent.onboarding.acp_auth import acp_agents

            configured = acp_agents()
            if slug:
                entry = next(
                    (item for item in configured if getattr(item, "slug", None) == slug),
                    None,
                )
            else:
                entry = configured[0] if configured else None
        except (OSError, ValueError, RuntimeError):
            entry = None
        if entry is not None:
            if explicit_mcp is None:
                omnigent_mcp = bool(getattr(entry, "omnigent_mcp", True))
            if explicit_inject is None:
                inject_system_prompt = bool(getattr(entry, "inject_system_prompt", True))
    return omnigent_mcp, inject_system_prompt


def preview_instructions(
    revisions: Sequence[GlobalInstructionRevision],
    *,
    host_id: str | None,
    agent_key: str | None,
    spec: AgentSpec | None,
    name: str,
    harness: str | None,
    has_parent: bool,
    spawn: bool,
    peer: bool,
    quota_line: str = "",
    choice_line: str = "",
    standing_approval_line: str = "",
    session_prompt: str = "",
    browser_tools_advertised: bool | None = None,
    panel_tools_advertised: bool | None = None,
) -> dict[str, Any]:
    """Render known delivery bytes and label every visible revision."""
    candidates = _route_layers(revisions, host_id, agent_key)
    effective = compose_route(candidates)
    role = "child" if has_parent else "parent" if spawn else None
    role_layers = select_role_layers(revisions, role, host_id, agent_key) if role else []
    role_text = compose_role(role_layers)
    sent_layers = list(effective.revisions) + role_layers
    if has_parent or not spawn:
        choice_line = ""
    if choice_line:
        quota_line = ""
    global_text = compose_session_text(
        effective.text,
        has_parent=has_parent,
        spawn=spawn,
        parent_text=role_text if role == "parent" else "",
        child_text=role_text if role == "child" else "",
        quota_line=quota_line,
    )
    global_text = "\n\n".join(
        part for part in (global_text, choice_line, standing_approval_line) if part
    )
    global_text = compose_session_text(
        global_text,
        has_parent=False,
        spawn=False,
        session_text=session_prompt,
    )
    sent_user_parts = [_layer_part(r, sent=True) for r in sent_layers]
    if role == "parent" and role_text.strip() and quota_line:
        sent_user_parts.append(_framework_part(InstructionPart("quota_line", quota_line)))
    if choice_line:
        sent_user_parts.append(_framework_part(InstructionPart("session_choice", choice_line)))
    if standing_approval_line:
        sent_user_parts.append(
            _framework_part(InstructionPart("standing_approval", standing_approval_line))
        )
    if session_prompt:
        sent_user_parts.append(_framework_part(InstructionPart("session_prompt", session_prompt)))
    replaced = [_layer_part(r, sent=False) for r in candidates if r not in sent_layers]
    terminal = native_terminal_name(harness)
    canonical = canonicalize_harness(harness)
    acp_omnigent_mcp, acp_inject_system_prompt = (
        _resolve_acp_flags(harness, spec) if is_acp_harness(canonical) else (True, True)
    )
    acp_inject_suppressed = is_acp_harness(canonical) and not acp_inject_system_prompt
    if spec is None:
        user_parts = (
            [{**part, "sent": False} for part in sent_user_parts]
            if acp_inject_suppressed
            else sent_user_parts
        )
        rendered_text = "" if acp_inject_suppressed else global_text
        return {
            "subject": {"name": name, "harness": harness},
            "parts": user_parts + replaced,
            "text": rendered_text,
            "total_chars": len(rendered_text),
            "framework_unavailable": True,
        }
    session = session_instruction_parts(
        global_text or None,
        workspace=None,
        worktree=None,
        peer_messaging_enabled=peer,
        has_parent=has_parent,
    )
    native = terminal is not None and terminal != "opencode"
    browser_unresolved = False
    panel_unresolved = False
    if native:
        delivered = native_startup_instruction_parts(
            spec,
            session,
            has_parent=has_parent and terminal in {"claude", "codex", "pi", "antigravity"},
            peer_messaging_enabled=peer,
            browser_tools_advertised=browser_tools_advertised,
            panel_tools_advertised=panel_tools_advertised,
        )
    else:
        # SDK/OpenCode/ACP receives one runner-folded session block. The builder
        # strips only its outer whitespace; never strip each user layer.
        folded = "\n\n".join(p.text for p in session if p.text is not None)
        preview_tools: list[dict[str, Any]] = []
        if terminal == "opencode":
            if browser_tools_advertised is None and panel_tools_advertised is None:
                preview_tools = opencode_startup_tool_schemas(spec)
            else:
                if panel_tools_advertised is not False:
                    preview_tools.append(
                        {
                            "type": "function",
                            "function": {"name": "open_in_panel", "parameters": {}},
                        }
                    )
                if (
                    spec.tool_groups.browser
                    if browser_tools_advertised is None
                    else browser_tools_advertised
                ):
                    preview_tools.append(
                        {
                            "type": "function",
                            "function": {"name": "browser_navigate", "parameters": {}},
                        }
                    )
        elif is_acp_harness(canonical):
            if not acp_inject_suppressed and acp_omnigent_mcp:
                if panel_tools_advertised is True:
                    preview_tools.append(
                        {
                            "type": "function",
                            "function": {"name": "open_in_panel", "parameters": {}},
                        }
                    )
                elif panel_tools_advertised is None:
                    panel_unresolved = True
                if browser_tools_advertised is True:
                    preview_tools.append(
                        {
                            "type": "function",
                            "function": {"name": "browser_navigate", "parameters": {}},
                        }
                    )
                elif browser_tools_advertised is None and spec.tool_groups.browser:
                    browser_unresolved = True
        else:
            if panel_tools_advertised is not False:
                preview_tools.append(
                    {"type": "function", "function": {"name": "open_in_panel", "parameters": {}}}
                )
            if browser_tools_advertised is True:
                preview_tools.append(
                    {
                        "type": "function",
                        "function": {"name": "browser_navigate", "parameters": {}},
                    }
                )
            elif browser_tools_advertised is None and spec.tool_groups.browser:
                browser_unresolved = True
        delivered = instruction_parts(
            spec,
            None,
            preview_tools,
            framework_instructions=[InstructionPart("user_layers", folded)] if folded else [],
            has_parent=has_parent,
            fallback=terminal != "opencode" and canonical not in {"hermes", "kimi"},
        )

    parts: list[dict[str, Any]] = []
    session_placeholders = [
        _framework_part(InstructionPart(kind, None)) for kind in ("worktree", "project_code")
    ]
    turn_placeholders = [
        _framework_part(InstructionPart(kind, None)) for kind in ("per_request", "skills_hint")
    ]
    inserted_turn_placeholders = False
    inserted_placeholders = False
    for part in delivered:
        if not inserted_turn_placeholders and part.kind != "author":
            parts.extend(turn_placeholders)
            inserted_turn_placeholders = True
        if part.kind in {"peer_grant", "child_rule"} and not inserted_placeholders:
            parts.extend(session_placeholders)
            inserted_placeholders = True
        if part.kind == "user_layers":
            if not inserted_placeholders:
                parts.extend(session_placeholders)
                inserted_placeholders = True
            # Expand the folded block into the same source sections and
            # normalize only the first and final section in the SDK family.
            expanded = sent_user_parts.copy()
            if not native:
                expanded.extend(_framework_part(p) for p in session if p.kind != "user_layers")
                if expanded:
                    expanded = [item.copy() for item in expanded]
                    sent = [item for item in expanded if item["sent"]]
                    if sent:
                        sent[0]["text"] = sent[0]["text"].lstrip()
                        sent[0]["chars"] = len(sent[0]["text"])
                        sent[-1]["text"] = sent[-1]["text"].rstrip()
                        sent[-1]["chars"] = len(sent[-1]["text"])
            parts.extend(expanded)
        else:
            if part.kind == "framework" and part.text == WORKSPACE_IMAGE_INSTRUCTION:
                if browser_unresolved:
                    parts.append(_framework_part(InstructionPart("browser_guidance", None)))
                    browser_unresolved = False
                if panel_unresolved:
                    parts.append(_framework_part(InstructionPart("panel_guidance", None)))
                    panel_unresolved = False
            parts.append(_framework_part(part))
    if not inserted_turn_placeholders:
        parts.extend(turn_placeholders)
    if not inserted_placeholders:
        parts.extend(session_placeholders)
    parts.append(_framework_part(InstructionPart("routing_note", None)))
    parts.extend(replaced)
    if acp_inject_suppressed:
        parts = [{**part, "sent": False} for part in parts]
    composed = "\n\n".join(p["text"] for p in parts if p["sent"] and p["text"] is not None)
    return {
        "subject": {"name": name, "harness": harness},
        "parts": parts,
        "text": composed,
        "total_chars": len(composed),
        "framework_unavailable": False,
    }
