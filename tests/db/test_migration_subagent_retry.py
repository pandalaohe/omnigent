"""Additive retry schema preserves existing data and refuses receipt destruction."""

import importlib
import io
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.subagent_retry import SqlRetryControl, SqlRetryInput
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.subagent_retry import InputExecutionClaim
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.subagent_retry_store.sqlalchemy_store import SqlAlchemySubagentRetryStore
from tests.db.test_migration_usage_hours import _alembic_command

# Tables the revision creates; only the first two survive at head (a85c20261207).
_CREATED_TABLES = {
    "subagent_retry_owners",
    "subagent_retry_controls",
    "subagent_retry_chains",
    "subagent_retry_terminals",
    "subagent_retry_inputs",
    "subagent_retry_finals",
}
_MODELS = (SqlRetryControl, SqlRetryInput)
_MIGRATION = "omnigent.db.migrations.versions.a51c20261029_add_subagent_retry_journal"


def test_upgrade_is_additive_and_matches_registered_metadata(db_uri):
    engine = get_or_create_engine(db_uri)
    try:
        _alembic_command(db_uri, engine, "downgrade", "f3c914a721ab")
        before = set(sa.inspect(engine).get_table_names())
        users = sa.Table("users", sa.MetaData(), autoload_with=engine)
        with engine.begin() as connection:
            connection.execute(
                users.insert().values(workspace_id=0, id="preserved", is_admin=False)
            )
        _alembic_command(db_uri, engine, "upgrade", "a51c20261029")
        _alembic_command(db_uri, engine, "upgrade", "a51c20261029")
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) - before == _CREATED_TABLES
        for model in _MODELS:
            assert next(iter(model.__table__.primary_key.columns.keys())) == "workspace_id"
            assert {
                column["name"] for column in inspector.get_columns(model.__tablename__)
            } == set(model.__table__.c.keys())
        for table in _CREATED_TABLES:
            assert not inspector.get_foreign_keys(table)
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.select(users.c.id).where(users.c.id == "preserved"))
                == "preserved"
            )
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")


@pytest.mark.parametrize("model", _MODELS)
def test_downgrade_refuses_any_retained_journal_table(db_uri, model):
    engine = get_or_create_engine(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    assert conversations.set_runner_id(child.id, "receiver")
    store = SqlAlchemySubagentRetryStore(db_uri)
    claim = InputExecutionClaim(input_id=uuid4().hex, turn_id="failed-turn")
    assert store.admit_execution(child.id, claim, runner_id="receiver").accepted
    # Leave one real receipt family populated to exercise every guard branch.
    with engine.begin() as connection:
        for other in _MODELS:
            if other is not model:
                connection.execute(other.__table__.delete())
        count = connection.scalar(sa.select(sa.func.count()).select_from(model))
        assert count > 0
    try:
        with pytest.raises(RuntimeError, match="retain its additive schema"):
            _alembic_command(db_uri, engine, "downgrade", "f3c914a721ab")
        assert {entry.__tablename__ for entry in _MODELS} <= set(
            sa.inspect(engine).get_table_names()
        )
        with engine.connect() as connection:
            assert connection.scalar(sa.select(sa.func.count()).select_from(model)) == count
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
    # Back at head, the refused downgrade left no revision's DDL behind.
    columns = sa.inspect(engine).get_columns("omnigent_conversation_metadata")
    assert "session_todos" not in {column["name"] for column in columns}


@pytest.mark.parametrize("backend", ["sqlite", "postgresql", "mysql", "cockroachdb"])
def test_migration_upgrade_compiles_for_supported_backends(backend):
    if backend == "cockroachdb":
        pytest.importorskip(
            "sqlalchemy_cockroachdb", reason="Optional dialect is installed in the release DB lane"
        )
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name=backend, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        importlib.import_module(_MIGRATION).upgrade()
    sql = output.getvalue()
    assert sql.count("CREATE TABLE") == len(_CREATED_TABLES)
    assert "UNIQUE (workspace_id, child_id, root_turn_id)" in sql
    assert "UNIQUE (workspace_id, chain_id, kind, attempt)" in sql
    assert "DROP " not in sql and "ALTER TABLE" not in sql
    assert "FOREIGN KEY" not in sql
    if backend == "mysql":
        assert "BINARY(16)" in sql and "BLOB" not in sql
