"""The liveness migration preserves and seeds sessions created before it."""

from uuid import uuid4

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
from omnigent.db.enum_codecs import encode_session_live_status
from omnigent.db.utils import get_or_create_engine
from tests.db.test_migration_task_board_follows import _alembic_command

REVISION = "a93c20261209"
PARENT = "a92s20261209"


def test_session_liveness_migration_round_trip(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    sid = uuid4().hex
    _alembic_command(db_uri, engine, "downgrade", PARENT)
    try:
        with engine.begin() as db:
            db.execute(
                SqlConversation.__table__.insert().values(
                    id=sid,
                    root_conversation_id=sid,
                    agent_id=uuid4().hex,
                    created_at=600,
                    updated_at=800,
                )
            )
            db.execute(
                SqlConversationMetadata.__table__.insert().values(
                    id=sid, live_status=encode_session_live_status("idle")
                )
            )
        _alembic_command(db_uri, engine, "upgrade", REVISION)
        with Session(engine) as db:
            row = db.get(SqlConversationMetadata, (0, sid))
            assert row is not None
            assert row.liveness_state == "idle"
            assert row.idle_since == 800
            assert row.liveness_owner_id == "local"
        assert {
            index["name"]
            for index in inspect(engine).get_indexes("omnigent_conversation_metadata")
        }.issuperset(
            {"ix_session_liveness_owner_state_idle", "ix_session_liveness_owner_state_activity"}
        )
        _alembic_command(db_uri, engine, "downgrade", PARENT)
        with engine.connect() as db:
            assert db.scalar(select(SqlConversation.id).where(SqlConversation.id == sid)) == sid
        assert "liveness_state" not in {
            column["name"]
            for column in inspect(engine).get_columns("omnigent_conversation_metadata")
        }
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
