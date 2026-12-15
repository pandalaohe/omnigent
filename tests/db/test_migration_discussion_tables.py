"""Schema migration and metadata checks for discussion tables (a99c20261214)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, StatementError

from omnigent.db import OmnigentBase
from omnigent.db.discussion_models import (
    SqlDiscussion,
    SqlDiscussionActiveSeat,
    SqlDiscussionActiveStarter,
    SqlDiscussionAsk,
    SqlDiscussionContribution,
    SqlDiscussionEvidence,
    SqlDiscussionHeldInput,
    SqlDiscussionLateSubmission,
    SqlDiscussionReleaseObligation,
    SqlDiscussionSeat,
    SqlDiscussionWake,
)
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine
from omnigent.server.session_archive_tables import (
    NOT_SESSION_SCOPED,
    SESSION_TABLES,
    all_base_tables,
)

_PREVIOUS = "a98c20261213"
_REVISION = "a99c20261214"
_MODELS = (
    SqlDiscussion,
    SqlDiscussionSeat,
    SqlDiscussionWake,
    SqlDiscussionContribution,
    SqlDiscussionEvidence,
    SqlDiscussionAsk,
    SqlDiscussionHeldInput,
    SqlDiscussionReleaseObligation,
    SqlDiscussionActiveStarter,
    SqlDiscussionActiveSeat,
    SqlDiscussionLateSubmission,
)
_SCHEMA_PATHS = [
    "migration",
    "metadata",
    pytest.param(
        "configured",
        marks=pytest.mark.skipif(
            not os.environ.get("OMNIGENT_TEST_DB_URI"), reason="needs a configured database"
        ),
    ),
]

_COLUMNS: dict[str, list[tuple[str, str, bool]]] = {
    "discussions": [
        ("workspace_id", "BIGINT", False),
        ("id", "BINARY(16)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("owner_id", "VARCHAR(128)", True),
        ("question", "VARBINARY(8192)", False),
        ("settings_payload", "VARBINARY(2048)", False),
        ("status", "SMALLINT", False),
        ("round", "INTEGER", False),
        ("max_rounds", "INTEGER", False),
        ("clock_checkpoint_s", "INTEGER", False),
        ("clock_elapsed_ms", "BIGINT", False),
        ("last_clock_tick_ms", "BIGINT", True),
        ("max_time_s", "INTEGER", False),
        ("extensions_payload", "VARBINARY(2048)", False),
        ("hit_limits_mask", "SMALLINT", False),
        ("deferred_transition", "SMALLINT", False),
        ("pending_owes_payload", "VARBINARY(2048)", False),
        ("decision_version", "INTEGER", False),
        ("decision_payload", "VARBINARY(8192)", False),
        ("consecutive_skipped_syntheses", "SMALLINT", False),
        ("consecutive_no_change", "SMALLINT", False),
        ("open_ask_id", "BINARY(16)", True),
        ("summary_payload", "VARBINARY(8192)", True),
        ("auto_assembled", "BOOL", False),
        ("stop_reason", "VARCHAR(64)", True),
        ("lease_owner", "VARCHAR(128)", True),
        ("lease_generation", "BIGINT", False),
        ("lease_until", "BIGINT", True),
        ("delete_fenced_at", "BIGINT", True),
        ("created_at", "BIGINT", False),
        ("updated_at", "BIGINT", False),
        ("adjourned_at", "BIGINT", True),
    ],
    "discussion_seats": [
        ("workspace_id", "BIGINT", False),
        ("discussion_id", "BINARY(16)", False),
        ("letter", "VARCHAR(8)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("session_id", "BINARY(16)", True),
        ("role", "SMALLINT", False),
        ("origin", "SMALLINT", False),
        ("state", "SMALLINT", False),
        ("owes_round", "BOOL", False),
        ("owes_reason", "VARCHAR(256)", True),
        ("active_wake_id", "BINARY(16)", True),
        ("text_only", "BOOL", False),
        ("focus_required", "BOOL", False),
        ("created_at", "BIGINT", False),
        ("updated_at", "BIGINT", False),
    ],
    "discussion_wakes": [
        ("workspace_id", "BIGINT", False),
        ("wake_id", "BINARY(16)", False),
        ("discussion_id", "BINARY(16)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("seat_letter", "VARCHAR(8)", False),
        ("session_id", "BINARY(16)", False),
        ("round", "INTEGER", False),
        ("turn_phase", "SMALLINT", False),
        ("turn_token", "BINARY(16)", False),
        ("capability_generation", "BIGINT", False),
        ("input_id", "VARCHAR(128)", False),
        ("attempt_no", "SMALLINT", False),
        ("runner_id", "VARCHAR(128)", True),
        ("response_id", "VARCHAR(128)", True),
        ("turn_id", "VARCHAR(128)", True),
        ("text_only", "BOOL", False),
        ("state", "SMALLINT", False),
        ("deadline_at", "BIGINT", False),
        ("created_at", "BIGINT", False),
        ("updated_at", "BIGINT", False),
    ],
    "discussion_contributions": [
        ("workspace_id", "BIGINT", False),
        ("id", "BINARY(16)", False),
        ("discussion_id", "BINARY(16)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("seat_letter", "VARCHAR(8)", False),
        ("round", "INTEGER", False),
        ("wake_id", "BINARY(16)", False),
        ("turn_token", "BINARY(16)", False),
        ("stance", "SMALLINT", False),
        ("text_payload", "VARBINARY(8192)", False),
        ("text_artifact_key", "VARCHAR(256)", True),
        ("artifact_state", "SMALLINT", False),
        ("cites_payload", "VARBINARY(2048)", False),
        ("ops_payload", "VARBINARY(4096)", False),
        ("tool_call_refs_payload", "VARBINARY(2048)", False),
        ("created_at", "BIGINT", False),
    ],
    "discussion_evidence": [
        ("workspace_id", "BIGINT", False),
        ("discussion_id", "BINARY(16)", False),
        ("ev_num", "INTEGER", False),
        ("starting_session_id", "BINARY(16)", False),
        ("source_session_id", "BINARY(16)", False),
        ("kind", "VARCHAR(32)", False),
        ("title", "VARBINARY(256)", False),
        ("excerpt", "VARBINARY(2400)", False),
        ("full_artifact_key", "VARCHAR(256)", False),
        ("artifact_state", "SMALLINT", False),
        ("full_byte_len", "INTEGER", False),
        ("redacted", "BOOL", False),
        ("source", "VARBINARY(128)", False),
        ("host", "VARBINARY(128)", False),
        ("by_seat", "VARCHAR(8)", False),
        ("round", "INTEGER", False),
        ("source_item_id", "VARCHAR(128)", False),
        ("source_response_id", "VARCHAR(128)", False),
        ("created_at", "BIGINT", False),
    ],
    "discussion_asks": [
        ("workspace_id", "BIGINT", False),
        ("discussion_id", "BINARY(16)", False),
        ("ask_id", "BINARY(16)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("hit_limits_mask", "SMALLINT", False),
        ("status", "SMALLINT", False),
        ("card_elicitation_id", "VARCHAR(128)", True),
        ("card_expires_at", "BIGINT", True),
        ("answer_choice", "VARCHAR(64)", True),
        ("answer_rounds", "INTEGER", True),
        ("answer_minutes", "INTEGER", True),
        ("answered_at", "BIGINT", True),
        ("created_at", "BIGINT", False),
    ],
    "discussion_held_inputs": [
        ("workspace_id", "BIGINT", False),
        ("session_id", "BINARY(16)", False),
        ("seq", "BIGINT", False),
        ("input_id", "VARCHAR(128)", False),
        ("discussion_id", "BINARY(16)", False),
        ("producer_kind", "SMALLINT", False),
        ("acting_user_id", "VARCHAR(128)", True),
        ("event_type", "VARCHAR(64)", False),
        ("inline_payload", "VARBINARY(4096)", True),
        ("payload_artifact_key", "VARCHAR(256)", True),
        ("artifact_state", "SMALLINT", False),
        ("producer_context", "VARBINARY(2048)", False),
        ("cancel_generation", "BIGINT", True),
        ("replay_state", "SMALLINT", False),
        ("replay_attempt_id", "BINARY(16)", True),
        ("created_at", "BIGINT", False),
        ("settled_at", "BIGINT", True),
    ],
    "discussion_release_obligations": [
        ("workspace_id", "BIGINT", False),
        ("session_id", "BINARY(16)", False),
        ("discussion_id", "BINARY(16)", False),
        ("focus_state", "SMALLINT", False),
        ("fence_generation", "BIGINT", False),
        ("join_watermark_seq", "BIGINT", False),
        ("drain_cursor_seq", "BIGINT", False),
        ("label_sync_needed", "BOOL", False),
        ("lease_owner", "VARCHAR(128)", True),
        ("lease_until", "BIGINT", True),
        ("updated_at", "BIGINT", False),
    ],
    "discussion_active_starters": [
        ("workspace_id", "BIGINT", False),
        ("starting_session_id", "BINARY(16)", False),
        ("discussion_id", "BINARY(16)", False),
        ("created_at", "BIGINT", False),
    ],
    "discussion_active_seats": [
        ("workspace_id", "BIGINT", False),
        ("session_id", "BINARY(16)", False),
        ("discussion_id", "BINARY(16)", False),
        ("created_at", "BIGINT", False),
    ],
    "discussion_late_submissions": [
        ("workspace_id", "BIGINT", False),
        ("discussion_id", "BINARY(16)", False),
        ("id", "BINARY(16)", False),
        ("starting_session_id", "BINARY(16)", False),
        ("seat_letter", "VARCHAR(8)", False),
        ("wake_id", "BINARY(16)", True),
        ("tool_name", "VARCHAR(64)", False),
        ("reason", "VARCHAR(128)", False),
        ("payload", "VARBINARY(1024)", False),
        ("created_at", "BIGINT", False),
    ],
}

_PRIMARY_KEYS = {
    "discussions": ["workspace_id", "id"],
    "discussion_seats": ["workspace_id", "discussion_id", "letter"],
    "discussion_wakes": ["workspace_id", "wake_id"],
    "discussion_contributions": ["workspace_id", "id"],
    "discussion_evidence": ["workspace_id", "discussion_id", "ev_num"],
    "discussion_asks": ["workspace_id", "discussion_id", "ask_id"],
    "discussion_held_inputs": ["workspace_id", "session_id", "seq"],
    "discussion_release_obligations": ["workspace_id", "session_id"],
    "discussion_active_starters": ["workspace_id", "starting_session_id"],
    "discussion_active_seats": ["workspace_id", "session_id"],
    "discussion_late_submissions": ["workspace_id", "discussion_id", "id"],
}

_INDEXES: dict[str, dict[str, list[str]]] = {
    "discussions": {
        "ix_discussions_starter_created": [
            "workspace_id",
            "starting_session_id",
            "created_at",
            "id",
        ],
        "ix_discussions_sweep": ["status", "workspace_id", "id"],
    },
    "discussion_seats": {
        "ix_discussion_seats_starter": [
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "letter",
        ],
        "ix_discussion_seats_session": ["workspace_id", "session_id", "discussion_id", "letter"],
    },
    "discussion_wakes": {
        "ix_discussion_wakes_discussion": [
            "workspace_id",
            "discussion_id",
            "created_at",
            "wake_id",
        ],
        "ix_discussion_wakes_session_state": ["workspace_id", "session_id", "state", "wake_id"],
        "ix_discussion_wakes_starter": ["workspace_id", "starting_session_id", "wake_id"],
    },
    "discussion_contributions": {
        "ix_discussion_contributions_list": ["workspace_id", "discussion_id", "created_at", "id"],
        "ix_discussion_contributions_starter": ["workspace_id", "starting_session_id", "id"],
    },
    "discussion_evidence": {
        "ix_discussion_evidence_starter": [
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "ev_num",
        ],
        "ix_discussion_evidence_artifact_state": [
            "workspace_id",
            "artifact_state",
            "discussion_id",
            "ev_num",
        ],
    },
    "discussion_asks": {
        "ix_discussion_asks_starter": [
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "ask_id",
        ],
        "ix_discussion_asks_list": ["workspace_id", "discussion_id", "created_at", "ask_id"],
    },
    "discussion_held_inputs": {
        "ix_discussion_held_inputs_purge": [
            "workspace_id",
            "replay_state",
            "settled_at",
            "session_id",
            "seq",
        ],
    },
    "discussion_release_obligations": {
        "ix_discussion_release_obligations_sweep": ["focus_state", "workspace_id", "session_id"],
        "ix_discussion_release_obligations_discussion": [
            "workspace_id",
            "discussion_id",
            "session_id",
        ],
    },
    "discussion_active_starters": {},
    "discussion_active_seats": {
        "ix_discussion_active_seats_discussion": ["workspace_id", "discussion_id", "session_id"],
    },
    "discussion_late_submissions": {
        "ix_discussion_late_submissions_list": [
            "workspace_id",
            "discussion_id",
            "created_at",
            "id",
        ],
        "ix_discussion_late_submissions_starter": [
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "id",
        ],
    },
}

_UNIQUE_INDEX_COLS: dict[str, set[tuple[str, ...]]] = {
    "discussion_wakes": {("workspace_id", "input_id")},
    "discussion_contributions": {("workspace_id", "wake_id")},
    "discussion_held_inputs": {("workspace_id", "session_id", "input_id")},
}


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or the 11 tables built directly from ORM metadata."""
    if request.param == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        for model in _MODELS:
            model.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("table", list(_COLUMNS))
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_discussion_columns_keys_and_indexes(db_engine: Engine, table: str) -> None:
    """Every discussion table has zero SQL defaults, owner-first PK, exact indexes, and no FKs."""
    inspector = sa.inspect(db_engine)
    columns = inspector.get_columns(table)
    assert [(col["name"], col["nullable"]) for col in columns] == [
        (name, nullable) for name, _, nullable in _COLUMNS[table]
    ]
    assert all(col["default"] is None for col in columns)
    assert inspector.get_pk_constraint(table)["constrained_columns"] == _PRIMARY_KEYS[table]
    assert inspector.get_foreign_keys(table) == []

    all_indexes = inspector.get_indexes(table)
    non_unique = {idx["name"]: idx["column_names"] for idx in all_indexes if not idx.get("unique")}
    assert non_unique == _INDEXES[table]

    unique_from_indexes = {tuple(idx["column_names"]) for idx in all_indexes if idx.get("unique")}
    unique_from_constraints = {
        tuple(uc["column_names"]) for uc in inspector.get_unique_constraints(table)
    }
    assert unique_from_indexes | unique_from_constraints == _UNIQUE_INDEX_COLS.get(table, set())


