"""SQLAlchemy-backed peer-message store."""

from __future__ import annotations

import builtins
import logging
from collections.abc import Sequence
from contextlib import ExitStack
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import asc, desc, exists, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversationItem,
    SqlConversationMetadata,
    SqlSessionPeerMessage,
    current_workspace_id,
    uuid_to_bytes,
)
from omnigent.db.enum_codecs import encode_item_status
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import SessionPeerMessage
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.util.uuid import parse_uuid

if TYPE_CHECKING:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)


class _PeerReceiverMissing(RuntimeError):
    """The receiver disappeared before its peer ordering lock was acquired."""


def _record_to_entity(row: SqlSessionPeerMessage) -> SessionPeerMessage:
    """
    Convert a :class:`SqlSessionPeerMessage` ORM row to a
    :class:`SessionPeerMessage`.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`SessionPeerMessage` dataclass instance.
    """
    return SessionPeerMessage(
        id=row.id,
        sender_session_id=row.sender_session_id,
        receiver_session_id=row.receiver_session_id,
        ref=row.ref,
        text=row.text,
        state=row.state,
        correlation_id=row.correlation_id,
        reason=row.reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
        expires_at=row.expires_at,
        reply_peer_id=row.reply_peer_id,
        in_reply_to=row.in_reply_to,
        accepted_at=row.accepted_at,
        replied_at=row.replied_at,
        relay_depth=row.relay_depth,
        not_before=row.not_before,
        notice_owed_at=row.notice_owed_at,
        workspace_id=row.workspace_id,
        pair_sequence=row.pair_sequence,
    )


