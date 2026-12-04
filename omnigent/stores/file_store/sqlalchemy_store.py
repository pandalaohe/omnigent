"""SQLAlchemy-backed file store."""

from __future__ import annotations

import builtins
import json
from typing import Any

from sqlalchemy import ColumnElement, Engine, and_, asc, desc, func, or_, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlFile, Uuid16, current_workspace_id, normalize_uuid
from omnigent.db.keyset import keyset_after
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    generate_file_id,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import PagedList, StoredFile
from omnigent.stores.file_store import FileStore


def _to_entity(row: SqlFile) -> StoredFile:
    """
    Convert a :class:`SqlFile` ORM row to a :class:`StoredFile` entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`StoredFile` dataclass instance.
    """
    return StoredFile(
        id=row.id,
        created_at=row.created_at,
        filename=row.filename,
        bytes=row.bytes,
        content_type=row.content_type,
        session_id=row.session_id,
        blob_key=row.blob_key,
        source_metadata=(
            json.loads(row.source_metadata) if row.source_metadata is not None else None
        ),
    )


def _effective_blob_key(row: SqlFile) -> str:
    """Artifact-store key for *row*'s bytes: ``blob_key`` or ``id`` if NULL."""
    return row.blob_key if row.blob_key is not None else row.id


def _blob_referrers_filter(
    blob_key: str,
) -> ColumnElement[bool]:
    """Predicate matching every row that references *blob_key*.

    ``id``/``blob_key`` are Uuid16 (binary); the COALESCE is typed so the
    bound value is encoded the same way, not compared as text. Shared by the
    orphan check and the purge operations so they always agree on referrers.
    """
    return func.coalesce(SqlFile.blob_key, SqlFile.id, type_=Uuid16()) == normalize_uuid(blob_key)


def _decode_source_metadata(row: SqlFile) -> dict[str, Any]:
    """Decode a row's opaque JSON metadata, tolerating absent/corrupt values."""
    if row.source_metadata is None:
        return {}
    try:
        decoded = json.loads(row.source_metadata)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _delete_rows_returning_orphans(
    session: Session, rows: builtins.list[SqlFile]
) -> builtins.list[str]:
    """Delete *rows* and return the blob keys no surviving row (any session) still uses."""
    blob_keys = {_effective_blob_key(row) for row in rows}
    for row in rows:
        session.delete(row)
    session.flush()
    orphaned: builtins.list[str] = []
    for blob_key in blob_keys:
        with query_name_scope("omnigent.file_store.count_blob_key_refs"):
            still_referenced = session.execute(
                select(SqlFile.id)
                .where(
                    SqlFile.workspace_id == current_workspace_id(),
                    _blob_referrers_filter(blob_key),
                )
                .limit(1)
            ).first()
        if still_referenced is None:
            orphaned.append(blob_key)
    return orphaned


def merge_file_metadata(
    session: Session,
    file_id: str,
    session_id: str,
    key: str,
    changes: dict[str, Any],
    *,
    max_bytes: int,
) -> StoredFile | None:
    """Merge metadata in the caller's transaction after a locked scope check."""
    with query_name_scope("omnigent.file_store.lock_file_by_id"):
        row = session.scalar(
            select(SqlFile)
            .where(
                SqlFile.workspace_id == current_workspace_id(),
                SqlFile.id == file_id,
                SqlFile.session_id == normalize_uuid(session_id),
            )
            .with_for_update()
        )
    if row is None or row.session_id != normalize_uuid(session_id):
        return None
    metadata = json.loads(row.source_metadata) if row.source_metadata else {}
    nested = metadata.get(key)
    merged = dict(nested) if isinstance(nested, dict) else {}
    merged.update(changes)
    metadata[key] = {name: value for name, value in merged.items() if value is not None}
    encoded = json.dumps(metadata)
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("The file's metadata is too large to store")
    row.source_metadata = encoded
    return _to_entity(row)


