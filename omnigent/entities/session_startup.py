"""Control-plane identities never enter model-visible input text."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

PUBLIC_STARTUP_RECEIPT_FIELDS = frozenset(
    {
        "state",
        "status",
        "reason",
        "evidence",
        "host_id",
        "pool",
        "clears_at",
        "load_per_core",
        "line",
        "elapsed_seconds",
        "admitted_elapsed_seconds",
        "input_elapsed_seconds",
        "unconfirmed_startups",
        "queue_position_estimate",
        "can_cancel",
    }
)


def public_startup_receipt(startup: Any) -> dict[str, Any] | None:
    """Project only public fields from a startup status record or payload."""
    if isinstance(startup, BaseModel):
        raw = startup.model_dump(mode="json")
    elif isinstance(startup, Mapping):
        raw = dict(startup)
    else:
        return None
    return {key: value for key, value in raw.items() if key in PUBLIC_STARTUP_RECEIPT_FIELDS}
