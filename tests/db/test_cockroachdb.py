"""Live CockroachDB compatibility checks selected by OMNIGENT_TEST_DB_URI."""

from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from packaging.version import Version
from sqlalchemy import Engine, inspect, text

from omnigent.db.cockroachdb import (
    _CRDB_BOOTSTRAP_MARKER_TABLE,
    _CRDB_BOOTSTRAP_MARKER_TOKEN,
    _crdb_revision_is_supported,
    _crdb_server_version,
    _prepare_crdb_schema_transaction,
)
from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_heads,
    _get_current_db_revision,
    _get_head_db_revision,
    _initialize_or_verify_schema,
    get_or_create_engine,
    is_cockroachdb,
)


@pytest.mark.parametrize(
    ("branches", "supported"),
    [
        (("086cb9e32408", "8e1a06fad781"), True),
        (("8a4f1e9c2b07", "8e1a06fad781"), False),
    ],
)
def test_cockroachdb_requires_every_branch_above_its_baseline(
    branches: tuple[str, ...], supported: bool
) -> None:
    uri = "sqlite://"
    assert _crdb_revision_is_supported(uri, branches, _get_head_db_revision(uri)) is supported


def _crdb_engine(db_uri: str) -> Engine:
    engine = get_or_create_engine(db_uri)
    if not is_cockroachdb(engine.dialect.name):
        pytest.skip("requires OMNIGENT_TEST_DB_URI pointing to CockroachDB")
    return engine


