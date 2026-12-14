"""Migration tests for the attention schedule hub tables (a83c20261206)."""

from __future__ import annotations

import time
import uuid

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from tests.db.test_migration_usage_hours import _alembic_command

_REVISION = "a83c20261206"
_PREVIOUS = "a82c20261206"


def _migration_engine(engine: sa.Engine) -> sa.Engine:
    return (
        engine.execution_options(isolation_level="SERIALIZABLE")
        if engine.dialect.name == "cockroachdb"
        else engine
    )


def test_attention_hub_migration_roundtrip(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    mig_engine = _migration_engine(engine)
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"attention_reminders", "attention_deliveries"} <= tables

        assert inspector.get_pk_constraint("attention_reminders")["constrained_columns"] == [
            "workspace_id",
            "id",
        ]
        assert inspector.get_pk_constraint("attention_deliveries")["constrained_columns"] == [
            "workspace_id",
            "id",
        ]
        rem_indexes = {idx["name"] for idx in inspector.get_indexes("attention_reminders")}
        assert {
            "ix_attention_reminders_due",
            "ix_attention_reminders_target",
            "ix_attention_reminders_condition",
        } <= rem_indexes

        deliv_indexes = {
            idx["name"]: bool(idx["unique"])
            for idx in inspector.get_indexes("attention_deliveries")
        }
        assert deliv_indexes["uq_attention_deliveries_dedupe"] is True
        assert {
            "ix_attention_deliveries_claim",
            "ix_attention_deliveries_ride_along",
            "ix_attention_deliveries_caps",
        } <= set(deliv_indexes)

        _alembic_command(db_uri, mig_engine, "downgrade", _PREVIOUS)
        after_down = set(sa.inspect(engine).get_table_names())
        assert "attention_reminders" not in after_down
        assert "attention_deliveries" not in after_down
        assert "task_board_attention" in after_down

        _alembic_command(db_uri, mig_engine, "upgrade", "head")
        after_up = set(sa.inspect(engine).get_table_names())
        assert {"attention_reminders", "attention_deliveries"} <= after_up
    finally:
        _alembic_command(db_uri, mig_engine, "upgrade", "head")


def test_attention_deliveries_dedupe_index_semantics(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    table = sa.Table("attention_deliveries", sa.MetaData(), autoload_with=engine)
    now = time.time()

    def _row(owner: str, dedupe_key: str | None) -> dict[str, object]:
        return {
            "workspace_id": 0,
            "id": f"d-{uuid.uuid4().hex}",
            "owner_id": owner,
            "target": "user",
            "kind": "reminder",
            "reminder_id": None,
            "ref": None,
            "dedupe_key": dedupe_key,
            "text": "check status",
            "due_at": now,
            "window_at": now,
            "urgency": "normal",
            "mode": "wake",
            "state": "pending",
            "attempts": 0,
            "next_attempt_at": now,
            "lease_owner": None,
            "lease_token": None,
            "lease_until": None,
            "delivered_at": None,
            "batch_id": None,
            "created_actor": "system",
            "created_at": now,
            "updated_at": now,
        }

    with engine.begin() as conn:
        # Multiple NULL dedupe keys are allowed for the same owner.
        conn.execute(table.insert(), _row("alice", None))
        conn.execute(table.insert(), _row("alice", None))
        # Non-null dedupe key is scoped per owner.
        conn.execute(table.insert(), _row("alice", "reminder:r1:100"))
        conn.execute(table.insert(), _row("bob", "reminder:r1:100"))

    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(table.insert(), _row("alice", "reminder:r1:100"))


def test_attention_hub_lineage_single_head(db_uri: str) -> None:
    script = ScriptDirectory.from_config(_build_alembic_config(db_uri))
    heads = script.get_heads()
    assert len(heads) == 1
    rev = script.get_revision(_REVISION)
    assert rev is not None
    assert rev.down_revision == _PREVIOUS


def test_attention_hub_upgrade_repairs_missing_inbox_system_owners(db_uri: str) -> None:
    from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
    from tests.db.test_migration_usage_hours import _alembic_command

    engine = get_or_create_engine(db_uri)
    migration_engine = _migration_engine(engine)
    try:
        # Simulate a database stamped at a82c20261206 before inbox_system_owners was added there.
        _alembic_command(db_uri, migration_engine, "downgrade", _PREVIOUS)
        with migration_engine.begin() as conn:
            if sa.inspect(conn).has_table("inbox_system_owners"):
                conn.execute(sa.text("DROP TABLE inbox_system_owners"))
        assert not sa.inspect(engine).has_table("inbox_system_owners")

        _alembic_command(db_uri, migration_engine, "upgrade", _REVISION)
        assert sa.inspect(engine).has_table("inbox_system_owners")

        store = SqlAlchemyInboxItemStore(db_uri)
        notice = store.create_system(
            "alice",
            title="Repaired owner lock",
            body_md="System notice after a83 repair",
            dedupe_key="repair-check",
        )
        assert notice.origin == "system"
    finally:
        # Leave the shared worker database at head, without the notice this test created.
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
        with migration_engine.begin() as conn:
            if sa.inspect(conn).has_table("inbox_items"):
                conn.execute(
                    sa.text(
                        "DELETE FROM inbox_items WHERE workspace_id = 0 "
                        "AND user_id = 'alice' AND dedupe_key = 'repair-check'"
                    )
                )
            if sa.inspect(conn).has_table("inbox_system_owners"):
                conn.execute(
                    sa.text(
                        "DELETE FROM inbox_system_owners "
                        "WHERE workspace_id = 0 AND user_id = 'alice'"
                    )
                )
