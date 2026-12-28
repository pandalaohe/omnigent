"""Peer reply provenance migration leaves historical delivery unconfirmed."""

from __future__ import annotations

import contextlib
import io
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import CompressedText, Uuid16
from omnigent.db.migrations.versions import c11a20261224_peer_reply_origin as origin
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "c10a20261216"
_MIGRATION = "c11a20261224"


def _run(uri: str, engine: sa.Engine, action: str, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        getattr(command, action)(config, revision)


def test_peer_reply_origin_migration_is_in_history() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    assert _MIGRATION in {revision.revision for revision in script.walk_revisions()}
    assert script.get_revision(_MIGRATION).down_revision == _PREVIOUS


@pytest.fixture
def migrated(tmp_path: Path) -> Iterator[tuple[str, sa.Engine]]:
    uri = f"sqlite:///{tmp_path / 'recovery.db'}"
    engine = sa.create_engine(uri)
    try:
        _run(uri, engine, "upgrade", _MIGRATION)
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO session_peer_messages "
                    "(workspace_id, id, sender_session_id, receiver_session_id, ref, text, "
                    "state, created_at, expires_at, in_reply_to, accepted_at) "
                    "VALUES (0, :id, :sender, :receiver, 'topic', 'kept', "
                    "'delivered', 1, 100, :original, 42)"
                ),
                {
                    "id": b"a" * 16,
                    "sender": b"b" * 16,
                    "receiver": b"c" * 16,
                    "original": b"d" * 16,
                },
            )
        yield uri, engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("missing", [None, "in_reply_to", "accepted_at"])
def test_rewind_with_retained_schema_recovers_each_column(migrated, missing) -> None:
    uri, engine = migrated
    with engine.begin() as conn:
        if missing:
            operations = Operations(MigrationContext.configure(conn))
            with operations.batch_alter_table("session_peer_messages") as batch:
                batch.drop_column(missing)
    for _ in range(2):
        _run(uri, engine, "stamp", _PREVIOUS)
        _run(uri, engine, "upgrade", _MIGRATION)
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
                == _MIGRATION
            )
            assert conn.exec_driver_sql(
                "SELECT text, in_reply_to, accepted_at FROM session_peer_messages"
            ).one() == (
                "kept",
                None if missing == "in_reply_to" else b"d" * 16,
                None if missing == "accepted_at" else 42,
            )


@pytest.mark.parametrize("column", ["in_reply_to", "accepted_at"])
def test_incompatible_retained_column_refuses_before_repair(migrated, column) -> None:
    uri, engine = migrated
    _run(uri, engine, "downgrade", _PREVIOUS)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE session_peer_messages ADD COLUMN {column} TEXT")
        conn.exec_driver_sql(f"UPDATE session_peer_messages SET {column} = 'preserve'")
    with pytest.raises(RuntimeError, match=column):
        _run(uri, engine, "upgrade", _MIGRATION)
    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == _PREVIOUS
        )
        assert (
            conn.exec_driver_sql(f"SELECT {column} FROM session_peer_messages").scalar_one()
            == "preserve"
        )
        names = {item["name"] for item in sa.inspect(conn).get_columns("session_peer_messages")}
        assert names & {"in_reply_to", "accepted_at"} == {column}


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("a96c20261212", "Scheduled run notices are pending"),
        ("a9bc20261215", "handbacks contain data"),
    ],
)
def test_deep_refusal_precedes_peer_ddl(migrated, target, reason) -> None:
    uri, engine = migrated
    with engine.begin() as conn:
        if target == "a9bc20261215":
            conn.exec_driver_sql(
                "INSERT INTO check_handback_defaults "
                "(workspace_id, project_id, source, arrangement) "
                "VALUES (0, zeroblob(16), 'test', '{}')"
            )
        else:
            conn.exec_driver_sql(
                "INSERT INTO scheduled_run_lead_notices "
                "(workspace_id, run_id, scheduled_task_id, conversation_id, task_name, "
                "status, queued_at, attempt_after) "
                "VALUES (0, zeroblob(16), zeroblob(16), zeroblob(16), 'task', 1, 100, 200)"
            )
    ddl = []

    @sa.event.listens_for(engine, "before_cursor_execute")
    def capture(_conn, _cursor, statement, _params, context, _many):
        if context.isddl or statement.lstrip().upper().startswith(("ALTER ", "DROP ", "CREATE ")):
            ddl.append(statement)

    with pytest.raises(RuntimeError, match=reason):
        _run(uri, engine, "downgrade", target)
    assert ddl == []
    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == _MIGRATION
        )
        assert conn.exec_driver_sql(
            "SELECT in_reply_to, accepted_at FROM session_peer_messages"
        ).one() == (b"d" * 16, 42)
    _run(uri, engine, "downgrade", _PREVIOUS)
    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT text FROM session_peer_messages").scalar_one() == "kept"
        )


