"""SQLAlchemy-backed Inbox item store."""

from __future__ import annotations

import hashlib
import heapq
import json
import uuid
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, tuple_
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlInboxItem, SqlInboxSystemOwner, current_workspace_id
from omnigent.db.enum_codecs import decode_inbox_item_status, encode_inbox_item_status
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import InboxItem
from omnigent.stores.inbox_item_store import (
    DECLINE_GUIDANCE_KEY_PREFIX,
    INBOX_ITEMS_PER_SESSION,
    SYSTEM_INBOX_ITEMS_PER_USER,
    DuplicateInboxItemError,
    InboxItemStore,
    InboxItemTooLargeError,
    InboxSessionCapError,
    NewInboxItem,
)

_OPEN_STATUS_CODES = frozenset(encode_inbox_item_status(status) for status in ("unread", "read"))
_T = TypeVar("_T")


def _answer(stored: dict[str, Any] | None) -> tuple[str, int | None, str | None]:
    """Unpack a stored resolution envelope into its reason, action index, and comment."""
    if stored is None:
        return "none", None, None
    return stored.get("reason", "none"), stored.get("action"), stored.get("text")


def _resolution_envelope(
    reason: str, action: int | None, text: str | None
) -> dict[str, Any] | None:
    """The stored resolution, or ``None`` while the owner has not answered."""
    if reason == "none" and text is None:
        return None
    stored: dict[str, Any] = {"reason": reason}
    if action is not None:
        stored["action"] = action
    if text is not None:
        stored["text"] = text
    return stored


def _to_entity(row: SqlInboxItem) -> InboxItem:
    """Convert an ORM row to an :class:`InboxItem`."""
    content = row.content
    reason, action, text = _answer(row.resolution)
    return InboxItem(
        id=row.id,
        user_id=row.user_id,
        source_session_id=row.source_session_id,
        agent_id=row.agent_id,
        kind=content["kind"],
        title=content["title"],
        body_md=content["body_md"],
        links=content["links"],
        actions=content["actions"],
        media=content["media"],
        primary_link=content["primary_link"],
        topic=content["topic"],
        dedupe_key=content.get("system_dedupe_key", row.dedupe_key)
        if row.origin == "system"
        else row.dedupe_key,
        status=decode_inbox_item_status(row.status),
        resolution=reason,
        feedback_text=text,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
        expires_at=row.expires_at,
        resolution_action=action,
        origin=row.origin,
    )


def _sized(write: Callable[[], _T]) -> _T:
    """Run *write*, turning a stored-size overflow into :class:`InboxItemTooLargeError`."""
    try:
        return write()
    except StatementError as exc:
        if isinstance(exc.orig, ValueError):
            raise InboxItemTooLargeError(str(exc.orig)) from exc
        raise


def _expired(item: InboxItem) -> bool:
    return item.expires_at is not None and item.expires_at <= now_epoch()


def _system_key(user_id: str, dedupe_key: str) -> str:
    """Hash exact identities while preserving the human-only guidance namespace."""
    encoded = json.dumps([user_id, dedupe_key], ensure_ascii=False).encode()
    prefix = (
        DECLINE_GUIDANCE_KEY_PREFIX
        if dedupe_key.startswith(DECLINE_GUIDANCE_KEY_PREFIX)
        else "system:"
    )
    return prefix + hashlib.sha256(encoded).hexdigest()


