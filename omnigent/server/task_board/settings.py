"""Typed personal and project attention settings and their defaults."""

from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Expected an IANA timezone") from None
    return value


class AutoWatch(_Settings):
    created: bool = True
    dispatched: bool = True
    replied: bool = True


class QuietHours(_Settings):
    enabled: bool = False
    start: str = Field(default="22:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(default="08:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class DigestSchedule(_Settings):
    rrule: str = Field(min_length=1, max_length=1000)
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def zone(cls, value: str) -> str:
        return _timezone(value)


class DigestScope(_Settings):
    projects: list[str] = Field(default_factory=list, max_length=100)
    sources: list[str] = Field(default_factory=list, max_length=64)


class DigestSettings(_Settings):
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    schedule: DigestSchedule
    include: list[
        Literal["starred", "watched", "stalled", "overdue", "waiting_on_me", "closed", "stuck"]
    ] = Field(max_length=7)
    scope: DigestScope = Field(default_factory=DigestScope)
    target: str = Field(pattern=r"^(?:user|coordinator:.+|session:.+)$", max_length=160)
    session_kind: Literal["all", "root", "child"] = "all"
    unseen_only: bool = True
    skip_empty: bool = True
    max_items: int = Field(default=30, ge=1, le=200)
    last_run_at: float | None = Field(default=None, ge=0)
    updated_actor: str | None = Field(default=None, max_length=256)


class PersonalAttentionSettings(_Settings):
    timezone: str = "UTC"
    auto_watch: AutoWatch = Field(default_factory=AutoWatch)
    window_minutes: int = Field(default=30, ge=1, le=60)
    wake_cap_hour: int = Field(default=2, ge=1, le=60)
    wake_cap_day: int = Field(default=20, ge=1, le=1440)
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    digests: list[DigestSettings] = Field(default_factory=list, max_length=20)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value: str) -> str:
        return _timezone(value)

    @field_validator("digests")
    @classmethod
    def unique_digest_ids(cls, digests: list[DigestSettings]) -> list[DigestSettings]:
        if len({digest.id for digest in digests}) != len(digests):
            raise ValueError("Digest IDs must be unique")
        return digests


def normalize_stored_attention(value: Any) -> Any:
    """Keep the first legacy definition for each digest, preserving its run state."""
    if not isinstance(value, dict) or not isinstance(value.get("digests"), list):
        return value
    digests = []
    seen: set[str] = set()
    for digest in value["digests"]:
        identifier = digest.get("id") if isinstance(digest, dict) else None
        if isinstance(identifier, str):
            if identifier in seen:
                continue
            seen.add(identifier)
        digests.append(digest)
    return {**value, "digests": digests}


def preserve_digest_run_state(
    settings: PersonalAttentionSettings, previous: PersonalAttentionSettings, actor: str
) -> None:
    prior_by_id = {digest.id: digest for digest in previous.digests}
    protected = {"last_run_at", "updated_actor"}
    for digest in settings.digests:
        prior = prior_by_id.get(digest.id)
        unchanged = prior is not None and digest.model_dump(exclude=protected) == prior.model_dump(
            exclude=protected
        )
        digest.last_run_at = prior.last_run_at if prior is not None else None
        digest.updated_actor = prior.updated_actor if unchanged and prior is not None else actor


class ProjectAttentionSettings(_Settings):
    coordinator_session_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_default_hours: int = Field(default=24, ge=1, le=8760)
    stall_after_minutes: int = Field(default=120, ge=0, le=525600)
    max_nudges: int = Field(default=2, ge=0, le=100)
    close_gate: Literal["off", "remind", "block"] = "remind"
    done_unticked_nudge: bool = True