@pytest.mark.parametrize("model", _MODELS, ids=lambda model: model.__tablename__)
def test_discussion_mysql_column_types(model: Any) -> None:
    """On MySQL, UUIDs are BINARY(16) and binaries are bounded VARBINARY(n) <= 16,383 bytes."""
    dialect = mysql.dialect()
    table = model.__table__
    assert [
        (col.name, col.type.compile(dialect=dialect), col.nullable) for col in table.columns
    ] == _COLUMNS[table.name]


def test_discussion_tables_registered_on_metadata_and_archive_registry() -> None:
    """All 11 tables live on OmnigentBase.metadata and classify in session_archive_tables."""
    expected = set(_COLUMNS)
    assert expected <= set(OmnigentBase.metadata.tables)
    all_tables = set(all_base_tables())
    assert expected <= all_tables
    assert all_tables == set(SESSION_TABLES) | set(NOT_SESSION_SCOPED)
    for name in expected - {"discussion_held_inputs", "discussion_release_obligations"}:
        assert SESSION_TABLES[name].base == "omnigent"
        assert SESSION_TABLES[name].disposition == "owned"
    for name in ("discussion_held_inputs", "discussion_release_obligations"):
        assert SESSION_TABLES[name].base == "omnigent"
        assert SESSION_TABLES[name].disposition == "stays"


