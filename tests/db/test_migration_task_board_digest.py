"""Migration, constraint, and multi-dialect checks for task_board digest tables (a9ac20261215)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db import OmnigentBase
from omnigent.db.db_models import (
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardOrganizerQueue,
)
from omnigent.db.discussion_models import SqlDiscussion
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine
from omnigent.server.session_archive_tables import (
    NOT_SESSION_SCOPED,
    SESSION_TABLES,
    all_base_tables,
)

_PREVIOUS = "a99c20261214"
_S1_REVISION = "a9ac20261215"
_REVISION = "a9bc20261215"
_DEEPER_PARENT = "a98c20261213"

_TABLES = {
    "task_board_asks": ["workspace_id", "owner_id", "ask_id"],
    "task_board_ask_links": ["workspace_id", "owner_id", "ask_id", "source_id", "uid"],
    "task_board_acceptance_offers": ["workspace_id", "owner_id", "source_id", "offer_id"],
    "task_board_organizer_queue": ["workspace_id", "owner_id", "project_key"],
}

_NOW = datetime(2026, 12, 15, 6, 30, 0, tzinfo=UTC).timestamp()


def _alembic_command(uri: str, engine: sa.Engine, direction: str, revision: str) -> None:
    from omnigent.db.cockroachdb import (
        _crdb_server_version,
        _prepare_crdb_schema_transaction,
    )

    config = _build_alembic_config(uri)
    crdb_version = _crdb_server_version(engine) if engine.dialect.name == "cockroachdb" else None
    with engine.connect() as conn:
        if crdb_version is not None:
            _prepare_crdb_schema_transaction(conn, crdb_version)
        config.attributes["connection"] = conn
        if direction == "upgrade":
            command.upgrade(config, revision)
        else:
            command.downgrade(config, revision)
        conn.commit()


def test_task_board_digest_is_single_head() -> None:
    """One Alembic head exists and chains a9bc20261215 -> a9ac20261215 -> a99c20261214."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    chain = {r.revision for r in script.walk_revisions(_PREVIOUS, heads[0])}
    assert {_REVISION, _S1_REVISION} <= chain
    rev = script.get_revision(_REVISION)
    assert rev is not None
    assert rev.down_revision == _S1_REVISION
    s1_rev = script.get_revision(_S1_REVISION)
    assert s1_rev is not None
    assert s1_rev.down_revision == _PREVIOUS


def test_task_board_digest_archive_classification() -> None:
    """All four digest tables register on OmnigentBase and classify as NOT_SESSION_SCOPED."""
    expected = set(_TABLES)
    assert expected <= set(OmnigentBase.metadata.tables)
    all_tables = set(all_base_tables())
    assert expected <= all_tables
    assert expected <= NOT_SESSION_SCOPED
    assert not (expected & set(SESSION_TABLES))
    assert all_tables == set(SESSION_TABLES) | set(NOT_SESSION_SCOPED)


def test_task_board_digest_deep_downgrade_preflight_sqlite(tmp_path: Path) -> None:
    """Deeper downgrade must refuse before dropping digest tables when discussions exist."""
    db_file = tmp_path / "preflight.db"
    uri = f"sqlite:///{db_file}"
    cfg = _build_alembic_config(uri)
    command.upgrade(cfg, _REVISION)
    engine = sa.create_engine(uri)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlDiscussion).values(
                    workspace_id=0,
                    id="bb" * 16,
                    starting_session_id="aa" * 16,
                    owner_id="alice@example.test",
                    question=b"q",
                    settings_payload=b"{}",
                    status=6,
                    round=1,
                    max_rounds=5,
                    clock_checkpoint_s=0,
                    clock_elapsed_ms=0,
                    last_clock_tick_ms=None,
                    max_time_s=600,
                    extensions_payload=b"[]",
                    hit_limits_mask=0,
                    deferred_transition=0,
                    pending_owes_payload=b"{}",
                    decision_version=0,
                    decision_payload=b"{}",
                    consecutive_skipped_syntheses=0,
                    consecutive_no_change=0,
                    open_ask_id=None,
                    summary_payload=None,
                    auto_assembled=False,
                    stop_reason="ended",
                    lease_owner=None,
                    lease_generation=0,
                    lease_until=None,
                    delete_fenced_at=None,
                    created_at=100,
                    updated_at=100,
                    adjourned_at=None,
                )
            )

        with pytest.raises(RuntimeError, match="Discussion records remain"):
            with engine.begin() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, _DEEPER_PARENT)

        insp = sa.inspect(engine)
        assert set(_TABLES) <= set(insp.get_table_names())
        assert "ask_closed_by_offer" in {
            c["name"] for c in insp.get_columns("task_board_acceptance_offers")
        }
        assert "ask_prior_shelved_at" in {
            c["name"] for c in insp.get_columns("task_board_acceptance_offers")
        }
        assert "item_cursor" in {c["name"] for c in insp.get_columns("task_board_organizer_queue")}

        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, _S1_REVISION)
        insp_s1 = sa.inspect(engine)
        assert set(_TABLES) <= set(insp_s1.get_table_names())
        assert "ask_closed_by_offer" not in {
            c["name"] for c in insp_s1.get_columns("task_board_acceptance_offers")
        }
        assert "ask_prior_shelved_at" not in {
            c["name"] for c in insp_s1.get_columns("task_board_acceptance_offers")
        }
        assert "item_cursor" not in {
            c["name"] for c in insp_s1.get_columns("task_board_organizer_queue")
        }

        with engine.begin() as conn:
            conn.execute(sa.delete(SqlDiscussion))
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, _PREVIOUS)
        assert not (set(_TABLES) & set(sa.inspect(engine).get_table_names()))
    finally:
        engine.dispose()
        clear_engine_cache()


