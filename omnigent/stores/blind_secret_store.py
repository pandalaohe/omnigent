"""Durable status-only requests for blind writes to an Omnigent credential field."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConnection,
    SqlConversation,
    SqlConversationMetadata,
    SqlPreference,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.db.preference_rows import insert_preference_row_if_missing
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.stores.proactive_agent_settings_store import WORKSPACE_SETTINGS_USER

Outcome = Literal["saved", "declined", "timed_out"]
LEASE_SECONDS = 40
MAX_SELECTIONS = 72
SELECTION_SECONDS = 90


class BlindRequestConflict(Exception):
    """The card or its destination changed before the write."""


class Selection(BaseModel):
    kind: Literal["bitwarden", "onepassword", "vault"]
    item_id: str = Field(max_length=256)
    revision: str = Field(max_length=80)
    expires_at: int = 0


class CredentialTarget(BaseModel):
    service_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str = Field(max_length=80)
    destination: str = Field(max_length=2048)
    revision: str | None
    credential_revision: str | None = None
    draft: dict[str, object] | None = None


class Receipt(BaseModel):
    runner_id: str
    invocation: str
    expires_at: int
    status: Outcome


class BlindRequest(BaseModel):
    id: str
    actor: str
    runner_id: str
    invocation: str
    cancel_generation: int
    expires_at: int
    lease_until: int
    target: CredentialTarget
    status: Outcome | None = None
    submission: str | None = None
    submission_until: int = 0
    selections: dict[str, Selection] = Field(default_factory=dict)
    receipts: list[Receipt] = Field(default_factory=list)

    def outcome(self, now: int) -> Outcome | None:
        if self.status is not None:
            return self.status
        return "timed_out" if now >= min(self.expires_at, self.lease_until) else None

    def matches(self, runner_id: str, invocation: str) -> bool:
        return self.runner_id == runner_id and self.invocation == invocation

    def receipt(self, runner_id: str, invocation: str, now: int) -> Outcome | None:
        return next(
            (
                item.status
                for item in self.receipts
                if item.runner_id == runner_id
                and item.invocation == invocation
                and item.expires_at > now
            ),
            None,
        )


def _key(session_id: str) -> str:
    return f"blind_credential.v1.{hashlib.sha256(session_id.encode()).hexdigest()}"


def request_row(db: Session, session_id: str, *, locked: bool) -> SqlPreference | None:
    stmt = select(SqlPreference).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
        SqlPreference.key == _key(session_id),
    )
    return db.scalar(stmt.with_for_update() if locked else stmt)


def read_request(row: SqlPreference | None) -> BlindRequest | None:
    if row is None or row.value == "{}":
        return None
    return BlindRequest.model_validate_json(row.value)


def _assert_live_binding(db: Session, session_id: str, card: BlindRequest) -> None:
    workspace = current_workspace_id()
    session = db.get(SqlConversation, (workspace, session_id), with_for_update=True)
    binding = db.get(SqlConversationMetadata, (workspace, session_id), with_for_update=True)
    if (
        session is None
        or session.archived
        or session.cancel_generation != card.cancel_generation
        or session.cancel_fenced_generation is not None
        or binding is None
        or binding.runner_id != card.runner_id
    ):
        raise BlindRequestConflict
    grant = db.get(
        SqlSessionPermission,
        (workspace, card.actor, session.root_conversation_id),
        with_for_update=True,
    )
    if grant is None or grant.level < 4:  # Stored owner level.
        raise BlindRequestConflict


def settle_saved(
    db: Session,
    session_id: str,
    request_id: str,
    actor: str,
    submission: str,
    selection_handle: str | None,
) -> CredentialTarget:
    """Settle under the caller's credential transaction, or abort the entire write."""
    row = request_row(db, session_id, locked=True)
    card = read_request(row)
    now = int(time.time())
    if (
        row is None
        or card is None
        or card.id != request_id
        or card.actor != actor
        or card.submission != submission
        or card.outcome(now) is not None
    ):
        raise BlindRequestConflict
    _assert_live_binding(db, session_id, card)
    if selection_handle is not None:
        selection = card.selections.get(selection_handle)
        if selection is None or selection.expires_at <= now:
            raise BlindRequestConflict
        metadata = db.scalar(
            select(SqlConnection.metadata_json)
            .where(
                SqlConnection.workspace_id == current_workspace_id(),
                SqlConnection.user_id == actor,
                SqlConnection.provider == f"blind_secret_source:{selection.kind}",
                SqlConnection.account_id == "",
            )
            .with_for_update()
        )
        if metadata is None or json.loads(metadata).get("revision") != selection.revision:
            raise BlindRequestConflict
    card.status = "saved"
    card.submission = None
    card.selections.clear()
    row.value = card.model_dump_json()
    return card.target


