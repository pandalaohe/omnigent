"""Dialect-specific full-text DDL helpers for ``session_search_index``.

Both ORM ``metadata.create_all`` (used by unit tests and CockroachDB schema
bootstrap) and the Alembic migration call these helpers so PostgreSQL,
CockroachDB, SQLite/D1, and MySQL all end up with identical search structures.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError

_logger = logging.getLogger(__name__)

_TABLE = "session_search_index"
_FTS5_TABLE = "session_search_index_fts"
_PG_TSV_COL = "search_tsv"
_PG_TSV_INDEX = "ix_session_search_tsv"
_MYSQL_FT_INDEX = "ix_session_search_index_ft"
_MYSQL_TITLE_INDEX = "ix_session_search_index_title"

_SQLITE_FTS_DIALECTS = frozenset({"sqlite", "cloudflare_d1"})

_PG_TSV_EXPR = (
    "setweight(to_tsvector('simple', COALESCE(title_tokens, '')), 'A') || "
    "setweight(to_tsvector('simple', COALESCE(meta_tokens, '')), 'B') || "
    "setweight(to_tsvector('simple', COALESCE(body_tokens, '')), 'C')"
)
# CockroachDB 23.2 supports to_tsvector('simple', ...) + GIN(TSVECTOR) without setweight().
_CRDB_TSV_EXPR = (
    "to_tsvector('simple', COALESCE(title_tokens, '') || ' ' || "
    "COALESCE(meta_tokens, '') || ' ' || COALESCE(body_tokens, ''))"
)

_SQLITE_TRIGGERS = (
    "session_search_index_ai",
    "session_search_index_ad",
    "session_search_index_au",
)


def ensure_session_search_fts(
    connection: Any,
    *,
    flush_crdb: Callable[[], None] | None = None,
) -> None:
    """Create dialect-specific FTS column, virtual table, triggers, or indexes."""
    dialect = connection.dialect.name
    if dialect in {"postgresql", "cockroachdb"}:
        inspector = inspect(connection)
        cols = {col["name"] for col in inspector.get_columns(_TABLE)}
        if _PG_TSV_COL not in cols:
            tsv_expr = _CRDB_TSV_EXPR if dialect == "cockroachdb" else _PG_TSV_EXPR
            connection.execute(
                text(
                    f"ALTER TABLE {_TABLE} ADD COLUMN {_PG_TSV_COL} "
                    f"TSVECTOR GENERATED ALWAYS AS ({tsv_expr}) STORED"
                )
            )
            if flush_crdb is not None:
                flush_crdb()
            inspector = inspect(connection)
        idx_names = {idx["name"] for idx in inspector.get_indexes(_TABLE)}
        if _PG_TSV_INDEX not in idx_names:
            connection.execute(
                text(f"CREATE INDEX {_PG_TSV_INDEX} ON {_TABLE} USING GIN ({_PG_TSV_COL})")
            )
            if flush_crdb is not None:
                flush_crdb()
        return

    if dialect in _SQLITE_FTS_DIALECTS:
        try:
            connection.execute(
                text(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS {_FTS5_TABLE} USING fts5("
                    "title_tokens, meta_tokens, body_tokens, "
                    f"content='{_TABLE}', content_rowid='rowid', tokenize='unicode61')"
                )
            )
        except OperationalError as exc:
            orig_msg = (
                str(exc.orig).lower()
                if getattr(exc, "orig", None) is not None
                else str(exc).lower()
            )
            if "no such module: fts5" in orig_msg or "no such module" in orig_msg:
                _logger.warning(
                    "SQLite FTS5 unavailable (%s); falling back to index LIKE search", exc
                )
                return
            raise
        connection.execute(
            text(
                f"CREATE TRIGGER IF NOT EXISTS session_search_index_ai "
                f"AFTER INSERT ON {_TABLE} BEGIN "
                f"INSERT INTO {_FTS5_TABLE}(rowid, title_tokens, meta_tokens, body_tokens) "
                "VALUES (new.rowid, new.title_tokens, new.meta_tokens, new.body_tokens); "
                "END"
            )
        )
        connection.execute(
            text(
                f"CREATE TRIGGER IF NOT EXISTS session_search_index_ad "
                f"AFTER DELETE ON {_TABLE} BEGIN "
                f"INSERT INTO {_FTS5_TABLE}("
                f"{_FTS5_TABLE}, rowid, title_tokens, meta_tokens, body_tokens) "
                "VALUES ("
                "'delete', old.rowid, old.title_tokens, old.meta_tokens, old.body_tokens); "
                "END"
            )
        )
        connection.execute(
            text(
                f"CREATE TRIGGER IF NOT EXISTS session_search_index_au "
                f"AFTER UPDATE OF title_tokens, meta_tokens, body_tokens ON {_TABLE} BEGIN "
                f"INSERT INTO {_FTS5_TABLE}("
                f"{_FTS5_TABLE}, rowid, title_tokens, meta_tokens, body_tokens) "
                "VALUES ("
                "'delete', old.rowid, old.title_tokens, old.meta_tokens, old.body_tokens); "
                f"INSERT INTO {_FTS5_TABLE}(rowid, title_tokens, meta_tokens, body_tokens) "
                "VALUES (new.rowid, new.title_tokens, new.meta_tokens, new.body_tokens); "
                "END"
            )
        )
        return

    if dialect == "mysql":
        idx_names = {idx["name"] for idx in inspect(connection).get_indexes(_TABLE)}
        if _MYSQL_FT_INDEX not in idx_names:
            connection.execute(
                text(
                    f"CREATE FULLTEXT INDEX {_MYSQL_FT_INDEX} "
                    f"ON {_TABLE} (title, meta_text, digest_text) WITH PARSER ngram"
                )
            )
        if _MYSQL_TITLE_INDEX not in idx_names:
            connection.execute(
                text(
                    f"CREATE FULLTEXT INDEX {_MYSQL_TITLE_INDEX} "
                    f"ON {_TABLE} (title) WITH PARSER ngram"
                )
            )


def drop_session_search_fts(
    connection: Any,
    *,
    flush_crdb: Callable[[], None] | None = None,
) -> None:
    """Drop dialect-specific FTS objects prior to dropping ``session_search_index``."""
    dialect = connection.dialect.name
    if dialect in {"postgresql", "cockroachdb"}:
        inspector = inspect(connection)
        idx_names = {idx["name"] for idx in inspector.get_indexes(_TABLE)}
        if _PG_TSV_INDEX in idx_names:
            connection.execute(text(f"DROP INDEX IF EXISTS {_PG_TSV_INDEX}"))
            if flush_crdb is not None:
                flush_crdb()
        cols = {col["name"] for col in inspect(connection).get_columns(_TABLE)}
        if _PG_TSV_COL in cols:
            connection.execute(text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_PG_TSV_COL}"))
            if flush_crdb is not None:
                flush_crdb()
        return

    if dialect in _SQLITE_FTS_DIALECTS:
        for trigger_name in _SQLITE_TRIGGERS:
            connection.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        connection.execute(text(f"DROP TABLE IF EXISTS {_FTS5_TABLE}"))
        return

    if dialect == "mysql":
        idx_names = {idx["name"] for idx in inspect(connection).get_indexes(_TABLE)}
        for idx_name in (_MYSQL_FT_INDEX, _MYSQL_TITLE_INDEX):
            if idx_name in idx_names:
                connection.execute(text(f"DROP INDEX {idx_name} ON {_TABLE}"))