@pytest.mark.parametrize("backend", ["sqlite", "postgresql", "mysql"])
def test_offline_sql_preserves_supported_operations(backend: str) -> None:
    dialect = sa.engine.URL.create(backend).get_dialect()
    _assert_offline_sql(dialect())


def _assert_offline_sql(dialect: sa.engine.Dialect) -> None:
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        origin.upgrade()
        # SQLite batch drops require online reflection of the original table.
        if dialect.name != "sqlite":
            origin.downgrade()
    sql = output.getvalue()
    for column in ("in_reply_to", "accepted_at"):
        assert f"ADD COLUMN {column}" in sql
        if dialect.name != "sqlite":
            assert f"DROP COLUMN {column}" in sql


def test_upgrade_and_downgrade_keep_legacy_links_without_inventing_acceptance(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'peer-reply-origin.db'}"
    engine = sa.create_engine(uri)
    original, reply, sender, receiver = (bytes.fromhex(value * 32) for value in "abcd")
    try:
        _run(uri, engine, "upgrade", _PREVIOUS)
        columns = {
            column["name"] for column in sa.inspect(engine).get_columns("session_peer_messages")
        }
        assert not {"in_reply_to", "accepted_at"} & columns
        with engine.begin() as conn:
            for peer, source, target, linked in (
                (original, sender, receiver, reply),
                (reply, receiver, sender, None),
            ):
                conn.execute(
                    sa.text(
                        "INSERT INTO session_peer_messages "
                        "(workspace_id, id, sender_session_id, receiver_session_id, ref, text, "
                        "state, created_at, expires_at, reply_peer_id) "
                        "VALUES (0, :id, :sender, :receiver, 'topic', 'body', "
                        "'delivered', 1, 100, :reply)"
                    ),
                    {"id": peer, "sender": source, "receiver": target, "reply": linked},
                )

        _run(uri, engine, "upgrade", _MIGRATION)
        columns_by_name = {
            column["name"]: column
            for column in sa.inspect(engine).get_columns("session_peer_messages")
        }
        for name in ("in_reply_to", "accepted_at"):
            assert columns_by_name[name]["nullable"] is True
            assert columns_by_name[name]["default"] is None
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT id, text, state, reply_peer_id, in_reply_to, accepted_at "
                    "FROM session_peer_messages"
                )
            ).all()
        assert {tuple(row) for row in rows} == {
            (original, "body", "delivered", reply, None, None),
            (reply, "body", "delivered", None, None, None),
        }

        _run(uri, engine, "downgrade", _PREVIOUS)
        columns = {
            column["name"] for column in sa.inspect(engine).get_columns("session_peer_messages")
        }
        assert not {"in_reply_to", "accepted_at"} & columns
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text("SELECT id, text, state, reply_peer_id FROM session_peer_messages")
            ).all()
        assert {tuple(row) for row in rows} == {
            (original, "body", "delivered", reply),
            (reply, "body", "delivered", None),
        }
    finally:
        engine.dispose()
        clear_engine_cache()


