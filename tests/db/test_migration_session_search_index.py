"""Tests for the ``session_search_index`` migration and dialect FTS structures."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.db_models import SqlSessionSearchIndex
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_NEW_REVISION = "a98c20261213"
_PRE_REVISION = "a97c20261213"


def test_session_search_index_migration_roundtrip_sqlite(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'search_index.db'}"
    cfg = _build_alembic_config(uri)
    engine = get_or_create_engine(uri)
    try:
        inspector = sa.inspect(engine)
        assert "session_search_index" in inspector.get_table_names()
        assert "session_search_index_fts" in inspector.get_table_names()
        idx_names = {idx["name"] for idx in inspector.get_indexes("session_search_index")}
        assert {
            "ix_session_search_owner_updated",
            "ix_session_search_dirty",
            "ix_session_search_tier_month",
        } <= idx_names

        # Verify SQLite triggers sync FTS5 on insert, update, delete.
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlSessionSearchIndex).values(
                    workspace_id=0,
                    session_id="0123456789abcdef0123456789abcdef",
                    root_id="0123456789abcdef0123456789abcdef",
                    kind=1,
                    title="Initial Title",
                    title_tokens="initial title",
                    meta_tokens="",
                    body_tokens="",
                    digest_text="",
                    labels_text="",
                    meta_text="",
                    created_at=100,
                    updated_at=100,
                )
            )
            hits = conn.execute(
                sa.text(
                    "SELECT s.session_id FROM session_search_index_fts AS f "
                    "JOIN session_search_index AS s ON s.rowid = f.rowid "
                    "WHERE session_search_index_fts MATCH 'initial'"
                )
            ).fetchall()
            assert len(hits) == 1

            conn.execute(
                sa.update(SqlSessionSearchIndex)
                .where(SqlSessionSearchIndex.session_id == "0123456789abcdef0123456789abcdef")
                .values(title="Renamed Title", title_tokens="renamed title")
            )
            old_hits = conn.execute(
                sa.text(
                    "SELECT s.session_id FROM session_search_index_fts AS f "
                    "JOIN session_search_index AS s ON s.rowid = f.rowid "
                    "WHERE session_search_index_fts MATCH 'initial'"
                )
            ).fetchall()
            new_hits = conn.execute(
                sa.text(
                    "SELECT s.session_id FROM session_search_index_fts AS f "
                    "JOIN session_search_index AS s ON s.rowid = f.rowid "
                    "WHERE session_search_index_fts MATCH 'renamed'"
                )
            ).fetchall()
            assert old_hits == []
            assert len(new_hits) == 1

            conn.execute(
                sa.delete(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.session_id == "0123456789abcdef0123456789abcdef"
                )
            )
            after_del = conn.execute(
                sa.text(
                    "SELECT count(*) FROM session_search_index_fts "
                    "WHERE session_search_index_fts MATCH 'renamed'"
                )
            ).scalar_one()
            assert after_del == 0

        command.downgrade(cfg, _PRE_REVISION)
        inspector = sa.inspect(engine)
        assert "session_search_index" not in inspector.get_table_names()
        assert "session_search_index_fts" not in inspector.get_table_names()

        command.upgrade(cfg, _NEW_REVISION)
        inspector = sa.inspect(engine)
        assert "session_search_index" in inspector.get_table_names()
        assert "session_search_index_fts" in inspector.get_table_names()

        # Spec-10: Missing FTS5 module falls back, while unrelated SQLite DDL errors re-raise.
        from unittest.mock import MagicMock

        from sqlalchemy.exc import OperationalError

        from omnigent.db.session_search_ddl import ensure_session_search_fts

        class _NoFts5Conn:
            dialect = MagicMock(name="sqlite")

            def __init__(self, msg: str) -> None:
                self.dialect.name = "sqlite"
                self._msg = msg

            def execute(self, *_a: object, **_kw: object) -> None:
                raise OperationalError(
                    "CREATE VIRTUAL TABLE session_search_index_fts USING fts5(...)",
                    {},
                    Exception(self._msg),
                )

        ensure_session_search_fts(_NoFts5Conn("no such module: fts5"))
        import pytest

        with pytest.raises(OperationalError):
            ensure_session_search_fts(_NoFts5Conn("disk I/O error"))
    finally:
        engine.dispose()
        clear_engine_cache()


def test_session_search_index_dialect_fts_present(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    dialect = engine.dialect.name
    inspector = sa.inspect(engine)
    assert "session_search_index" in inspector.get_table_names()
    idx_names = {idx["name"] for idx in inspector.get_indexes("session_search_index")}
    assert {
        "ix_session_search_owner_updated",
        "ix_session_search_dirty",
        "ix_session_search_tier_month",
    } <= idx_names

    if dialect in {"postgresql", "cockroachdb"}:
        cols = {col["name"] for col in inspector.get_columns("session_search_index")}
        assert "search_tsv" in cols
        assert "ix_session_search_tsv" in idx_names
    elif dialect in {"sqlite", "cloudflare_d1"}:
        assert "session_search_index_fts" in inspector.get_table_names()
    elif dialect == "mysql":
        assert {"ix_session_search_index_ft", "ix_session_search_index_title"} <= idx_names


def test_session_search_index_downgrade_preflights_pending_lead_notices(tmp_path: Path) -> None:
    """Deeper downgrade crossing a97c refuses before dropping search schema; 1-step still works."""
    import pytest

    from omnigent.db.db_models import SqlScheduledRunLeadNotice

    db_file = tmp_path / "search_preflight.db"
    uri = f"sqlite:///{db_file}"
    cfg = _build_alembic_config(uri)
    command.upgrade(cfg, _NEW_REVISION)
    engine = sa.create_engine(uri)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlScheduledRunLeadNotice.__table__).values(
                    workspace_id=0,
                    run_id="01" * 16,
                    scheduled_task_id="02" * 16,
                    conversation_id="03" * 16,
                    task_name="nightly",
                    task_owner="owner",
                    status=1,
                    error_code=None,
                    queued_at=100,
                    attempt_after=200,
                )
            )

        with pytest.raises(RuntimeError, match="Scheduled run notices are pending"):
            command.downgrade(cfg, "a96c20261212")

        inspector = sa.inspect(engine)
        assert "session_search_index" in inspector.get_table_names()
        assert "session_search_index_fts" in inspector.get_table_names()
        with engine.connect() as conn:
            ver = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == _NEW_REVISION
            notice_count = conn.execute(
                sa.text("SELECT count(*) FROM scheduled_run_lead_notices")
            ).scalar_one()
            assert notice_count == 1

        # One-step downgrade to a97c keeps scheduled_run_lead_notices intact, so it succeeds.
        command.downgrade(cfg, _PRE_REVISION)
        inspector = sa.inspect(engine)
        assert "session_search_index" not in inspector.get_table_names()
        assert "session_search_index_fts" not in inspector.get_table_names()
        with engine.connect() as conn:
            ver = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == _PRE_REVISION
            notice_count = conn.execute(
                sa.text("SELECT count(*) FROM scheduled_run_lead_notices")
            ).scalar_one()
            assert notice_count == 1
    finally:
        engine.dispose()
        clear_engine_cache()
