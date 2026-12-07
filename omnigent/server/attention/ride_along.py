"""Ride-along attention context formatting, eligibility, and lease lifecycle."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.member_snapshot import member_entries_from_labels
from omnigent.server.attention.hub import AttentionHub, Delivery
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

_logger = logging.getLogger(__name__)

# Native terminal harnesses whose prefix injection + pending_inputs restoration
# round-trip has been verified. Ride-alongs wait on harnesses not listed here.
RIDE_ALONG_NATIVE_HARNESSES: frozenset[str] = frozenset({"claude-native", "codex-native"})

RIDE_ALONG_HEADER = "[System: attention context]"

_CODEX_SIDE_THREAD_LABEL = "omnigent.codex_subagent_thread_id"


@dataclass(frozen=True)
class ClaimedRideAlong:
    """Leased ride-along deliveries ready to attach to one forwarded turn."""

    deliveries: tuple[Delivery, ...]
    lease_token: str
    block: str

    @property
    def prefix(self) -> str:
        return f"{self.block}\n\n"

    @property
    def delivery_ids(self) -> list[str]:
        return [item.id for item in self.deliveries]


def eligible(
    event_type: str,
    data: Mapping[str, Any],
    labels: Mapping[str, str] | None,
    *,
    workflow_run_id: str | None = None,
    is_side_chat: bool = False,
) -> bool:
    """Return True only when a user message may carry ride-along attention context."""
    if event_type != "message" or data.get("role") != "user":
        return False
    if is_side_chat:
        return False
    if labels and (labels.get(SIDE_CHAT_LABEL_KEY) or labels.get(_CODEX_SIDE_THREAD_LABEL)):
        return False
    if workflow_run_id is not None or data.get("workflow_run_id") is not None:
        return False
    if data.get("workflow_answer") is True:
        return False
    if data.get("is_meta") is True:
        return False
    if data.get("_runtime_notice") is True or data.get("runtime_notice") is True:
        return False
    if data.get("peer_message_id") or data.get("peer_delivery"):
        return False
    if len(member_entries_from_labels(labels)) >= 2:
        return False
    content = data.get("content")
    if not isinstance(content, list):
        return False
    text = "\n".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict)
        and block.get("type") in {"text", "input_text"}
        and isinstance(block.get("text"), str)
    ).lstrip()
    if not text:
        return False
    if text.startswith(("[System:", "/", "!", "[Peer message")):
        return False
    return True


def format_ride_along_block(deliveries: Sequence[Delivery]) -> str:
    """Format one or more ride-along deliveries under the canonical header."""
    lines = [RIDE_ALONG_HEADER]
    for item in deliveries:
        if item.kind == "star_list" and "\n" in item.text:
            lines.append(item.text)
        elif item.ref:
            lines.append(f"- [{item.kind}] {item.ref}: {item.text}")
        else:
            lines.append(f"- [{item.kind}] {item.text}")
    return "\n".join(lines)


def append_block(content: Sequence[dict[str, Any]], block: str) -> list[dict[str, Any]]:
    """Copy ``content`` with one trailing ``input_text`` block for SDK / ACP / Pi."""
    return [*content, {"type": "input_text", "text": block}]


def prepend_prefix(content: Sequence[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """Copy ``content`` with one leading ``input_text`` block for native harnesses."""
    return [{"type": "input_text", "text": prefix}, *content]


def claim_for_session(
    hub: AttentionHub | None,
    session_id: str,
    *,
    lease_owner: str = "ride-along",
    lease_seconds: int = 60,
) -> ClaimedRideAlong | None:
    """Claim pending ride-along deliveries for ``session_id`` with a short lease."""
    if hub is None:
        return None
    try:
        rows = hub.claim_ride_along(session_id, lease_owner, lease_seconds=lease_seconds)
    except Exception:
        _logger.warning("Could not claim ride-along deliveries for %s", session_id, exc_info=True)
        return None
    if not rows or not rows[0].lease_token:
        return None
    return ClaimedRideAlong(
        deliveries=tuple(rows),
        lease_token=rows[0].lease_token,
        block=format_ride_along_block(rows),
    )


def finalize_claim(
    hub: AttentionHub | None,
    claimed: ClaimedRideAlong | None,
    *,
    forwarded: bool,
) -> None:
    """Mark leased ride-alongs delivered on forward, or release back to pending."""
    if hub is None or claimed is None:
        return
    try:
        hub.finalize(claimed.delivery_ids, claimed.lease_token, forwarded)
    except Exception:
        _logger.warning(
            "Could not finalize ride-along deliveries (forwarded=%s)",
            forwarded,
            exc_info=True,
        )