def _peer_base_columns() -> tuple[sa.ColumnClause[object], ...]:
    return (
        sa.column("workspace_id", sa.BigInteger()),
        sa.column("id", Uuid16()),
        sa.column("sender_session_id", Uuid16()),
        sa.column("receiver_session_id", Uuid16()),
        sa.column("correlation_id", sa.String(64)),
        sa.column("ref", sa.String(64)),
        sa.column("text", CompressedText()),
        sa.column("state", sa.String(32)),
        sa.column("reason", sa.String(64)),
        sa.column("created_at", sa.Integer()),
        sa.column("updated_at", sa.Integer()),
        sa.column("expires_at", sa.Integer()),
        sa.column("reply_peer_id", Uuid16()),
        sa.column("replied_at", sa.Integer()),
        sa.column("relay_depth", sa.Integer()),
        sa.column("not_before", sa.Integer()),
        sa.column("notice_owed_at", sa.Integer()),
        sa.column("pair_sequence", sa.BigInteger()),
    )


_PEER_TABLE_PREVIOUS = sa.table("session_peer_messages", *_peer_base_columns())
_PEER_TABLE_MIGRATION = sa.table(
    "session_peer_messages",
    *_peer_base_columns(),
    sa.column("in_reply_to", Uuid16()),
    sa.column("accepted_at", sa.Integer()),
)
_CHECK_HANDBACK_DEFAULTS = sa.table(
    "check_handback_defaults",
    sa.column("workspace_id", sa.BigInteger()),
    sa.column("project_id", Uuid16()),
    sa.column("owner_id", sa.String(128)),
    sa.column("source", sa.String(8)),
    sa.column("arrangement", sa.JSON()),
)
_SCHEDULED_RUN_LEAD_NOTICES = sa.table(
    "scheduled_run_lead_notices",
    sa.column("workspace_id", sa.BigInteger()),
    sa.column("run_id", Uuid16()),
    sa.column("scheduled_task_id", Uuid16()),
    sa.column("conversation_id", Uuid16()),
    sa.column("task_name", sa.String(256)),
    sa.column("task_owner", sa.String(128)),
    sa.column("status", sa.SmallInteger()),
    sa.column("error_code", sa.String(64)),
    sa.column("queued_at", sa.BigInteger()),
    sa.column("attempt_after", sa.BigInteger()),
)
_DDL_PREFIXES = ("ALTER ", "DROP ", "CREATE ", "TRUNCATE ", "RENAME ")


def _alembic_db_uri(uri: str, engine: sa.Engine, action: str, revision: str) -> None:
    config = _build_alembic_config(uri)
    # Read the CRDB version before opening the migration connection.
    crdb_version = _crdb_server_version(engine) if engine.dialect.name == "cockroachdb" else None
    with engine.connect() as conn:
        if crdb_version is not None:
            _prepare_crdb_schema_transaction(conn, crdb_version)
        config.attributes["connection"] = conn
        getattr(command, action)(config, revision)
        conn.commit()


def _run_ddl(engine: sa.Engine, operation: Callable[[sa.Connection], None]) -> None:
    crdb_version = _crdb_server_version(engine) if engine.dialect.name == "cockroachdb" else None
    with engine.connect() as conn:
        if crdb_version is not None:
            _prepare_crdb_schema_transaction(conn, crdb_version)
        elif conn.dialect.name == "sqlite":
            # Refresh this pooled SQLite connection's schema cache after DDL on another connection.
            conn.exec_driver_sql("PRAGMA table_info('session_peer_messages')")
        operation(conn)
        conn.commit()


def _drop_peer_column(engine: sa.Engine, column: str) -> None:
    def _drop(conn: sa.Connection) -> None:
        names = {col["name"] for col in sa.inspect(conn).get_columns("session_peer_messages")}
        if column not in names:
            return
        if conn.dialect.name == "sqlite":
            operations = Operations(MigrationContext.configure(conn))
            with operations.batch_alter_table("session_peer_messages") as batch:
                batch.drop_column(column)
        else:
            conn.exec_driver_sql(f"ALTER TABLE session_peer_messages DROP COLUMN {column}")

    _run_ddl(engine, _drop)


def _stamped_versions(engine: sa.Engine) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars())


def _uuid_sql_type(dialect_name: str) -> str:
    if dialect_name == "mysql":
        return "BINARY(16)"
    if dialect_name in {"postgresql", "cockroachdb"}:
        return "BYTEA"
    return "BLOB"