class SqlAlchemyInboxItemStore(InboxItemStore):
    """SQLAlchemy-backed implementation of :class:`InboxItemStore`."""

    def __init__(self, storage_location: str) -> None:
        """Initialize the store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.inbox_item_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.inbox_item_store",
            immediate=True,
        )

    def _owned_row(
        self, session: Session, item_id: str, user_id: str, *, for_update: bool = False
    ) -> SqlInboxItem | None:
        """Load an item by primary key, treating another owner's item as missing.

        ``for_update`` locks the row, so concurrent updates apply one after the
        other and each sees the row the previous one committed.
        """
        row = session.get(
            SqlInboxItem, (current_workspace_id(), item_id), with_for_update=for_update
        )
        if row is None or row.user_id != user_id:
            return None
        return row

    def get(self, item_id: str, user_id: str) -> InboxItem | None:
        """See base class."""
        with self._session("select_inbox_item") as session:
            row = self._owned_row(session, item_id, user_id)
            return _to_entity(row) if row is not None else None

    def get_by_dedupe_key(self, user_id: str, dedupe_key: str) -> InboxItem | None:
        """See base class."""
        stmt = select(SqlInboxItem).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            SqlInboxItem.dedupe_key.in_(
                (dedupe_key, _system_key(user_id, dedupe_key))
                if self._engine.dialect.name == "mysql"
                else (dedupe_key,)
            ),
        )
        with self._session("select_inbox_item_by_dedupe_key") as session:
            for row in session.scalars(stmt):
                if row.user_id == user_id:
                    return _to_entity(row)
            return None

    def create(self, item: NewInboxItem, *, retire_item_id: str | None = None) -> InboxItem:
        """See base class."""
        for attempt in range(2):
            try:
                return _sized(partial(self._insert, item, retire_item_id))
            except InboxSessionCapError:
                # A full session reports a repeat of one of its items as a duplicate.
                if self._live_duplicate(item, retire_item_id) is not None:
                    raise DuplicateInboxItemError(item.dedupe_key) from None
                raise
            except IntegrityError as exc:
                # Another item holds the key.
                holder = self.get_by_dedupe_key(item.user_id, item.dedupe_key)
                if holder is None or holder.id == retire_item_id:
                    raise
                if not _expired(holder):
                    raise DuplicateInboxItemError(item.dedupe_key) from exc
                if attempt == 1:
                    raise
                # The holder expired, so this post replaces it, even when it was
                # inserted after the caller's duplicate check.
                retire_item_id = holder.id
        raise AssertionError("unreachable")

    def create_system(
        self,
        user_id: str,
        *,
        title: str,
        body_md: str,
        dedupe_key: str,
        kind: str = "info",
        topic: str = "attention",
    ) -> InboxItem:
        write = partial(
            self.create_system_in_transaction,
            user_id=user_id,
            title=title,
            body_md=body_md,
            dedupe_key=dedupe_key,
            kind=kind,
            topic=topic,
        )
        try:
            return _sized(
                lambda: run_write_transaction(
                    self._session_immediate, "insert_system_inbox_item", write
                )
            )
        except IntegrityError:
            existing = self.get_by_dedupe_key(user_id, dedupe_key)
            if existing is not None and existing.origin == "system":
                return existing
            raise

    def create_system_in_transaction(
        self,
        session: Session,
        *,
        user_id: str,
        title: str,
        body_md: str,
        dedupe_key: str,
        kind: str = "info",
        topic: str = "attention",
    ) -> InboxItem:
        """Insert a notice atomically with its originating write."""
        if session.get_bind().engine is not self._engine:
            raise ValueError("System notices must use the Inbox database")
        if len(body_md.encode("utf-8")) > 12 * 1024:
            raise InboxItemTooLargeError("System notice body exceeds 12 KB")
        require_active_account(session, user_id)
        workspace_id = current_workspace_id()
        values = {"workspace_id": workspace_id, "user_id": user_id}
        dialect = session.get_bind().dialect.name
        stored_key = _system_key(user_id, dedupe_key) if dialect == "mysql" else dedupe_key
        if dialect == "mysql":
            statement = mysql_insert(SqlInboxSystemOwner).values(**values)
            session.execute(statement.on_duplicate_key_update(workspace_id=workspace_id))
        elif dialect == "sqlite":
            session.execute(
                sqlite_insert(SqlInboxSystemOwner).values(**values).on_conflict_do_nothing()
            )
        else:
            statement = pg_insert(SqlInboxSystemOwner).values(**values)
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["workspace_id", "user_id"], set_={"user_id": user_id}
                )
            )
        scope = (
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            SqlInboxItem.origin == "system",
        )
        candidates = session.scalars(
            select(SqlInboxItem)
            .where(
                SqlInboxItem.workspace_id == workspace_id,
                SqlInboxItem.user_id == user_id,
                SqlInboxItem.dedupe_key.in_((dedupe_key, stored_key)),
            )
            .with_for_update()
        )
        previous = next((row for row in candidates if row.user_id == user_id), None)
        if previous is not None:
            if previous.origin != "system":
                raise DuplicateInboxItemError(dedupe_key)
            return _to_entity(previous)
        # A locking read sees current rows on MySQL even if the caller already
        # established its consistent-read snapshot while reading settings.
        items = [
            row
            for row in session.scalars(
                select(SqlInboxItem)
                .where(*scope)
                .order_by(
                    SqlInboxItem.status == encode_inbox_item_status("unread"),
                    SqlInboxItem.created_at,
                    SqlInboxItem.id,
                )
                .with_for_update()
            )
            if row.user_id == user_id
        ]
        excess = len(items) - SYSTEM_INBOX_ITEMS_PER_USER + 1
        for victim in items[: max(0, excess)]:
            session.delete(victim)
        row = SqlInboxItem(
            id=uuid.uuid4().hex,
            user_id=user_id,
            origin="system",
            source_session_id=None,
            agent_id=None,
            dedupe_key=stored_key,
            status=encode_inbox_item_status("unread"),
            created_at=now_epoch(),
            content={
                "kind": kind,
                "title": title,
                "body_md": body_md,
                "links": [],
                "actions": [],
                "media": [],
                "topic": topic,
                "primary_link": None,
                **({"system_dedupe_key": dedupe_key} if stored_key != dedupe_key else {}),
            },
        )
        session.add(row)
        session.flush()
        return _to_entity(row)

    def _live_duplicate(self, item: NewInboxItem, retire_item_id: str | None) -> InboxItem | None:
        """The item holding *item*'s key, unless it is the expired item being replaced."""
        existing = self.get_by_dedupe_key(item.user_id, item.dedupe_key)
        if existing is None or existing.id == retire_item_id or _expired(existing):
            return None
        return existing

    def _insert(self, item: NewInboxItem, retire_item_id: str | None) -> InboxItem:
        item_id = uuid.uuid4().hex
        created_at = now_epoch()
        # Counting stops at the cap, so a session's row count never grows the query.
        posted = (
            select(SqlInboxItem.id)
            .where(
                SqlInboxItem.workspace_id == current_workspace_id(),
                SqlInboxItem.user_id == item.user_id,
                SqlInboxItem.source_session_id == item.source_session_id,
            )
            .limit(INBOX_ITEMS_PER_SESSION)
            .subquery()
        )
        count_posted = select(func.count()).select_from(posted)

        def write(session: Session) -> InboxItem:
            require_active_account(session, item.user_id)
            if session.execute(count_posted).scalar_one() >= INBOX_ITEMS_PER_SESSION:
                raise InboxSessionCapError(item.source_session_id)
            if retire_item_id is not None:
                retired = self._owned_row(session, retire_item_id, item.user_id, for_update=True)
                if retired is not None and retired.dedupe_key == item.dedupe_key:
                    retired.dedupe_key = f"{item.dedupe_key}#{retired.id}"
                    session.flush()
            row = SqlInboxItem(
                id=item_id,
                user_id=item.user_id,
                source_session_id=item.source_session_id,
                agent_id=item.agent_id,
                dedupe_key=item.dedupe_key,
                status=encode_inbox_item_status("unread"),
                content={
                    "kind": item.kind,
                    "title": item.title,
                    "body_md": item.body_md,
                    "links": item.links,
                    "actions": item.actions,
                    "topic": item.topic,
                    "primary_link": item.primary_link,
                    "media": item.media,
                },
                created_at=created_at,
                expires_at=item.expires_at,
            )
            session.add(row)
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_inbox_item", write)

    def _page(
        self,
        session: Session,
        user_id: str,
        *,
        status: str | None,
        created_after: int | None,
        after: tuple[int, str] | None,
        limit: int,
        include_decline_guidance: bool = True,
    ) -> list[SqlInboxItem]:
        """One newest-first page over the owner's items, optionally in one status.

        With a status, the filter and order match ``ix_inbox_items_user_status_created``;
        without, ``ix_inbox_items_user_created``. SQL filters guidance before taking the page.
        """
        stmt: Select[tuple[SqlInboxItem]] = select(SqlInboxItem).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            self._system_owner_scope(user_id),
        )
        if not include_decline_guidance:
            stmt = stmt.where(self._omit_decline_guidance())
        if status is not None:
            stmt = stmt.where(SqlInboxItem.status == encode_inbox_item_status(status))
        if created_after is not None:
            stmt = stmt.where(SqlInboxItem.created_at >= created_after)
        if after is not None:
            stmt = stmt.where(self._before_cursor(after))
        stmt = stmt.order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc()).limit(limit)
        return [
            row
            for row in session.scalars(stmt)
            if row.origin != "system" or row.user_id == user_id
        ]

    def _system_owner_scope(self, user_id: str) -> ColumnElement[bool]:
        if self._engine.dialect.name == "mysql":
            return or_(
                SqlInboxItem.origin != "system",
                func.binary(SqlInboxItem.user_id) == func.binary(user_id),
            )
        return SqlInboxItem.user_id == user_id

    @staticmethod
    def _omit_decline_guidance() -> ColumnElement[bool]:
        return or_(
            SqlInboxItem.origin != "system",
            ~SqlInboxItem.dedupe_key.startswith(DECLINE_GUIDANCE_KEY_PREFIX, autoescape=True),
        )

    def _before_cursor(self, after: tuple[int, str]) -> ColumnElement[bool]:
        """Rows older than the ``(created_at, id)`` cursor, as a predicate that seeks.

        A row-value comparison seeks the index on most engines; MySQL needs it
        spelled as scalar ranges, as in the scheduled-task store.
        """
        created_at, item_id = after
        if self._engine.dialect.name != "mysql":
            return tuple_(SqlInboxItem.created_at, SqlInboxItem.id) < after
        return or_(
            SqlInboxItem.created_at < created_at,
            and_(SqlInboxItem.created_at == created_at, SqlInboxItem.id < item_id),
        )

    def list_for_user(
        self,
        user_id: str,
        *,
        statuses: frozenset[str] | None = None,
        created_after: int | None = None,
        after: tuple[int, str] | None = None,
        limit: int = 50,
        include_decline_guidance: bool = True,
    ) -> tuple[list[InboxItem], tuple[int, str] | None]:
        """See base class.

        Several statuses are read as one bounded page per status, then merged.
        The reads are separate statements, so an item whose status changes
        between them can come back in two pages; it is kept once.
        """
        page_statuses: list[str | None] = [*sorted(statuses)] if statuses else [None]
        with self._session("list_inbox_items") as session:
            pages = [
                self._page(
                    session,
                    user_id,
                    status=status,
                    created_after=created_after,
                    after=after,
                    limit=limit + 1,
                    include_decline_guidance=include_decline_guidance,
                )
                for status in page_statuses
            ]
            merged = heapq.merge(*pages, key=lambda row: (row.created_at, row.id), reverse=True)
            rows: list[SqlInboxItem] = []
            seen: set[str] = set()
            for row in merged:
                if row.id in seen:
                    continue
                seen.add(row.id)
                rows.append(row)
                if len(rows) > limit:
                    break
            items = [_to_entity(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            next_cursor = (items[-1].created_at, items[-1].id)
        return items, next_cursor

    def count_unread(
        self, user_id: str, *, limit: int, include_decline_guidance: bool = True
    ) -> int:
        """See base class."""
        unread = select(SqlInboxItem.id).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            self._system_owner_scope(user_id),
            SqlInboxItem.status == encode_inbox_item_status("unread"),
        )
        if not include_decline_guidance:
            unread = unread.where(self._omit_decline_guidance())
        bounded = unread.limit(limit).subquery()
        with self._session("count_unread_inbox_items") as session:
            return int(session.execute(select(func.count()).select_from(bounded)).scalar_one())

    def mark_read_batch(
        self,
        user_id: str,
        *,
        agent_id: str | None = None,
        after: tuple[int, str] | None = None,
        limit: int,
    ) -> tuple[list[str], tuple[int, str] | None]:
        """See base class.

        The read seeks ``ix_inbox_items_user_status_created`` and stops after
        ``limit + 1`` rows, so a sparse agent match costs more batches, not a
        longer scan. It locks what it read, so the ids it returns are the ones
        the update changed.
        """
        unread = encode_inbox_item_status("unread")

        def write(session: Session) -> tuple[list[str], tuple[int, str] | None]:
            require_active_account(session, user_id)
            stmt = select(SqlInboxItem.id, SqlInboxItem.created_at, SqlInboxItem.agent_id).where(
                SqlInboxItem.workspace_id == current_workspace_id(),
                SqlInboxItem.user_id == user_id,
                SqlInboxItem.status == unread,
            )
            if after is not None:
                stmt = stmt.where(self._before_cursor(after))
            stmt = (
                stmt.order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc())
                .limit(limit + 1)
                .with_for_update()
            )
            rows = session.execute(stmt).all()
            read = rows[:limit]
            ids = [row.id for row in read if agent_id is None or row.agent_id == agent_id]
            if ids:
                session.execute(
                    sql_update(SqlInboxItem)
                    .where(
                        SqlInboxItem.workspace_id == current_workspace_id(),
                        SqlInboxItem.id.in_(ids),
                        SqlInboxItem.user_id == user_id,
                        SqlInboxItem.status == unread,
                    )
                    .values(status=encode_inbox_item_status("read"))
                    .execution_options(synchronize_session=False)
                )
            next_cursor = (read[-1].created_at, read[-1].id) if len(rows) > limit else None
            return ids, next_cursor

        return run_write_transaction(self._session_immediate, "mark_inbox_items_read", write)

    def update(
        self,
        item_id: str,
        user_id: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolution_action: int | None = None,
        feedback_text: str | None = None,
        now: int,
    ) -> InboxItem | None:
        """See base class."""

        def write(session: Session) -> InboxItem | None:
            require_active_account(session, user_id)
            row = self._owned_row(session, item_id, user_id, for_update=True)
            if row is None:
                return None
            reason, action, text = _answer(row.resolution)
            # A read or unread mark never reopens a resolved item; only a
            # resolution of "none" does, and it sets the status itself.
            if status is not None and (resolution is not None or row.status in _OPEN_STATUS_CODES):
                row.status = encode_inbox_item_status(status)
            if resolution is not None:
                reason, action = resolution, resolution_action
                if resolution != "none":
                    row.resolved_at = now
            if feedback_text is not None:
                text = feedback_text
            row.resolution = _resolution_envelope(reason, action, text)
            session.flush()
            return _to_entity(row)

        return _sized(
            lambda: run_write_transaction(self._session_immediate, "update_inbox_item", write)
        )
