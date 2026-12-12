"""The additive speed migration round trips without losing source evidence."""

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from omnigent.db.utils import get_or_create_engine
from tests.db.test_migration_usage_hours import _alembic_command


def test_speed_migration_roundtrip(db_uri):
    engine = get_or_create_engine(db_uri)
    migration_engine = (
        engine.execution_options(isolation_level="SERIALIZABLE")
        if engine.dialect.name == "cockroachdb"
        else engine
    )
    try:
        _alembic_command(db_uri, migration_engine, "downgrade", "a65c20261112")
        assert "usage_speed_points" not in sa.inspect(engine).get_table_names()
        assert "usage_source_events" in sa.inspect(engine).get_table_names()
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
        assert sa.inspect(engine).get_pk_constraint("usage_speed_points")[
            "constrained_columns"
        ] == [
            "workspace_id",
            "owner_id",
            "account_id",
            "model",
            "producer",
            "metric",
            "start_utc",
            "end_utc",
        ]
        config = Config()
        config.set_main_option("script_location", "omnigent/db/migrations")
        script = ScriptDirectory.from_config(config)
        heads = script.get_heads()
        assert len(heads) == 1
        mergepoint = script.get_revision(heads[0])
        while isinstance(mergepoint.down_revision, str):
            mergepoint = script.get_revision(mergepoint.down_revision)
        merge_parents = mergepoint.down_revision or ()
        sibling_heads = {
            rev
            for rev in merge_parents
            if "a80c20261202"
            not in {node.revision for node in script.iterate_revisions(rev, "base")}
        }
        lineage = {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
        assert "a67c20261112" in lineage
        assert script.get_revision("a67c20261112").down_revision == "a65c20261112"
        assert script.get_revision("a80c20261202").down_revision == "a79c20261130"

        _alembic_command(db_uri, migration_engine, "downgrade", "a67c20261112")
        legacy = sa.Table("usage_speed_points", sa.MetaData(), autoload_with=engine)
        with engine.begin() as connection:
            connection.execute(
                legacy.insert().values(
                    workspace_id=0,
                    owner_id="owner@example.test",
                    account_id="a",
                    model="model-a",
                    metric="ttft",
                    start_utc=1,
                    end_utc=3601,
                    unit="s",
                    bounds=[0.1],
                    bucket_counts=[1, 0],
                    count=1,
                    coverage="complete",
                    description="legacy",
                    updated_at=1,
                )
            )
        _alembic_command(db_uri, migration_engine, "upgrade", "a80c20261202")
        migrated = sa.Table("usage_speed_points", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            assert connection.execute(sa.select(migrated.c.producer)).scalar_one() == ""
            payload = dict(connection.execute(sa.select(migrated)).mappings().one())

        _alembic_command(db_uri, migration_engine, "downgrade", "a79c20261130")
        restored = sa.Table("usage_speed_points", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            restored_payload = dict(connection.execute(sa.select(restored)).mappings().one())
        assert restored_payload == {
            key: value for key, value in payload.items() if key != "producer"
        }
        assert "producer" not in {
            column["name"] for column in sa.inspect(engine).get_columns("usage_speed_points")
        }
        _alembic_command(db_uri, migration_engine, "upgrade", "a80c20261202")
        migrated = sa.Table("usage_speed_points", sa.MetaData(), autoload_with=engine)

        if engine.dialect.name == "cockroachdb":

            def fail_rename(_connection, _cursor, statement, _parameters, _context, _executemany):
                if "RENAME" in statement.upper():
                    raise RuntimeError("forced rename failure")

            sa.event.listen(engine, "before_cursor_execute", fail_rename)
            try:
                with pytest.raises(RuntimeError, match="forced rename failure"):
                    _alembic_command(db_uri, migration_engine, "downgrade", "a79c20261130")
            finally:
                sa.event.remove(engine, "before_cursor_execute", fail_rename)
            with engine.connect() as connection:
                assert connection.execute(sa.select(migrated)).mappings().all() == [payload]
                assert set(
                    connection.execute(
                        sa.text("SELECT version_num FROM alembic_version")
                    ).scalars()
                ) - sibling_heads == {"a80c20261202"}
            assert "_usage_speed_points_new" not in sa.inspect(engine).get_table_names()

        with engine.begin() as connection:
            values = dict(connection.execute(sa.select(migrated)).mappings().one())
            for producer in ("host-a", "host-b"):
                connection.execute(migrated.insert().values(**(values | {"producer": producer})))
        with pytest.raises(RuntimeError, match="multiple producers"):
            _alembic_command(db_uri, migration_engine, "downgrade", "a79c20261130")
        assert (
            sa.inspect(engine).get_pk_constraint("usage_speed_points")["constrained_columns"][4]
            == "producer"
        )
        version = sa.Table("alembic_version", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            assert set(connection.execute(sa.select(version)).scalars()) - sibling_heads == {
                "a80c20261202"
            }
            assert (
                connection.execute(sa.select(sa.func.count()).select_from(migrated)).scalar_one()
                == 3
            )
        if engine.dialect.name == "mysql":
            _alembic_command(db_uri, migration_engine, "upgrade", "head")
            ddl = []

            def capture_ddl(_connection, _cursor, statement, _parameters, context, _executemany):
                if context.isddl or statement.lstrip().upper().startswith(
                    ("ALTER ", "DROP ", "CREATE ")
                ):
                    ddl.append(statement)

            sa.event.listen(engine, "before_cursor_execute", capture_ddl)
            try:
                with pytest.raises(RuntimeError, match="multiple producers"):
                    _alembic_command(db_uri, migration_engine, "downgrade", "a79c20261130")
            finally:
                sa.event.remove(engine, "before_cursor_execute", capture_ddl)
            assert ddl == []
            with engine.connect() as connection:
                # The linear release head preflights before any stamp changes.
                # When the join itself is the head, its parents remain stamped.
                expected_stamps = (
                    set(merge_parents) if heads[0] == mergepoint.revision else {heads[0]}
                )
                stamps = set(connection.execute(sa.select(version)).scalars())
                assert stamps == expected_stamps
    finally:
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