def test_task_board_digest_constraints_and_round_trip(db_uri: str) -> None:
    """Verify non-partial unique indexes, NULL multiplicity, case keys, and downgrade."""
    engine = get_or_create_engine(db_uri)
    inspector = sa.inspect(engine)
    for table_name, expected_pk in _TABLES.items():
        assert table_name in inspector.get_table_names()
        assert inspector.get_pk_constraint(table_name)["constrained_columns"] == expected_pk

    owner = "mig-digest@example.test"
    with Session(engine) as session:
        # Multiple NULL values allowed across dedupe and confirmed_item_key unique indexes.
        session.add_all(
            [
                SqlTaskBoardAsk(
                    workspace_id=0,
                    owner_id=owner,
                    ask_id="AskAlpha",
                    project_key="proj-1",
                    source_kind="native",
                    title="First Ask",
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                SqlTaskBoardAsk(
                    workspace_id=0,
                    owner_id=owner,
                    ask_id="askalpha",
                    project_key="proj-1",
                    source_kind="native",
                    title="Case Distinct Ask",
                    created_at=_NOW + 1.0,
                    updated_at=_NOW + 1.0,
                ),
                SqlTaskBoardAskLink(
                    workspace_id=0,
                    owner_id=owner,
                    ask_id="AskAlpha",
                    source_id="native",
                    uid="n-shared",
                    link_state="suggested",
                    link_origin="organizer",
                    user_locked=False,
                    confirmed_item_key=None,
                    updated_at=_NOW,
                ),
                SqlTaskBoardAskLink(
                    workspace_id=0,
                    owner_id=owner,
                    ask_id="askalpha",
                    source_id="native",
                    uid="n-shared",
                    link_state="suggested",
                    link_origin="organizer",
                    user_locked=False,
                    confirmed_item_key=None,
                    updated_at=_NOW,
                ),
                SqlTaskBoardAcceptanceOffer(
                    workspace_id=0,
                    owner_id=owner,
                    source_id="native",
                    offer_id="offer-1",
                    ask_id="AskAlpha",
                    uid="n-shared",
                    project_key="proj-1",
                    state="pending",
                    offered_at=_NOW,
                    expires_at=_NOW + 259200.0,
                ),
                SqlTaskBoardOrganizerQueue(
                    workspace_id=0,
                    owner_id=owner,
                    project_key="proj-1",
                    dirty_rev=1,
                    processed_rev=0,
                    remaining_backlog=0,
                    updated_at=_NOW,
                ),
            ]
        )
        session.commit()

        loaded_asks = session.scalars(
            sa.select(SqlTaskBoardAsk)
            .where(SqlTaskBoardAsk.owner_id == owner)
            .order_by(SqlTaskBoardAsk.created_at)
        ).all()
        assert [row.ask_id for row in loaded_asks] == ["AskAlpha", "askalpha"]

    with Session(engine) as session:
        session.add(
            SqlTaskBoardAsk(
                workspace_id=0,
                owner_id=owner,
                ask_id="ask-dedupe-1",
                project_key="proj-1",
                source_kind="native",
                title="Origin 1",
                origin_dedupe_key="dedupe-hash-1",
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        session.commit()

    with pytest.raises(IntegrityError):
        with Session(engine) as session:
            session.add(
                SqlTaskBoardAsk(
                    workspace_id=0,
                    owner_id=owner,
                    ask_id="ask-dedupe-2",
                    project_key="proj-1",
                    source_kind="native",
                    title="Origin 2",
                    origin_dedupe_key="dedupe-hash-1",
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            session.commit()

    with Session(engine) as session:
        link = session.get(SqlTaskBoardAskLink, (0, owner, "AskAlpha", "native", "n-shared"))
        assert link is not None
        link.link_state = "confirmed"
        link.confirmed_item_key = "native/n-shared"
        session.commit()

    with pytest.raises(IntegrityError):
        with Session(engine) as session:
            other = session.get(SqlTaskBoardAskLink, (0, owner, "askalpha", "native", "n-shared"))
            assert other is not None
            other.link_state = "confirmed"
            other.confirmed_item_key = "native/n-shared"
            session.commit()

    with Session(engine) as session:
        for model in (
            SqlTaskBoardOrganizerQueue,
            SqlTaskBoardAcceptanceOffer,
            SqlTaskBoardAskLink,
            SqlTaskBoardAsk,
        ):
            session.execute(sa.delete(model).where(model.owner_id == owner))
        session.commit()

    try:
        _alembic_command(db_uri, engine, "downgrade", _PREVIOUS)
        insp_down = sa.inspect(engine)
        assert not (set(_TABLES) & set(insp_down.get_table_names()))
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
    insp_up = sa.inspect(engine)
    assert set(_TABLES) <= set(insp_up.get_table_names())
    assert "ask_closed_by_offer" in {
        c["name"] for c in insp_up.get_columns("task_board_acceptance_offers")
    }
    assert "ask_prior_shelved_at" in {
        c["name"] for c in insp_up.get_columns("task_board_acceptance_offers")
    }
    assert "item_cursor" in {c["name"] for c in insp_up.get_columns("task_board_organizer_queue")}