class BlindRequestStore:
    """Store one card per session, without persisting any submitted credential."""

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._read = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.blind_credentials"
        )
        self._write = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.blind_credentials", immediate=True
        )

    def get(self, session_id: str) -> BlindRequest | None:
        with self._read("get") as db:
            return read_request(request_row(db, session_id, locked=False))

    def create(self, session_id: str, card: BlindRequest) -> BlindRequest:
        def write(db: Session) -> BlindRequest:
            insert_preference_row_if_missing(
                db, user_id=WORKSPACE_SETTINGS_USER, key=_key(session_id), value="{}"
            )
            row = request_row(db, session_id, locked=True)
            assert row is not None
            previous = read_request(row)
            if previous is not None:
                if previous.matches(card.runner_id, card.invocation):
                    return previous
                now = int(time.time())
                if previous.receipt(card.runner_id, card.invocation, now):
                    return previous
                outcome = previous.outcome(now)
                if outcome is None:
                    raise BlindRequestConflict
                card.receipts = [
                    receipt for receipt in previous.receipts if receipt.expires_at > now
                ]
                if len(card.receipts) >= 24:
                    raise BlindRequestConflict
                card.receipts.append(
                    Receipt(
                        runner_id=previous.runner_id,
                        invocation=previous.invocation,
                        expires_at=max(now + 120, previous.expires_at + 120),
                        status=outcome,
                    )
                )
            _assert_live_binding(db, session_id, card)
            row.value = card.model_dump_json()
            return card

        return run_write_transaction(self._write, "create", write)

    def keepalive(self, session_id: str, runner_id: str, invocation: str) -> Outcome | None:
        def write(db: Session) -> Outcome | None:
            row = request_row(db, session_id, locked=True)
            card = read_request(row)
            if row is None or card is None:
                raise BlindRequestConflict
            now = int(time.time())
            if not card.matches(runner_id, invocation):
                if receipt := card.receipt(runner_id, invocation, now):
                    return receipt
                raise BlindRequestConflict
            outcome = card.outcome(now)
            if outcome is None:
                _assert_live_binding(db, session_id, card)
            if outcome is None and card.lease_until - now <= LEASE_SECONDS // 2:
                card.lease_until = min(card.expires_at, now + LEASE_SECONDS)
                row.value = card.model_dump_json()
            return outcome

        return run_write_transaction(self._write, "keepalive", write)

    def close(
        self,
        session_id: str,
        request_id: str,
        actor: str,
        outcome: Literal["declined", "timed_out"],
    ) -> Outcome:
        def write(db: Session) -> Outcome:
            row = request_row(db, session_id, locked=True)
            card = read_request(row)
            if row is None or card is None or card.id != request_id or card.actor != actor:
                raise BlindRequestConflict
            final = card.outcome(int(time.time())) or outcome
            card.status = final
            card.submission = None
            card.selections.clear()
            row.value = card.model_dump_json()
            return final

        return run_write_transaction(self._write, "close", write)

    def begin_submission(
        self, session_id: str, request_id: str, actor: str, handle: str | None
    ) -> tuple[str, Selection | None]:
        submission = secrets.token_urlsafe(18)

        def write(db: Session) -> tuple[str, Selection | None]:
            row = request_row(db, session_id, locked=True)
            card = read_request(row)
            now = int(time.time())
            if (
                row is None
                or card is None
                or card.id != request_id
                or card.actor != actor
                or card.outcome(now) is not None
                or (card.submission is not None and card.submission_until > now)
            ):
                raise BlindRequestConflict
            _assert_live_binding(db, session_id, card)
            selection = card.selections.get(handle) if handle is not None else None
            if handle is not None and (selection is None or selection.expires_at <= now):
                raise BlindRequestConflict
            card.submission = submission
            card.submission_until = now + 20
            row.value = card.model_dump_json()
            return submission, selection

        return run_write_transaction(self._write, "begin_submission", write)

    def release_submission(self, session_id: str, submission: str) -> None:
        def write(db: Session) -> None:
            row = request_row(db, session_id, locked=True)
            card = read_request(row)
            if row is not None and card is not None and card.submission == submission:
                card.submission = None
                row.value = card.model_dump_json()

        run_write_transaction(self._write, "release_submission", write)

    def add_selections(
        self, session_id: str, request_id: str, actor: str, selections: list[Selection]
    ) -> list[str]:
        def write(db: Session) -> list[str]:
            row = request_row(db, session_id, locked=True)
            card = read_request(row)
            now = int(time.time())
            if (
                row is None
                or card is None
                or card.id != request_id
                or card.actor != actor
                or card.outcome(now) is not None
            ):
                raise BlindRequestConflict
            handles = [secrets.token_urlsafe(18) for _ in selections[:MAX_SELECTIONS]]
            available = {
                key: selection
                for key, selection in card.selections.items()
                if selection.expires_at > now
            }
            for handle, selection in zip(handles, selections, strict=False):
                available[handle] = selection.model_copy(
                    update={"expires_at": now + SELECTION_SECONDS}
                )
            card.selections = dict(list(available.items())[-MAX_SELECTIONS:])
            # Preference values are bounded across all supported DB backends.
            encoded = card.model_dump_json()
            while len(encoded.encode("utf-8")) > 15_000 and len(card.selections) > len(handles):
                del card.selections[next(iter(card.selections))]
                encoded = card.model_dump_json()
            if len(encoded.encode("utf-8")) > 15_000:
                raise BlindRequestConflict
            row.value = encoded
            return handles

        return run_write_transaction(self._write, "record_selections", write)