def test_cockroachdb_bootstrap_is_at_head(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    assert _get_current_db_revision(engine) == _get_head_db_revision(db_uri)
    assert "ix_usage_events_domain_sequence" in {
        index["name"] for index in inspect(engine).get_indexes("usage_events")
    }


def test_cockroachdb_server_matches_matrix_version(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    expected = os.environ.get("OMNIGENT_TEST_CRDB_VERSION")
    if not expected:
        pytest.skip("requires OMNIGENT_TEST_CRDB_VERSION from the compatibility matrix")
    assert _crdb_server_version(engine) == Version(expected)


def test_cockroachdb_uses_read_committed(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    with engine.connect() as connection:
        isolation = connection.execute(text("SHOW transaction_isolation")).scalar_one()
    assert str(isolation).lower() == "read committed"


def test_cockroachdb_search_indexes_exist(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    expected = {"ix_conversations_title_trgm"}
    found: set[str] = set()
    with engine.connect() as connection:
        for table in ("conversation_items", "conversations"):
            found.update(
                str(row["index_name"])
                for row in connection.execute(text(f"SHOW INDEXES FROM {table}")).mappings()
            )
    assert expected <= found
    assert "ix_conversation_items_search_text_trgm" not in found


def _expected_heads_after_downgrade(script: ScriptDirectory, head: str, target: str) -> set[str]:
    heads = {head}
    for rev in script.iterate_revisions(head, target):
        heads.discard(rev.revision)
        downs = rev.down_revision
        if isinstance(downs, str):
            heads.add(downs)
        elif downs:
            heads.update(downs)
    minimal = set(heads)
    for branch in heads:
        ancestors = {rev.revision for rev in script.iterate_revisions(branch, "base")} - {branch}
        minimal -= ancestors
    return minimal


def test_cockroachdb_upgrades_from_supported_baseline(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    version = _crdb_server_version(engine)
    head = _get_head_db_revision(db_uri)
    # The first custom join after the CRDB baseline retains both schema lineages.
    baseline = "a11c20260912"
    if head == baseline:
        pytest.skip("requires a migration after the CRDB baseline")

    config = _build_alembic_config(db_uri)
    script = ScriptDirectory.from_config(config)
    try:
        with engine.connect() as connection:
            _prepare_crdb_schema_transaction(connection, version)
            config.attributes["connection"] = connection
            command.downgrade(config, baseline)
            connection.commit()

        # Upstream's lineage stays at its own head, which the current head joins.
        assert set(_get_current_db_heads(engine)) == _expected_heads_after_downgrade(
            script, head, baseline
        )
        _initialize_or_verify_schema(engine, db_uri)
        assert _get_current_db_revision(engine) == head

        with engine.connect() as connection:
            _prepare_crdb_schema_transaction(connection, version)
            config.attributes["connection"] = connection
            command.downgrade(config, "086cb9e32408")
            connection.commit()
        assert _get_current_db_revision(engine) == tuple(
            sorted(_expected_heads_after_downgrade(script, head, "086cb9e32408"))
        )
        _initialize_or_verify_schema(engine, db_uri)
        assert _get_current_db_revision(engine) == head
    finally:
        if _get_current_db_revision(engine) != head:
            with engine.connect() as connection:
                _prepare_crdb_schema_transaction(connection, version)
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
                connection.commit()


def test_cockroachdb_resumes_empty_revision_and_repairs_indexes(db_uri: str) -> None:
    engine = _crdb_engine(db_uri)
    version = _crdb_server_version(engine)
    head = _get_head_db_revision(db_uri)
    index_name = "ix_agents_created_at"
    with engine.connect() as connection:
        _prepare_crdb_schema_transaction(connection, version)
        connection.execute(
            text(
                f"CREATE TABLE {_CRDB_BOOTSTRAP_MARKER_TABLE} "
                "(token STRING PRIMARY KEY, target_revision STRING NOT NULL)"
            )
        )
        connection.commit()
        _prepare_crdb_schema_transaction(connection, version)
        connection.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
        connection.commit()
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {_CRDB_BOOTSTRAP_MARKER_TABLE} "
                "(token, target_revision) VALUES (:token, :target_revision)"
            ),
            {"token": _CRDB_BOOTSTRAP_MARKER_TOKEN, "target_revision": head},
        )
        connection.execute(text("DELETE FROM alembic_version"))

    _initialize_or_verify_schema(engine, db_uri)

    with engine.connect() as connection:
        found = {
            str(row["index_name"])
            for row in connection.execute(text("SHOW INDEXES FROM agents")).mappings()
        }
    assert _get_current_db_revision(engine) == head
    assert _CRDB_BOOTSTRAP_MARKER_TABLE not in inspect(engine).get_table_names()
    assert index_name in found


def test_account_generation_backfill_resumes_after_schema_commit(db_uri) -> None:
    from sqlalchemy import event

    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.device_grant_store import DeviceGrantStore

    engine = _crdb_engine(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("migration-user", "existing-password-hash")
    grants = DeviceGrantStore(db_uri)
    grants.create_redeemed_grant(
        "migration-grant",
        user_id="migration-user",
        client_id="cli",
        refresh_token_hash="existing-refresh-hash",
        created_at=100,
    )
    config = _build_alembic_config(db_uri)
    with engine.connect() as connection:
        _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        command.downgrade(config, "hh1b2c3d4e5f")
        connection.commit()

    def interrupt_backfill(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE users SET account_generation"):
            raise RuntimeError("injected backfill interruption")

    event.listen(engine, "before_cursor_execute", interrupt_backfill)
    try:
        with pytest.raises(RuntimeError, match="schema migration failed"):
            _initialize_or_verify_schema(engine, db_uri)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt_backfill)
    assert set(_get_current_db_heads(engine)) == {"a13c20260920", "hh1b2c3d4e5f"}
    assert "account_generation" in {c["name"] for c in inspect(engine).get_columns("users")}

    _initialize_or_verify_schema(engine, db_uri)
    account = accounts.get_user("migration-user")
    assert account is not None and len(account.account_generation) == 32
    assert accounts.get_password_hash("migration-user") == "existing-password-hash"
    grant = grants.authorize_access("migration-grant")
    assert grant is not None and grant.account_generation == account.account_generation
    assert _get_current_db_revision(engine) == _get_head_db_revision(db_uri)


@pytest.mark.parametrize("failed_attempts", [2, 3])
def test_project_preferences_copy_retries_serialization_failures(
    db_uri: str, failed_attempts: int, capfd: pytest.CaptureFixture[str]
) -> None:
    from sqlalchemy import event

    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    engine = _crdb_engine(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("ordering-user", "existing-password-hash")
    config = _build_alembic_config(db_uri)
    with engine.connect() as connection:
        _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        command.downgrade(config, "ii1a2b3c4d5e")
        connection.commit()

    payload = b"legacy project order bytes"
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE users SET project_order = :value WHERE id = 'ordering-user'"),
            {"value": payload},
        )

    attempts = 0

    def fail_copy(conn, cursor, statement, parameters, context, executemany):
        nonlocal attempts
        if statement.startswith("INSERT INTO preferences"):
            attempts += 1
            if attempts <= failed_attempts:
                # Observed results prevent transparent server retries of a fresh transaction.
                cursor.execute("SELECT id FROM users WHERE id = 'ordering-user'")
                cursor.fetchone()
                return "SELECT crdb_internal.force_retry('10s')", ()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", fail_copy, retval=True)
    try:
        _initialize_or_verify_schema(engine, db_uri)
    finally:
        event.remove(engine, "before_cursor_execute", fail_copy)

    assert attempts == 3
    assert _get_current_db_revision(engine) == _get_head_db_revision(db_uri)
    assert "project_order" not in {c["name"] for c in inspect(engine).get_columns("users")}
    with engine.connect() as connection:
        saved = connection.execute(
            text(
                "SELECT value FROM preferences "
                "WHERE user_id = 'ordering-user' AND key = 'project_order'"
            )
        ).scalar_one_or_none()
    assert saved == (payload if failed_attempts == 2 else None)
    warning = "Could not migrate project order preferences after 3 attempts"
    assert (warning in capfd.readouterr().err) == (failed_attempts == 3)