class SqlAlchemyFileStore(FileStore):
    """
    SQLAlchemy-backed implementation of :class:`FileStore`.

    Persists file metadata in a relational database via
    SQLAlchemy ORM.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the SQLAlchemy file store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///files.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.file_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.file_store",
            immediate=True,
        )
        # SQLite's immediate sessions take the write lock before the first
        # read; other dialects lock the referrer rows explicitly.
        self._supports_for_update = self._engine.dialect.name != "sqlite"

    @property
    def transaction_engine(self) -> Engine:
        """Expose the engine for coordinated writes to core file rows."""
        return self._engine

    def create(
        self,
        filename: str,
        bytes: int,
        content_type: str | None = None,
        session_id: str | None = None,
        file_id: str | None = None,
        blob_key: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> StoredFile:
        """
        Record a new file in the database.

        :param filename: Original filename.
        :param bytes: File size in bytes.
        :param content_type: MIME type.
        :param session_id: Owning session id, or ``None`` for
            global files.
        :param file_id: Caller-chosen id (a fork pre-allocates ids for
            the file copies it creates), or ``None`` to generate one.
        :param blob_key: Artifact-store key for the row's bytes. A fork
            passes the source row's blob so the copy shares the bytes;
            ``None`` (default) points the row at its own ``file_id`` — an
            independent blob the uploader is expected to ``put`` there.
        :param source_metadata: Opaque JSON-able dict of metadata about
            the original upload before any server-side transform, or
            ``None`` when there is nothing to record.
        :returns: The newly created :class:`StoredFile`.
        """
        file_id = file_id if file_id is not None else generate_file_id()
        # New rows always store an explicit blob_key so the shared-blob
        # reference count is a plain equality (no COALESCE needed for them);
        # only pre-migration rows carry NULL and fall back to id on read.
        blob_key = blob_key if blob_key is not None else file_id
        created_at = now_epoch()
        encoded_metadata = json.dumps(source_metadata) if source_metadata is not None else None

        def write(session: Session) -> StoredFile:
            row = SqlFile(
                id=file_id,
                created_at=created_at,
                filename=filename,
                bytes=bytes,
                content_type=content_type,
                session_id=session_id,
                blob_key=blob_key,
                source_metadata=encoded_metadata,
            )
            session.add(row)
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_file", write)

    def is_blob_key_orphaned(self, blob_key: str) -> bool:
        """
        Whether no file row references *blob_key* any more.

        A blob is shared when a fork copies a row without copying the bytes,
        so the artifact-store blob may only be deleted once the last file row
        pointing at it is gone. Callers delete the row first, then check this
        before removing the blob.

        :param blob_key: The artifact-store key to test, e.g. an
            :func:`_effective_blob_key` value.
        :returns: ``True`` when the blob is safe to delete (no referrers).
        """
        with self._session("count_blob_key_refs") as session:
            row = session.execute(
                select(SqlFile.id)
                .where(
                    SqlFile.workspace_id == current_workspace_id(),
                    _blob_referrers_filter(blob_key),
                )
                .limit(1)
            ).first()
            return row is None

    def get(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> StoredFile | None:
        """
        Fetch file metadata by ID.

        When ``session_id`` is set, only returns the file if it
        belongs to that session.

        :param file_id: Unique file identifier.
        :param session_id: If set, verify ownership.
        :returns: The :class:`StoredFile` if found, otherwise
            ``None``.
        """
        with self._session("select_file_by_id") as session:
            row = session.get(SqlFile, (current_workspace_id(), file_id))
            if row is None:
                return None
            if session_id is not None and row.session_id != normalize_uuid(session_id):
                return None
            return _to_entity(row)

    def list(
        self,
        session_id: str,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
        include_unscoped: bool = False,
    ) -> PagedList[StoredFile]:
        """
        List a session's files with cursor-based pagination.

        Always scoped to ``session_id`` — the query filters on it, so
        it is served by ``ix_files_session_id_created_at``.

        :param session_id: Owning session whose files to list.
        :param limit: Maximum number of files to return.
        :param after: Cursor file ID for forward pagination.
        :param before: Cursor file ID for backward pagination.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param include_unscoped: When ``True``, also return global
            files (``session_id IS NULL``).
        :returns: A :class:`PagedList` of :class:`StoredFile`.
        """
        with self._session("list_files") as session:
            is_desc = order == "desc"
            sort_fn = desc if is_desc else asc
            stmt = select(SqlFile).where(SqlFile.workspace_id == current_workspace_id())
            if include_unscoped:
                stmt = stmt.where(
                    or_(SqlFile.session_id == session_id, SqlFile.session_id.is_(None))
                )
            else:
                stmt = stmt.where(SqlFile.session_id == session_id)
            for cursor_id, descending in ((after, is_desc), (before, not is_desc)):
                if not cursor_id:
                    continue
                cursor = session.get(SqlFile, (current_workspace_id(), cursor_id))
                if cursor is None:
                    return PagedList(data=[], first_id=None, last_id=None, has_more=False)
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlFile.created_at, SqlFile.id),
                        (cursor.created_at, cursor.id),
                        descending=descending,
                    )
                )
            stmt = stmt.order_by(
                sort_fn(SqlFile.created_at),
                sort_fn(SqlFile.id),
            ).limit(limit + 1)
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
            entities = [_to_entity(r) for r in rows]
            return PagedList(
                data=entities,
                first_id=entities[0].id if entities else None,
                last_id=entities[-1].id if entities else None,
                has_more=has_more,
            )

    def delete(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> bool:
        """
        Delete file metadata by ID.

        When ``session_id`` is set, only deletes if the file
        belongs to that session.

        :param file_id: Unique file identifier.
        :param session_id: If set, verify ownership.
        :returns: ``True`` if deleted, ``False`` otherwise.
        """

        def write(session: Session) -> bool:
            with query_name_scope("omnigent.file_store.select_file_by_id"):
                row = session.get(SqlFile, (current_workspace_id(), file_id))
            if not row:
                return False
            if session_id is not None and row.session_id != normalize_uuid(session_id):
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_file", write)

    def delete_all_for_session(self, session_id: str) -> builtins.list[str]:
        """
        Delete all file metadata for a session.

        Because a fork copy can share a blob (its ``blob_key`` points at
        another session's row), the deleted rows' blobs may still be
        referenced elsewhere. This returns only the blob keys that became
        **orphaned** — the caller deletes exactly those artifact bytes, so a
        fork's shared blob survives its source session's deletion.

        :param session_id: Owning session/conversation id.
        :returns: The now-orphaned artifact-store keys to clean up.
        """

        def write(session: Session) -> builtins.list[str]:
            stmt = select(SqlFile).where(
                SqlFile.workspace_id == current_workspace_id(),
                SqlFile.session_id == session_id,
            )
            with query_name_scope("omnigent.file_store.list_session_files_for_delete"):
                rows = list(session.execute(stmt).scalars().all())
            return _delete_rows_returning_orphans(session, rows)

        return run_write_transaction(self._session_immediate, "delete_session_files", write)

    def delete_session_files_batch(
        self, session_id: str, *, limit: int
    ) -> tuple[int, builtins.list[str]]:
        """
        Delete up to *limit* of a session's file rows, oldest first, in one transaction.

        Reads them through the session/creation-time index, so each call
        examines at most *limit* of the session's rows.

        :param session_id: Owning session/conversation id.
        :param limit: Most rows to delete, e.g. ``100``.
        :returns: The number of rows deleted and their blob keys.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")

        def write(session: Session) -> tuple[int, builtins.list[str]]:
            stmt = (
                select(SqlFile)
                .where(
                    SqlFile.workspace_id == current_workspace_id(),
                    SqlFile.session_id == session_id,
                )
                .order_by(asc(SqlFile.created_at), asc(SqlFile.id))
                .limit(limit)
            )
            with query_name_scope("omnigent.file_store.list_session_files_batch_for_delete"):
                rows = list(session.execute(stmt).scalars().all())
            blob_keys = sorted({_effective_blob_key(row) for row in rows})
            for row in rows:
                session.delete(row)
            return len(rows), blob_keys

        return run_write_transaction(self._session_immediate, "delete_session_files_batch", write)

    def _referrer_rows(
        self,
        session: Session,
        blob_key: str,
        *,
        lock: bool,
    ) -> builtins.list[SqlFile]:
        """Every row referencing *blob_key*, optionally locked for update."""
        stmt = select(SqlFile).where(
            SqlFile.workspace_id == current_workspace_id(),
            _blob_referrers_filter(blob_key),
        )
        if lock and self._supports_for_update:
            stmt = stmt.with_for_update()
        return list(session.execute(stmt).scalars().all())

    @staticmethod
    def _purge_state(metadata: dict[str, Any]) -> dict[str, Any] | None:
        """The row's ``source_metadata["purge"]`` mapping, or ``None``."""
        purge = metadata.get("purge")
        return purge if isinstance(purge, dict) else None

    def list_blob_referrers(self, blob_key: str) -> builtins.list[StoredFile]:
        """
        Return every file row whose bytes live under *blob_key*.

        A fork copy shares the source's blob, so one artifact-store key can
        back rows in several sessions. The archive cleanup re-checks this set
        after claiming so it never deletes bytes a later fork still needs.

        :param blob_key: The artifact-store key to resolve.
        :returns: The referencing rows (possibly empty).
        """
        with self._session("list_blob_referrers") as session:
            return [_to_entity(row) for row in self._referrer_rows(session, blob_key, lock=False)]

    def claim_purge(
        self,
        blob_key: str,
        *,
        session_id: str,
        revision: int,
        now: int,
    ) -> builtins.list[StoredFile] | None:
        """
        Mark every referrer of *blob_key* as claimed for deletion.

        Runs in one transaction that locks the referrer rows. Refuses when any
        referrer belongs to another session (a shared blob) or already holds a
        ``done`` purge state, so a caller that receives rows may delete the
        blob once it re-checks the session revision.

        :param blob_key: The artifact-store key to claim.
        :param session_id: Session whose archive cleanup owns the claim.
        :param revision: The session's ``archive_revision`` at claim time.
        :param now: Unix epoch seconds of the claim.
        :returns: The claimed rows, or ``None`` when the blob is shared or
            already purged.
        """
        normalized_session = normalize_uuid(session_id)

        def write(session: Session) -> builtins.list[StoredFile] | None:
            rows = self._referrer_rows(session, blob_key, lock=True)
            if not rows:
                return None
            for row in rows:
                if row.session_id != normalized_session:
                    return None
                purge = self._purge_state(_decode_source_metadata(row))
                if purge is not None and purge.get("state") == "done":
                    return None
            for row in rows:
                metadata = _decode_source_metadata(row)
                metadata["purge"] = {"state": "claimed", "revision": revision, "at": now}
                row.source_metadata = json.dumps(metadata)
            session.flush()
            return [_to_entity(row) for row in rows]

        return run_write_transaction(self._session_immediate, "claim_blob_purge", write)

    def release_purge(self, blob_key: str) -> None:
        """
        Drop a ``claimed`` purge state from every referrer of *blob_key*.

        Used when the archive changed between claim and delete (unarchive,
        re-archive, or a fork copying the row). ``done`` rows are left alone:
        their bytes are gone, so they must never read as live again.

        :param blob_key: The artifact-store key whose claim to release.
        """

        def write(session: Session) -> None:
            for row in self._referrer_rows(session, blob_key, lock=True):
                metadata = _decode_source_metadata(row)
                purge = self._purge_state(metadata)
                if purge is None or purge.get("state") != "claimed":
                    continue
                del metadata["purge"]
                row.source_metadata = json.dumps(metadata) if metadata else None
            session.flush()

        run_write_transaction(self._session_immediate, "release_blob_purge", write)

    def finish_purge(self, blob_key: str, *, now: int) -> None:
        """
        Mark every referrer of *blob_key* as ``done``.

        Called after the artifact-store blob is deleted: ``done`` is the only
        state that means the bytes are gone.

        :param blob_key: The artifact-store key whose bytes were deleted.
        :param now: Unix epoch seconds the deletion finished.
        """

        def write(session: Session) -> None:
            for row in self._referrer_rows(session, blob_key, lock=True):
                metadata = _decode_source_metadata(row)
                purge = self._purge_state(metadata)
                revision = purge.get("revision", 0) if purge is not None else 0
                metadata["purge"] = {"state": "done", "revision": revision, "at": now}
                row.source_metadata = json.dumps(metadata)
            session.flush()

        run_write_transaction(self._session_immediate, "finish_blob_purge", write)