class SqlAlchemyPeerMessageStore(PeerMessageStore):
    """
    SQLAlchemy-backed implementation of :class:`PeerMessageStore`.

    Persists peer-message records in a relational database via the
    SQLAlchemy ORM. Every query is scoped by ``workspace_id`` (tenant
    partition). State changes are conditional writes so concurrent
    sweeper and route writers cannot clobber each other.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the SQLAlchemy peer-message store.

        Creates or reuses a SQLAlchemy engine and session factory for the
        given database URI.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///chat.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.peer_message_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.peer_message_store",
            immediate=True,
        )

    def _lock_receiver(self, session: Session, receiver_id: str) -> None:
        """Lock the receiver metadata row, which lives beside the peer records."""
        if self._engine.dialect.name == "sqlite":
            return  # The managed session already began an IMMEDIATE transaction.
        locked_id = session.execute(
            select(SqlConversationMetadata.id)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == receiver_id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if locked_id is None:
            raise _PeerReceiverMissing("receiver conversation missing for peer ordering lock")

    def _fill_legacy_pair_sequence(
        self, session: Session, sender_id: str, receiver_id: str
    ) -> int:
        """Assign any legacy NULL rows before allocating a new admission."""
        pair = (
            SqlSessionPeerMessage.workspace_id == current_workspace_id(),
            SqlSessionPeerMessage.sender_session_id == sender_id,
            SqlSessionPeerMessage.receiver_session_id == receiver_id,
        )
        maximum = session.scalar(
            select(func.max(SqlSessionPeerMessage.pair_sequence)).where(*pair)
        )
        sequence = maximum or 0
        legacy = session.scalars(
            select(SqlSessionPeerMessage)
            .where(*pair, SqlSessionPeerMessage.pair_sequence.is_(None))
            .order_by(asc(SqlSessionPeerMessage.created_at), asc(SqlSessionPeerMessage.id))
        ).all()
        for row in legacy:
            sequence += 1
            row.pair_sequence = sequence
        session.flush()
        return sequence

    def create(self, record: SessionPeerMessage) -> SessionPeerMessage:
        """Insert a new peer-message record."""

        return run_write_transaction(
            self._session_immediate,
            "insert_peer_message",
            lambda session: self._insert(session, record, idempotent=False),
        )

    def enqueue_in_transaction(self, session: Session, record: SessionPeerMessage) -> None:
        """Add a pending peer record to its producer's write transaction once."""
        try:
            self._insert(session, record, idempotent=True)
        except _PeerReceiverMissing:
            # A deleted destination cannot receive the notice. The producer's
            # own state change can still commit.
            return

    def _insert(
        self, session: Session, record: SessionPeerMessage, *, idempotent: bool
    ) -> SessionPeerMessage:
        self._lock_receiver(session, record.receiver_session_id)
        if idempotent:
            existing = session.get(SqlSessionPeerMessage, (current_workspace_id(), record.id))
            if existing is not None:
                return _record_to_entity(existing)
        sequence = (
            self._fill_legacy_pair_sequence(
                session, record.sender_session_id, record.receiver_session_id
            )
            + 1
        )
        row = SqlSessionPeerMessage(
            id=record.id,
            sender_session_id=record.sender_session_id,
            receiver_session_id=record.receiver_session_id,
            correlation_id=record.correlation_id,
            ref=record.ref,
            text=record.text,
            state=record.state,
            reason=record.reason,
            created_at=record.created_at,
            updated_at=record.updated_at,
            expires_at=record.expires_at,
            reply_peer_id=record.reply_peer_id,
            in_reply_to=record.in_reply_to,
            accepted_at=record.accepted_at,
            replied_at=record.replied_at,
            relay_depth=record.relay_depth,
            not_before=record.not_before,
            notice_owed_at=record.notice_owed_at,
            pair_sequence=sequence,
        )
        session.add(row)
        session.flush()
        return _record_to_entity(row)

    def claim_oldest(
        self,
        peer_id: str,
        reason: str | None,
        expected_states: tuple[str, ...],
        *,
        exclude_reason_prefix: str | None = None,
        expected_receiver_id: str | None = None,
        expected_reason: str | None = None,
    ) -> bool:
        """Move one unblocked pair record to delivering in one transaction."""
        if not expected_states:
            return False

        def write(session: Session) -> bool:
            # Retargeting can change the receiver between this read and the lock.
            receiver_id = session.scalar(
                select(SqlSessionPeerMessage.receiver_session_id).where(
                    SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                    SqlSessionPeerMessage.id == peer_id,
                )
            )
            if receiver_id is None or (
                expected_receiver_id is not None and receiver_id != expected_receiver_id
            ):
                return False
            self._lock_receiver(session, receiver_id)
            # A locking read observes the current row even on repeatable-read
            # backends after the preliminary receiver lookup established a snapshot.
            target = session.scalar(
                select(SqlSessionPeerMessage)
                .where(
                    SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                    SqlSessionPeerMessage.id == peer_id,
                )
                .with_for_update()
            )
            if (
                target is None
                or target.receiver_session_id != receiver_id
                or target.state not in expected_states
                or (
                    (expected_receiver_id is not None or expected_reason is not None)
                    and target.reason != expected_reason
                )
            ):
                return False
            if exclude_reason_prefix is not None and (target.reason or "").startswith(
                exclude_reason_prefix
            ):
                return False
            self._fill_legacy_pair_sequence(
                session, target.sender_session_id, target.receiver_session_id
            )
            if target.pair_sequence is None:
                raise RuntimeError("peer pair sequence was not allocated")
            older = session.scalar(
                select(
                    exists().where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.sender_session_id == target.sender_session_id,
                        SqlSessionPeerMessage.receiver_session_id == target.receiver_session_id,
                        SqlSessionPeerMessage.pair_sequence < target.pair_sequence,
                        SqlSessionPeerMessage.state.in_(("pending", "queued", "delivering")),
                    )
                )
            )
            if older:
                return False
            values: dict[str, Any] = {"state": "delivering", "updated_at": now_epoch()}
            if reason is not None:
                values["reason"] = reason
            result = cast(
                "CursorResult[Any]",
                session.execute(
                    update(SqlSessionPeerMessage)
                    .where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.id == peer_id,
                        SqlSessionPeerMessage.receiver_session_id == receiver_id,
                        SqlSessionPeerMessage.state.in_(sorted(expected_states)),
                        *(
                            (SqlSessionPeerMessage.reason == expected_reason,)
                            if expected_receiver_id is not None or expected_reason is not None
                            else ()
                        ),
                        *self._reason_not(exclude_reason_prefix),
                    )
                    .values(**values)
                ),
            )
            return bool(result.rowcount)

        return run_write_transaction(self._session_immediate, "claim_oldest_peer_message", write)

    @staticmethod
    def _reason_not(prefix: str | None) -> tuple[Any, ...]:
        """Condition that the stored reason does not start with *prefix* (NULL passes)."""
        if prefix is None:
            return ()
        return (
            or_(
                SqlSessionPeerMessage.reason.is_(None),
                ~SqlSessionPeerMessage.reason.startswith(prefix, autoescape=True),
            ),
        )

    def get(self, peer_id: str) -> SessionPeerMessage | None:
        """Return a peer message by id, or ``None`` if not found."""
        with self._session("select_peer_message_by_id") as session:
            row = session.get(SqlSessionPeerMessage, (current_workspace_id(), peer_id))
            if row is None:
                return None
            return _record_to_entity(row)

    def get_many(self, peer_ids: Sequence[str]) -> dict[str, SessionPeerMessage]:
        """Return peer messages matching valid UUIDs in bounded batches."""
        valid = sorted({cid for raw in peer_ids if (cid := parse_uuid(raw)) is not None})
        if not valid:
            return {}
        found: dict[str, SessionPeerMessage] = {}
        with self._session("select_peer_messages_by_ids") as session:
            for chunk in batched(valid, 200):
                rows = session.scalars(
                    select(SqlSessionPeerMessage).where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.id.in_(chunk),
                    )
                ).all()
                for row in rows:
                    found[row.id] = _record_to_entity(row)
        return found

    def list_for_session(
        self,
        session_id: str,
        states: tuple[str, ...] | None = None,
        limit: int = 20,
        *,
        sender_session_id: str | None = None,
        oldest_first: bool = False,
    ) -> list[SessionPeerMessage]:
        """Return one receiver's records, newest first unless ``oldest_first``."""
        with self._session("list_peer_messages_for_session") as session:
            stmt = (
                select(SqlSessionPeerMessage)
                .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                .where(SqlSessionPeerMessage.receiver_session_id == session_id)
            )
            if states is not None:
                stmt = stmt.where(SqlSessionPeerMessage.state.in_(sorted(states)))
            if sender_session_id is not None:
                stmt = stmt.where(SqlSessionPeerMessage.sender_session_id == sender_session_id)
            if oldest_first and sender_session_id is not None:
                stmt = stmt.order_by(
                    asc(SqlSessionPeerMessage.pair_sequence), asc(SqlSessionPeerMessage.id)
                )
            elif oldest_first:
                stmt = stmt.order_by(
                    asc(SqlSessionPeerMessage.created_at), asc(SqlSessionPeerMessage.id)
                )
            else:
                stmt = stmt.order_by(
                    desc(SqlSessionPeerMessage.created_at), desc(SqlSessionPeerMessage.id)
                )
            rows = session.execute(stmt.limit(limit)).scalars().all()
            return [_record_to_entity(r) for r in rows]

    def list_due(
        self,
        states: tuple[str, ...],
        limit: int,
    ) -> list[SessionPeerMessage]:
        """Return sweeper-actionable records, ordered by expiry."""
        with self._session("select_due_peer_messages") as session:
            stmt = (
                select(SqlSessionPeerMessage)
                .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                .where(SqlSessionPeerMessage.state.in_(sorted(states)))
                .order_by(asc(SqlSessionPeerMessage.expires_at), asc(SqlSessionPeerMessage.id))
                .limit(limit)
            )
            rows = session.execute(stmt).scalars().all()
            return [_record_to_entity(r) for r in rows]

    def transition(
        self,
        peer_id: str,
        state: str,
        reason: str | None = None,
        expected_states: tuple[str, ...] | None = None,
        *,
        expected_reason: str | None = None,
        expected_receiver_id: str | None = None,
        accepted: bool = False,
        expires_at: int | None = None,
        relay_depth: int | None = None,
        notice: bool = False,
        exclude_reason_prefix: str | None = None,
    ) -> bool:
        """Compare-and-set a record's state; ``False`` on a lost race."""
        now = now_epoch()
        values: dict[str, Any] = {"state": state, "updated_at": now}
        if reason is not None:
            values["reason"] = reason
        if accepted:
            if state != "delivered" or not expected_states or not expected_receiver_id:
                raise ValueError("Acceptance must pin a receiver and prior delivery state")
            values["accepted_at"] = now
        if expires_at is not None:
            values["expires_at"] = expires_at
        if relay_depth is not None:
            values["relay_depth"] = relay_depth
        if notice:
            values["notice_owed_at"] = now

        def write(session: Session) -> bool:
            stmt = update(SqlSessionPeerMessage).where(
                SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                SqlSessionPeerMessage.id == peer_id,
            )
            if expected_states is not None:
                stmt = stmt.where(SqlSessionPeerMessage.state.in_(sorted(expected_states)))
            if expected_receiver_id is not None:
                stmt = stmt.where(
                    SqlSessionPeerMessage.receiver_session_id == expected_receiver_id
                )
            if expected_reason is not None or expected_receiver_id is not None:
                stmt = stmt.where(SqlSessionPeerMessage.reason == expected_reason)
            if accepted:
                stmt = stmt.where(SqlSessionPeerMessage.accepted_at.is_(None))
            stmt = stmt.where(*self._reason_not(exclude_reason_prefix))
            result = cast(
                "CursorResult[Any]",
                session.execute(stmt.values(**values)),
            )
            if accepted and result.rowcount:
                origin = session.scalar(
                    select(SqlSessionPeerMessage.in_reply_to).where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.id == peer_id,
                    )
                )
                if origin is not None:
                    session.execute(
                        update(SqlSessionPeerMessage)
                        .where(
                            SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                            SqlSessionPeerMessage.id == origin,
                            SqlSessionPeerMessage.state == "delivered",
                            SqlSessionPeerMessage.accepted_at.is_not(None),
                            SqlSessionPeerMessage.reply_peer_id.is_(None),
                        )
                        .values(reply_peer_id=peer_id, replied_at=now, updated_at=now)
                    )
            return bool(result.rowcount)

        return run_write_transaction(self._session_immediate, "transition_peer_message", write)

    def cancel_deferred_input(
        self,
        conversations: SqlAlchemyConversationStore,
        receiver_id: str,
        peer_id: str,
        input_id: str,
        expected_reason: str,
    ) -> bool:
        """Serialize cancellation with subtree fencing and a possible retry of a failed input."""
        workspace = current_workspace_id()
        split = conversations._conv_engine is not self._engine

        def write(peer_session: Session) -> bool:
            committed = False
            stack = ExitStack()
            try:
                conv_session = (
                    stack.enter_context(
                        conversations._conv_session_immediate("fence_deferred_peer_cancel")
                    )
                    if split
                    else peer_session
                )
                receiver = conversations._load_locked_conversation(conv_session, receiver_id)
                if receiver is not None and receiver.cancel_fenced_generation is not None:
                    return False
                item = conv_session.execute(
                    select(SqlConversationItem.response_id, SqlConversationItem.status).where(
                        SqlConversationItem.workspace_id == workspace,
                        SqlConversationItem.conversation_id == receiver_id,
                        SqlConversationItem.id == input_id,
                    )
                ).one_or_none()
                if item is not None and (
                    item.response_id != PENDING_INPUT_RESPONSE_ID
                    or item.status != encode_item_status("failed")
                ):
                    return False
                now = now_epoch()
                result = cast(
                    "CursorResult[Any]",
                    peer_session.execute(
                        update(SqlSessionPeerMessage)
                        .where(
                            SqlSessionPeerMessage.workspace_id == workspace,
                            SqlSessionPeerMessage.id == peer_id,
                            SqlSessionPeerMessage.receiver_session_id == receiver_id,
                            SqlSessionPeerMessage.state == "delivering",
                            SqlSessionPeerMessage.reason == expected_reason,
                        )
                        .values(
                            state="failed",
                            reason="cancelled",
                            updated_at=now,
                            notice_owed_at=now,
                        )
                    ),
                )
                won = bool(result.rowcount)
                if split and won:
                    # The separate conversation row lock must outlast the peer commit.
                    peer_session.commit()
                    committed = True
                    conv_session.rollback()
                return won
            finally:
                if committed:
                    try:
                        stack.close()
                    except Exception:
                        _logger.warning(
                            "Failed to close read-only conversation fence session "
                            "after peer cancel commit",
                            exc_info=True,
                        )
                else:
                    stack.close()

        return run_write_transaction(self._session_immediate, "cancel_deferred_peer", write)

    def list_notice_owed(self) -> list[SessionPeerMessage]:
        """Return every record whose back-notice has not posted yet."""
        with self._session("select_peer_messages_owed_notice") as session:
            stmt = (
                select(SqlSessionPeerMessage)
                .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                .where(SqlSessionPeerMessage.notice_owed_at.is_not(None))
                .order_by(
                    asc(SqlSessionPeerMessage.notice_owed_at),
                    asc(SqlSessionPeerMessage.id),
                )
            )
            rows = session.execute(stmt).scalars().all()
            return [_record_to_entity(r) for r in rows]

    def claim_notice(self, peer_id: str) -> bool:
        """Clear one record's owed mark; ``False`` when none was owed."""

        def write(session: Session) -> bool:
            result = cast(
                "CursorResult[Any]",
                session.execute(
                    update(SqlSessionPeerMessage)
                    .where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.id == peer_id,
                        SqlSessionPeerMessage.notice_owed_at.is_not(None),
                    )
                    .values(notice_owed_at=None)
                ),
            )
            return bool(result.rowcount)

        return run_write_transaction(self._session_immediate, "claim_peer_notice", write)

    def set_notice_owed(self, peer_id: str, owed_at: int) -> None:
        """Restore one record's owed mark for a later post attempt."""

        def write(session: Session) -> None:
            session.execute(
                update(SqlSessionPeerMessage)
                .where(
                    SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                    SqlSessionPeerMessage.id == peer_id,
                )
                .values(notice_owed_at=owed_at)
            )

        run_write_transaction(self._session_immediate, "restore_peer_notice", write)

    def mark_replied(
        self,
        peer_id: str,
        reply_peer_id: str,
        replied_at: int,
    ) -> bool:
        """Link a record to its reply."""
        now = now_epoch()

        def write(session: Session) -> bool:
            result = cast(
                "CursorResult[Any]",
                session.execute(
                    update(SqlSessionPeerMessage)
                    .where(
                        SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                        SqlSessionPeerMessage.id == peer_id,
                    )
                    .values(
                        reply_peer_id=reply_peer_id,
                        replied_at=replied_at,
                        updated_at=now,
                    )
                ),
            )
            return bool(result.rowcount)

        return run_write_transaction(self._session_immediate, "mark_peer_message_replied", write)

    def find_unreplied(
        self,
        sender_session_id: str,
        receiver_session_id: str,
    ) -> SessionPeerMessage | None:
        """Return the pair's newest unreplied record, or ``None``."""
        with self._session("find_unreplied_peer_message") as session:
            row = (
                session.execute(
                    select(SqlSessionPeerMessage)
                    .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                    .where(SqlSessionPeerMessage.sender_session_id == sender_session_id)
                    .where(SqlSessionPeerMessage.receiver_session_id == receiver_session_id)
                    .where(SqlSessionPeerMessage.replied_at.is_(None))
                    .order_by(
                        desc(SqlSessionPeerMessage.created_at),
                        desc(SqlSessionPeerMessage.id),
                    )
                    .limit(1)
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            return _record_to_entity(row)

    def retarget_receiver(
        self,
        old_receiver_id: str,
        new_receiver_id: str,
        states: tuple[str, ...],
    ) -> list[str]:
        """Re-address one receiver's not-yet-delivered records to another."""
        eligible_states = tuple(sorted(set(states) & {"pending", "queued", "held"}))
        if not eligible_states or old_receiver_id == new_receiver_id:
            return []

        def write(session: Session) -> list[str]:
            for receiver_id in sorted((old_receiver_id, new_receiver_id)):
                self._lock_receiver(session, receiver_id)
            pair_filter = (
                SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                SqlSessionPeerMessage.receiver_session_id == old_receiver_id,
                SqlSessionPeerMessage.state.in_(eligible_states),
                *self._reason_not("native_claimed:"),
            )
            senders = session.scalars(
                select(SqlSessionPeerMessage.sender_session_id).where(*pair_filter).distinct()
            ).all()
            moved: list[str] = []
            for sender_id in sorted(senders):
                self._fill_legacy_pair_sequence(session, sender_id, old_receiver_id)
                sequence = self._fill_legacy_pair_sequence(session, sender_id, new_receiver_id)
                rows = session.scalars(
                    select(SqlSessionPeerMessage)
                    .where(*pair_filter, SqlSessionPeerMessage.sender_session_id == sender_id)
                    .order_by(
                        asc(SqlSessionPeerMessage.pair_sequence), asc(SqlSessionPeerMessage.id)
                    )
                ).all()
                for row in rows:
                    sequence += 1
                    result = cast(
                        "CursorResult[Any]",
                        session.execute(
                            update(SqlSessionPeerMessage)
                            .where(
                                *pair_filter,
                                SqlSessionPeerMessage.id == row.id,
                                SqlSessionPeerMessage.state == row.state,
                                SqlSessionPeerMessage.reason.is_(None)
                                if row.reason is None
                                else SqlSessionPeerMessage.reason == row.reason,
                            )
                            .values(
                                receiver_session_id=new_receiver_id,
                                pair_sequence=sequence,
                                updated_at=now_epoch(),
                            )
                        ),
                    )
                    if result.rowcount:
                        moved.append(row.id)
                    else:
                        sequence -= 1
            return moved

        return run_write_transaction(self._session_immediate, "retarget_peer_messages", write)

    def find_sent(
        self,
        sender_session_id: str,
        receiver_session_id: str,
        ref_or_id: str,
        created_after: int,
        *,
        oldest: bool = False,
    ) -> SessionPeerMessage | None:
        """Return the pair's newest matching record, or the earliest when ``oldest``."""
        # A correlation id is arbitrary text; comparing it against the
        # Uuid16 ``id`` column would fail at bind time unless it is a valid
        # id, so that half of the OR is added only when it can match.
        matches = [SqlSessionPeerMessage.ref == ref_or_id]
        try:
            uuid_to_bytes(ref_or_id)
        except ValueError:
            pass
        else:
            matches.append(SqlSessionPeerMessage.id == ref_or_id)
        order = (
            (asc(SqlSessionPeerMessage.created_at), asc(SqlSessionPeerMessage.id))
            if oldest
            else (desc(SqlSessionPeerMessage.created_at), desc(SqlSessionPeerMessage.id))
        )
        with self._session("find_sent_peer_message") as session:
            row = (
                session.execute(
                    select(SqlSessionPeerMessage)
                    .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                    .where(SqlSessionPeerMessage.sender_session_id == sender_session_id)
                    .where(SqlSessionPeerMessage.receiver_session_id == receiver_session_id)
                    .where(or_(*matches))
                    .where(SqlSessionPeerMessage.created_at >= created_after)
                    .order_by(*order)
                    .limit(1)
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            return _record_to_entity(row)

    def find_origins(
        self,
        sender_ids: tuple[str, ...],
        receiver_ids: tuple[str, ...],
        ref: str,
        created_after: int,
    ) -> list[SessionPeerMessage]:
        """Find at most two non-reply origins for a scoped ref or exact id."""
        if not sender_ids or not receiver_ids:
            return []
        matches = [SqlSessionPeerMessage.ref == ref]
        try:
            uuid_to_bytes(ref)
        except ValueError:
            pass
        else:
            matches.append(SqlSessionPeerMessage.id == ref)
        with self._session("find_peer_origins") as session:
            rows = session.scalars(
                select(SqlSessionPeerMessage)
                .where(
                    SqlSessionPeerMessage.workspace_id == current_workspace_id(),
                    SqlSessionPeerMessage.sender_session_id.in_(sorted(sender_ids)),
                    SqlSessionPeerMessage.receiver_session_id.in_(sorted(receiver_ids)),
                    SqlSessionPeerMessage.created_at >= created_after,
                    SqlSessionPeerMessage.in_reply_to.is_(None),
                    or_(*matches),
                )
                .order_by(asc(SqlSessionPeerMessage.created_at), asc(SqlSessionPeerMessage.id))
                .limit(2)
            ).all()
            return [_record_to_entity(row) for row in rows]

    def find_replied_by(self, reply_peer_id: str) -> SessionPeerMessage | None:
        """Return the record linked to *reply_peer_id*, or ``None``."""
        # ``reply_peer_id`` is a Uuid16 column; a value that cannot be an id
        # would fail at bind time, so refuse it up front.
        try:
            uuid_to_bytes(reply_peer_id)
        except ValueError:
            return None
        with self._session("find_replied_by_peer_message") as session:
            row = (
                session.execute(
                    select(SqlSessionPeerMessage)
                    .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                    .where(SqlSessionPeerMessage.reply_peer_id == reply_peer_id)
                    .limit(1)
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            return _record_to_entity(row)

    def count_for_ref(self, ref: str) -> int:
        """Count records carrying *ref*."""
        with self._session("count_peer_messages_for_ref") as session:
            return int(
                session.execute(
                    select(func.count())
                    .select_from(SqlSessionPeerMessage)
                    .where(SqlSessionPeerMessage.workspace_id == current_workspace_id())
                    .where(SqlSessionPeerMessage.ref == ref)
                ).scalar()
                or 0
            )


__all__: builtins.list[str] = ["SqlAlchemyPeerMessageStore", "_record_to_entity"]
