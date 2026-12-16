"""Apply the check inbox migration to a previous schema through Alembic."""

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from tests.db.test_migration_attention_hub import _migration_engine
from tests.db.test_migration_usage_hours import _alembic_command


def test_check_handback_migration_roundtrip(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    migration_engine = _migration_engine(engine)
    tables = {f"check_handback_{name}" for name in ("cases", "defaults", "watches", "deliveries")}
    try:
        _alembic_command(db_uri, migration_engine, "downgrade", "a9bc20261215")
        assert tables.isdisjoint(sa.inspect(engine).get_table_names())
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
        with engine.connect() as connection:
            inspector = sa.inspect(connection)
            assert tables.issubset(inspector.get_table_names())
            if engine.dialect.name == "sqlite":
                indexes = set(
                    connection.execute(
                        sa.text(
                            "SELECT name FROM sqlite_master WHERE type = 'index' "
                            "AND tbl_name = 'check_handback_cases'"
                        )
                    ).scalars()
                )
            else:
                indexes = {
                    index["name"] for index in inspector.get_indexes("check_handback_cases")
                }
            assert {"ix_check_case_due", "ix_check_case_logical", "ix_check_case_group"} <= indexes
    finally:
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