def _peer_row(
    peer_id: str,
    sender: str,
    receiver: str,
    *,
    text: str = "body",
    reply_peer_id: str | None = None,
    replied_at: int | None = None,
    pair_sequence: int = 1,
    created_at: int = 100,
) -> dict[str, object]:
    return {
        "workspace_id": 0,
        "id": peer_id,
        "sender_session_id": sender,
        "receiver_session_id": receiver,
        "correlation_id": "corr-1",
        "ref": "topic",
        "text": text,
        "state": "delivered",
        "reason": None,
        "created_at": created_at,
        "updated_at": created_at + 10,
        "expires_at": created_at + 100,
        "reply_peer_id": reply_peer_id,
        "replied_at": replied_at,
        "relay_depth": 2,
        "not_before": None,
        "notice_owed_at": None,
        "pair_sequence": pair_sequence,
    }


@contextlib.contextmanager
def _capture_ddl(engine: sa.Engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def _capture(_conn, _cursor, statement, _params, context, _many) -> None:
        if (context is not None and context.isddl) or statement.lstrip().upper().startswith(
            _DDL_PREFIXES
        ):
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", _capture)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", _capture)


def _clear_test_rows(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        tables = set(sa.inspect(conn).get_table_names())
        for name in (
            "session_peer_messages",
            "check_handback_defaults",
            "scheduled_run_lead_notices",
        ):
            if name in tables:
                conn.execute(sa.text(f"DELETE FROM {name}"))


def _cleanup_db_uri_state(
    db_uri: str, engine: sa.Engine, *, drop_synthetic_columns: bool = False
) -> None:
    _clear_test_rows(engine)
    if _stamped_versions(engine) in ([_PREVIOUS], [_MIGRATION]):
        # Rewind the stamp so upgrade("head") replays c11a after partial drops.
        _alembic_db_uri(db_uri, engine, "stamp", _PREVIOUS)
        if drop_synthetic_columns:
            _drop_peer_column(engine, "accepted_at")
            _drop_peer_column(engine, "in_reply_to")
    _alembic_db_uri(db_uri, engine, "upgrade", "head")


def _assert_compatible_reflected_columns(engine: sa.Engine) -> None:
    columns_by_name = {
        col["name"]: col for col in sa.inspect(engine).get_columns("session_peer_messages")
    }
    for name in ("in_reply_to", "accepted_at"):
        col = columns_by_name[name]
        assert col["nullable"] is True
        assert col["default"] is None
        assert col.get("computed") is None
    uuid_type = columns_by_name["in_reply_to"]["type"]
    int_type = columns_by_name["accepted_at"]["type"]
    if engine.dialect.name == "mysql":
        assert isinstance(uuid_type, sa.BINARY) and uuid_type.length == 16
    else:
        assert isinstance(uuid_type, sa.LargeBinary) and uuid_type.length in (None, 16)
    assert isinstance(int_type, sa.INTEGER) and not getattr(int_type, "unsigned", False)
    if engine.dialect.name == "cockroachdb":
        with engine.connect() as conn:
            precision = conn.execute(
                sa.text(
                    "SELECT numeric_precision FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = 'session_peer_messages' "
                    "AND column_name = 'accepted_at'"
                )
            ).scalar_one()
        assert precision in (32, 64)


def test_db_uri_upgrade_and_downgrade_preserve_historical_peer_data(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    # Exercise the lane's actual driver, including CockroachDB, before any online DDL.
    _assert_offline_sql(engine.dialect)
    original, reply, sender, receiver = (ch * 32 for ch in "abcd")
    row_original = _peer_row(
        original,
        sender,
        receiver,
        text="original-body",
        reply_peer_id=reply,
        replied_at=150,
        pair_sequence=1,
    )
    row_reply = _peer_row(
        reply,
        receiver,
        sender,
        text="reply-body",
        reply_peer_id=None,
        replied_at=None,
        pair_sequence=2,
        created_at=120,
    )
    try:
        _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
        assert _stamped_versions(engine) == [_PREVIOUS]
        columns = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
        assert not ({"in_reply_to", "accepted_at"} & columns)

        with engine.begin() as conn:
            conn.execute(_PEER_TABLE_PREVIOUS.insert(), [row_original, row_reply])

        _alembic_db_uri(db_uri, engine, "upgrade", _MIGRATION)
        assert _stamped_versions(engine) == [_MIGRATION]
        _assert_compatible_reflected_columns(engine)

        with engine.connect() as conn:
            upgraded = {
                row["id"]: dict(row)
                for row in conn.execute(sa.select(_PEER_TABLE_MIGRATION)).mappings()
            }
        assert upgraded == {
            original: {**row_original, "in_reply_to": None, "accepted_at": None},
            reply: {**row_reply, "in_reply_to": None, "accepted_at": None},
        }

        with engine.begin() as conn:
            conn.execute(
                sa.update(_PEER_TABLE_MIGRATION)
                .where(_PEER_TABLE_MIGRATION.c.id == reply)
                .values(in_reply_to=original, accepted_at=12345)
            )
        with engine.connect() as conn:
            provenance = conn.execute(
                sa.select(
                    _PEER_TABLE_MIGRATION.c.in_reply_to,
                    _PEER_TABLE_MIGRATION.c.accepted_at,
                ).where(_PEER_TABLE_MIGRATION.c.id == reply)
            ).one()
        assert tuple(provenance) == (original, 12345)

        with _capture_ddl(engine) as ddl:
            _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
        assert _stamped_versions(engine) == [_PREVIOUS]
        columns = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
        assert not ({"in_reply_to", "accepted_at"} & columns)
        if engine.dialect.name == "cockroachdb":
            drops = [stmt for stmt in ddl if "DROP COLUMN" in stmt.upper()]
            assert len(drops) == 2

        with engine.connect() as conn:
            preserved = {
                row["id"]: dict(row)
                for row in conn.execute(sa.select(_PEER_TABLE_PREVIOUS)).mappings()
            }
        assert preserved == {original: row_original, reply: row_reply}
    finally:
        _cleanup_db_uri_state(db_uri, engine)


@pytest.mark.parametrize("missing", [None, "in_reply_to", "accepted_at"])
def test_db_uri_rewind_with_retained_schema_and_partial_repair(
    db_uri: str, missing: str | None
) -> None:
    engine = get_or_create_engine(db_uri)
    peer_id, sender, receiver, origin_id, reply_id = (ch * 32 for ch in "abcde")
    row = {
        **_peer_row(peer_id, sender, receiver, text="retained row", reply_peer_id=reply_id),
        "in_reply_to": origin_id,
        "accepted_at": 42,
    }
    try:
        _alembic_db_uri(db_uri, engine, "downgrade", _MIGRATION)
        with engine.begin() as conn:
            conn.execute(_PEER_TABLE_MIGRATION.insert(), row)

        if missing is not None:
            _drop_peer_column(engine, missing)
            sibling = "accepted_at" if missing == "in_reply_to" else "in_reply_to"
            names = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
            assert sibling in names and missing not in names

        for attempt in range(2):
            _alembic_db_uri(db_uri, engine, "stamp", _PREVIOUS)
            assert _stamped_versions(engine) == [_PREVIOUS]
            with _capture_ddl(engine) as ddl:
                _alembic_db_uri(db_uri, engine, "upgrade", _MIGRATION)
            if missing is None or attempt == 1:
                assert ddl == []
            else:
                sibling = "accepted_at" if missing == "in_reply_to" else "in_reply_to"
                adds = [stmt for stmt in ddl if "ADD COLUMN" in stmt.upper()]
                assert len(adds) == 1 and missing in adds[0]
                assert all(sibling not in stmt for stmt in adds)
            assert _stamped_versions(engine) == [_MIGRATION]
            _assert_compatible_reflected_columns(engine)
            with engine.connect() as conn:
                actual = conn.execute(
                    sa.select(
                        _PEER_TABLE_MIGRATION.c.text,
                        _PEER_TABLE_MIGRATION.c.reply_peer_id,
                        _PEER_TABLE_MIGRATION.c.in_reply_to,
                        _PEER_TABLE_MIGRATION.c.accepted_at,
                    )
                ).one()
            assert tuple(actual) == (
                "retained row",
                reply_id,
                None if missing == "in_reply_to" else origin_id,
                None if missing == "accepted_at" else 42,
            )

        if missing == "accepted_at":
            _drop_peer_column(engine, "accepted_at")
            with _capture_ddl(engine) as ddl:
                _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
            assert _stamped_versions(engine) == [_PREVIOUS]
            assert not (
                {"in_reply_to", "accepted_at"}
                & {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
            )
            assert all("accepted_at" not in stmt for stmt in ddl)
            with engine.connect() as conn:
                assert conn.execute(
                    sa.select(
                        _PEER_TABLE_PREVIOUS.c.text,
                        _PEER_TABLE_PREVIOUS.c.reply_peer_id,
                    )
                ).one() == ("retained row", reply_id)
    finally:
        _cleanup_db_uri_state(db_uri, engine)


@pytest.mark.parametrize(
    ("column", "defect"),
    [
        ("in_reply_to", "wrong_type"),
        ("accepted_at", "wrong_type"),
        ("in_reply_to", "not_null"),
        ("accepted_at", "not_null"),
        ("accepted_at", "has_default"),
        ("accepted_at", "computed"),
    ],
)
def test_db_uri_incompatible_retained_column_refuses_before_ddl(
    db_uri: str, column: str, defect: str
) -> None:
    engine = get_or_create_engine(db_uri)
    dialect_name = engine.dialect.name
    peer_id, sender, receiver, origin_id = (ch * 32 for ch in "abcf")
    sibling = "accepted_at" if column == "in_reply_to" else "in_reply_to"
    base_row = _peer_row(peer_id, sender, receiver, text="preserve-row", created_at=100)
    expected: object
    try:
        _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
        if defect == "wrong_type":
            ddl_sql = f"ALTER TABLE session_peer_messages ADD COLUMN {column} VARCHAR(32)"
            expected = "preserve"
        elif defect == "not_null":
            col_type = _uuid_sql_type(dialect_name) if column == "in_reply_to" else "INTEGER"
            ddl_sql = f"ALTER TABLE session_peer_messages ADD COLUMN {column} {col_type} NOT NULL"
            expected = origin_id if column == "in_reply_to" else 77
        elif defect == "has_default":
            ddl_sql = (
                "ALTER TABLE session_peer_messages ADD COLUMN accepted_at INTEGER NULL DEFAULT 0"
            )
            expected = 77
        else:
            mode = "VIRTUAL" if dialect_name == "sqlite" else "STORED"
            ddl_sql = (
                "ALTER TABLE session_peer_messages ADD COLUMN accepted_at "
                f"INTEGER GENERATED ALWAYS AS (created_at + 1) {mode}"
            )
            expected = 101

        _run_ddl(engine, lambda conn: conn.exec_driver_sql(ddl_sql))
        with engine.begin() as conn:
            if defect == "computed":
                conn.execute(_PEER_TABLE_PREVIOUS.insert(), base_row)
            else:
                extra_type = (
                    sa.String(32)
                    if defect == "wrong_type"
                    else (Uuid16() if column == "in_reply_to" else sa.Integer())
                )
                table_with_col = sa.table(
                    "session_peer_messages",
                    *_peer_base_columns(),
                    sa.column(column, extra_type),
                )
                conn.execute(table_with_col.insert(), {**base_row, column: expected})

        with _capture_ddl(engine) as ddl, pytest.raises(RuntimeError, match=column):
            _alembic_db_uri(db_uri, engine, "upgrade", _MIGRATION)
        assert ddl == []
        assert _stamped_versions(engine) == [_PREVIOUS]
        present = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
        assert present & {"in_reply_to", "accepted_at"} == {column}
        with engine.connect() as conn:
            if defect == "not_null" and column == "in_reply_to":
                got = conn.execute(
                    sa.select(sa.column(column, Uuid16())).select_from(
                        sa.table("session_peer_messages")
                    )
                ).scalar_one()
            else:
                got = conn.execute(
                    sa.text(f"SELECT {column} FROM session_peer_messages")
                ).scalar_one()
            kept_text = conn.execute(sa.select(_PEER_TABLE_PREVIOUS.c.text)).scalar_one()
        assert got == expected
        assert kept_text == "preserve-row"

        if defect == "wrong_type" and column == "accepted_at":
            uuid_type = _uuid_sql_type(dialect_name)
            _run_ddl(
                engine,
                lambda conn: conn.exec_driver_sql(
                    f"ALTER TABLE session_peer_messages ADD COLUMN {sibling} {uuid_type}"
                ),
            )
            _alembic_db_uri(db_uri, engine, "stamp", _MIGRATION)
            with _capture_ddl(engine) as ddl, pytest.raises(RuntimeError, match=column):
                _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
            assert ddl == []
            assert _stamped_versions(engine) == [_MIGRATION]
            present = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
            assert {"in_reply_to", "accepted_at"} <= present
    finally:
        _cleanup_db_uri_state(db_uri, engine, drop_synthetic_columns=True)


def test_db_uri_dialect_specific_columns_follow_compatibility_rules(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    dialect_name = engine.dialect.name
    peer_id, sender, receiver = (ch * 32 for ch in "abc")
    base_row = _peer_row(peer_id, sender, receiver, text="dialect kept")

    rejected: list[tuple[str, str, object]]
    accepted: tuple[str, str, int] | None = None
    if dialect_name == "mysql":
        rejected = [
            ("in_reply_to", "BINARY(8)", b"12345678"),
            ("in_reply_to", "VARBINARY(16)", b"1" * 16),
            ("in_reply_to", "BLOB", b"2" * 16),
            ("accepted_at", "INTEGER UNSIGNED", 77),
            ("accepted_at", "SMALLINT", 7),
        ]
    elif dialect_name == "cockroachdb":
        rejected = [("accepted_at", "INT2", 7)]
        accepted = ("accepted_at", "INT4", 77)
    elif dialect_name == "postgresql":
        rejected = [
            ("accepted_at", "SMALLINT", 7),
            ("accepted_at", "BIGINT", 77),
        ]
    else:
        rejected = [
            ("in_reply_to", "INTEGER", 123),
            ("accepted_at", "BLOB", b"raw"),
        ]

    try:
        _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
        for column, sql_type, value in rejected:
            _run_ddl(
                engine,
                lambda conn, col=column, col_type=sql_type: conn.exec_driver_sql(
                    f"ALTER TABLE session_peer_messages ADD COLUMN {col} {col_type}"
                ),
            )
            with engine.begin() as conn:
                conn.execute(_PEER_TABLE_PREVIOUS.insert(), base_row)
                conn.execute(
                    sa.text(f"UPDATE session_peer_messages SET {column} = :val"),
                    {"val": value},
                )
            with _capture_ddl(engine) as ddl, pytest.raises(RuntimeError, match=column):
                _alembic_db_uri(db_uri, engine, "upgrade", _MIGRATION)
            assert ddl == []
            assert _stamped_versions(engine) == [_PREVIOUS]
            present = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
            assert present & {"in_reply_to", "accepted_at"} == {column}
            with engine.connect() as conn:
                got = conn.execute(
                    sa.text(f"SELECT {column} FROM session_peer_messages")
                ).scalar_one()
                kept_text = conn.execute(sa.select(_PEER_TABLE_PREVIOUS.c.text)).scalar_one()
            assert got == value
            assert kept_text == "dialect kept"
            _clear_test_rows(engine)
            _drop_peer_column(engine, column)

        if accepted is not None:
            column, sql_type, value = accepted
            _run_ddl(
                engine,
                lambda conn: conn.exec_driver_sql(
                    f"ALTER TABLE session_peer_messages ADD COLUMN {column} {sql_type}"
                ),
            )
            with engine.begin() as conn:
                conn.execute(_PEER_TABLE_PREVIOUS.insert(), base_row)
                conn.execute(
                    sa.text(f"UPDATE session_peer_messages SET {column} = :val"),
                    {"val": value},
                )
            with _capture_ddl(engine) as ddl:
                _alembic_db_uri(db_uri, engine, "upgrade", _MIGRATION)
            adds = [stmt for stmt in ddl if "ADD COLUMN" in stmt.upper()]
            assert len(adds) == 1 and "in_reply_to" in adds[0]
            assert _stamped_versions(engine) == [_MIGRATION]
            with engine.connect() as conn:
                assert conn.execute(
                    sa.select(
                        _PEER_TABLE_MIGRATION.c.text,
                        _PEER_TABLE_MIGRATION.c.in_reply_to,
                        _PEER_TABLE_MIGRATION.c.accepted_at,
                    )
                ).one() == ("dialect kept", None, value)
    finally:
        _cleanup_db_uri_state(db_uri, engine, drop_synthetic_columns=True)


@pytest.mark.parametrize(
    ("target", "blocker", "reason"),
    [
        ("a96c20261212", "scheduled_run_lead_notices", "Scheduled run notices are pending"),
        ("a9bc20261215", "check_handback_defaults", "handbacks contain data"),
    ],
)
def test_db_uri_deep_downgrade_refusal_runs_zero_ddl_and_preserves_data(
    db_uri: str, target: str, blocker: str, reason: str
) -> None:
    engine = get_or_create_engine(db_uri)
    peer_id, sender, receiver, origin_id, reply_id = (ch * 32 for ch in "abcde")
    row = {
        **_peer_row(peer_id, sender, receiver, text="kept", reply_peer_id=reply_id),
        "in_reply_to": origin_id,
        "accepted_at": 42,
    }
    try:
        _alembic_db_uri(db_uri, engine, "downgrade", _MIGRATION)
        with engine.begin() as conn:
            conn.execute(_PEER_TABLE_MIGRATION.insert(), row)
            if blocker == "check_handback_defaults":
                conn.execute(
                    _CHECK_HANDBACK_DEFAULTS.insert(),
                    {
                        "workspace_id": 0,
                        "project_id": "1" * 32,
                        "owner_id": None,
                        "source": "test",
                        "arrangement": {},
                    },
                )
            else:
                conn.execute(
                    _SCHEDULED_RUN_LEAD_NOTICES.insert(),
                    {
                        "workspace_id": 0,
                        "run_id": "1" * 32,
                        "scheduled_task_id": "2" * 32,
                        "conversation_id": "3" * 32,
                        "task_name": "task",
                        "task_owner": None,
                        "status": 1,
                        "error_code": None,
                        "queued_at": 100,
                        "attempt_after": 200,
                    },
                )

        with _capture_ddl(engine) as ddl, pytest.raises(RuntimeError, match=reason):
            _alembic_db_uri(db_uri, engine, "downgrade", target)
        assert ddl == []
        assert _stamped_versions(engine) == [_MIGRATION]
        present = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
        assert {"in_reply_to", "accepted_at"} <= present
        with engine.connect() as conn:
            assert conn.execute(
                sa.select(
                    _PEER_TABLE_MIGRATION.c.text,
                    _PEER_TABLE_MIGRATION.c.reply_peer_id,
                    _PEER_TABLE_MIGRATION.c.in_reply_to,
                    _PEER_TABLE_MIGRATION.c.accepted_at,
                )
            ).one() == ("kept", reply_id, origin_id, 42)
            assert conn.execute(sa.text(f"SELECT COUNT(*) FROM {blocker}")).scalar_one() == 1

        _alembic_db_uri(db_uri, engine, "downgrade", _PREVIOUS)
        assert _stamped_versions(engine) == [_PREVIOUS]
        present = {c["name"] for c in sa.inspect(engine).get_columns("session_peer_messages")}
        assert not ({"in_reply_to", "accepted_at"} & present)
        with engine.connect() as conn:
            assert conn.execute(
                sa.select(_PEER_TABLE_PREVIOUS.c.text, _PEER_TABLE_PREVIOUS.c.reply_peer_id)
            ).one() == ("kept", reply_id)
            assert conn.execute(sa.text(f"SELECT COUNT(*) FROM {blocker}")).scalar_one() == 1
    finally:
        _cleanup_db_uri_state(db_uri, engine)