def test_discussion_bounded_binary_enforced(tmp_path: Path) -> None:
    """Oversize inline payloads are rejected cleanly before hitting SQLite or MySQL."""
    engine = get_or_create_engine(f"sqlite:///{tmp_path / 'bounds.db'}")
    try:
        with pytest.raises(StatementError):
            with engine.begin() as conn:
                conn.execute(
                    sa.insert(SqlDiscussionHeldInput).values(
                        workspace_id=0,
                        session_id="11" * 16,
                        seq=1,
                        input_id="in_over",
                        discussion_id="22" * 16,
                        producer_kind=1,
                        acting_user_id="user_a",
                        event_type="message",
                        inline_payload=b"x" * 4097,
                        payload_artifact_key=None,
                        artifact_state=0,
                        producer_context=b"{}",
                        cancel_generation=None,
                        replay_state=1,
                        replay_attempt_id=None,
                        created_at=100,
                        settled_at=None,
                    )
                )
    finally:
        engine.dispose()
        clear_engine_cache()


def test_discussion_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Downgrade cleanly drops empty discussion tables and refuses while focus is unreleased."""
    uri = f"sqlite:///{tmp_path / 'downgrade.db'}"
    engine = sa.create_engine(uri)
    config = _build_alembic_config(uri)
    try:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _PREVIOUS)
            command.upgrade(config, _REVISION)
        assert set(_COLUMNS) <= set(sa.inspect(engine).get_table_names())

        # Unreleased focus obligation blocks schema downgrade.
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlDiscussionReleaseObligation).values(
                    workspace_id=0,
                    session_id="aa" * 16,
                    discussion_id="bb" * 16,
                    focus_state=1,
                    fence_generation=1,
                    join_watermark_seq=0,
                    drain_cursor_seq=0,
                    label_sync_needed=True,
                    lease_owner=None,
                    lease_until=None,
                    updated_at=100,
                )
            )
        with pytest.raises(RuntimeError, match="release obligations"):
            with engine.begin() as conn:
                config.attributes["connection"] = conn
                command.downgrade(config, _PREVIOUS)

        # Downgrade must refuse even OPEN (3) obligation rows and held inputs (R2-11).
        with engine.begin() as conn:
            conn.execute(
                sa.update(SqlDiscussionReleaseObligation)
                .where(SqlDiscussionReleaseObligation.session_id == "aa" * 16)
                .values(focus_state=3)
            )
        with pytest.raises(RuntimeError, match="release obligations"):
            with engine.begin() as conn:
                config.attributes["connection"] = conn
                command.downgrade(config, _PREVIOUS)

        # Clear obligations, but a remaining held_inputs row must also block downgrade.
        with engine.begin() as conn:
            conn.execute(sa.delete(SqlDiscussionReleaseObligation))
            conn.execute(
                sa.insert(SqlDiscussionHeldInput).values(
                    workspace_id=0,
                    session_id="aa" * 16,
                    seq=1,
                    input_id="in1",
                    discussion_id="bb" * 16,
                    producer_kind=1,
                    acting_user_id="alice",
                    event_type="message",
                    inline_payload=b"{}",
                    payload_artifact_key=None,
                    artifact_state=0,
                    producer_context=b"{}",
                    cancel_generation=None,
                    replay_state=3,
                    replay_attempt_id=None,
                    created_at=100,
                    settled_at=100,
                )
            )
        with pytest.raises(RuntimeError, match="held inputs"):
            with engine.begin() as conn:
                config.attributes["connection"] = conn
                command.downgrade(config, _PREVIOUS)

        # Populated discussions rows must also block downgrade when held_inputs are clear.
        with engine.begin() as conn:
            conn.execute(sa.delete(SqlDiscussionHeldInput))
            conn.execute(
                sa.insert(SqlDiscussion).values(
                    workspace_id=0,
                    id="bb" * 16,
                    starting_session_id="aa" * 16,
                    owner_id="alice",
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
                    adjourned_at=100,
                )
            )
        with pytest.raises(RuntimeError, match="discussions"):
            with engine.begin() as conn:
                config.attributes["connection"] = conn
                command.downgrade(config, _PREVIOUS)

        # Once obligations, held_inputs, and discussions rows are purged, downgrade succeeds.
        with engine.begin() as conn:
            conn.execute(sa.delete(SqlDiscussion).where(SqlDiscussion.id == "bb" * 16))
            config.attributes["connection"] = conn
            command.downgrade(config, _PREVIOUS)
        assert not (set(_COLUMNS) & set(sa.inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_discussion_unique_guard_tables(tmp_path: Path) -> None:
    """Guard tables prevent duplicate active starters or seats within one workspace."""
    engine = get_or_create_engine(f"sqlite:///{tmp_path / 'guards.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlDiscussionActiveStarter).values(
                    workspace_id=0,
                    starting_session_id="aa" * 16,
                    discussion_id="bb" * 16,
                    created_at=100,
                )
            )
            conn.execute(
                sa.insert(SqlDiscussionActiveSeat).values(
                    workspace_id=0,
                    session_id="cc" * 16,
                    discussion_id="bb" * 16,
                    created_at=100,
                )
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    sa.insert(SqlDiscussionActiveStarter).values(
                        workspace_id=0,
                        starting_session_id="aa" * 16,
                        discussion_id="dd" * 16,
                        created_at=101,
                    )
                )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    sa.insert(SqlDiscussionActiveSeat).values(
                        workspace_id=0,
                        session_id="cc" * 16,
                        discussion_id="dd" * 16,
                        created_at=101,
                    )
                )
    finally:
        engine.dispose()
        clear_engine_cache()
