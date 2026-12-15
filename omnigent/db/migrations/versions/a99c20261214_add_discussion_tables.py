"""Add durable tables for bounded multi-session discussions.

Revision ID: a99c20261214
Revises: a98c20261213
Create Date: 2026-12-14 20:25:00.000000

Creates the 11 ``OmnigentBase`` tables behind ``Feature.DISCUSSIONS``:
``discussions``, ``discussion_seats``, ``discussion_wakes``,
``discussion_contributions``, ``discussion_evidence``, ``discussion_asks``,
``discussion_held_inputs``, ``discussion_release_obligations``,
``discussion_active_starters``, ``discussion_active_seats``, and
``discussion_late_submissions``.

Schema-only first commit: additive deployment before application code writes
to these tables; downgrade refuses only while unresolved focus release
obligations remain (``focus_state != 3``).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16
from omnigent.db.discussion_models import (
    DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES,
    DISCUSSION_DECISION_MAX_BYTES,
    DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES,
    DISCUSSION_EVIDENCE_HOST_MAX_BYTES,
    DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES,
    DISCUSSION_EVIDENCE_TITLE_MAX_BYTES,
    DISCUSSION_EXTENSIONS_MAX_BYTES,
    DISCUSSION_HELD_INLINE_MAX_BYTES,
    DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
    DISCUSSION_LATE_PAYLOAD_MAX_BYTES,
    DISCUSSION_OWES_MAX_BYTES,
    DISCUSSION_QUESTION_MAX_BYTES,
    DISCUSSION_SETTINGS_MAX_BYTES,
    DISCUSSION_SUMMARY_MAX_BYTES,
)
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)
from omnigent.db.migrations.versions.a97c20261213_add_scheduled_run_lead_notices import (
    preflight_deeper_downgrade,
)

revision: str = "a99c20261214"
down_revision: str | Sequence[str] | None = "a98c20261213"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})

_TABLE_INDEXES: tuple[tuple[str, tuple[tuple[str, list[str]], ...]], ...] = (
    (
        "discussions",
        (
            (
                "ix_discussions_starter_created",
                ["workspace_id", "starting_session_id", "created_at", "id"],
            ),
            ("ix_discussions_sweep", ["status", "workspace_id", "id"]),
        ),
    ),
    (
        "discussion_seats",
        (
            (
                "ix_discussion_seats_starter",
                ["workspace_id", "starting_session_id", "discussion_id", "letter"],
            ),
            (
                "ix_discussion_seats_session",
                ["workspace_id", "session_id", "discussion_id", "letter"],
            ),
        ),
    ),
    (
        "discussion_wakes",
        (
            (
                "ix_discussion_wakes_discussion",
                ["workspace_id", "discussion_id", "created_at", "wake_id"],
            ),
            (
                "ix_discussion_wakes_session_state",
                ["workspace_id", "session_id", "state", "wake_id"],
            ),
            (
                "ix_discussion_wakes_starter",
                ["workspace_id", "starting_session_id", "wake_id"],
            ),
        ),
    ),
    (
        "discussion_contributions",
        (
            (
                "ix_discussion_contributions_list",
                ["workspace_id", "discussion_id", "created_at", "id"],
            ),
            (
                "ix_discussion_contributions_starter",
                ["workspace_id", "starting_session_id", "id"],
            ),
        ),
    ),
    (
        "discussion_evidence",
        (
            (
                "ix_discussion_evidence_starter",
                ["workspace_id", "starting_session_id", "discussion_id", "ev_num"],
            ),
            (
                "ix_discussion_evidence_artifact_state",
                ["workspace_id", "artifact_state", "discussion_id", "ev_num"],
            ),
        ),
    ),
    (
        "discussion_asks",
        (
            (
                "ix_discussion_asks_starter",
                ["workspace_id", "starting_session_id", "discussion_id", "ask_id"],
            ),
            (
                "ix_discussion_asks_list",
                ["workspace_id", "discussion_id", "created_at", "ask_id"],
            ),
        ),
    ),
    (
        "discussion_held_inputs",
        (
            (
                "ix_discussion_held_inputs_purge",
                ["workspace_id", "replay_state", "settled_at", "session_id", "seq"],
            ),
        ),
    ),
    (
        "discussion_release_obligations",
        (
            (
                "ix_discussion_release_obligations_sweep",
                ["focus_state", "workspace_id", "session_id"],
            ),
            (
                "ix_discussion_release_obligations_discussion",
                ["workspace_id", "discussion_id", "session_id"],
            ),
        ),
    ),
    ("discussion_active_starters", ()),
    (
        "discussion_active_seats",
        (
            (
                "ix_discussion_active_seats_discussion",
                ["workspace_id", "discussion_id", "session_id"],
            ),
        ),
    ),
    (
        "discussion_late_submissions",
        (
            (
                "ix_discussion_late_submissions_list",
                ["workspace_id", "discussion_id", "created_at", "id"],
            ),
            (
                "ix_discussion_late_submissions_starter",
                ["workspace_id", "starting_session_id", "discussion_id", "id"],
            ),
        ),
    ),
)


def _binary(max_bytes: int) -> sa.types.TypeEngine[bytes]:
    return sa.LargeBinary().with_variant(VARBINARY(max_bytes), "mysql")


def _sqlite_checks(
    table: str,
    *,
    text_chars: dict[str, int] | None = None,
    binary_bytes: dict[str, int] | None = None,
    uuids: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> list[sa.CheckConstraint]:
    if op.get_context().dialect.name not in _SQLITE_FAMILY:
        return []
    bounds = [
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {chars * 4}", "bytes")
            for column, chars in (text_chars or {}).items()
        ),
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {limit}", "bytes")
            for column, limit in (binary_bytes or {}).items()
        ),
        *((column, f"length(CAST({column} AS BLOB)) = 16", "uuid") for column in uuids),
        *((column, f"typeof({column}) = 'integer'", "integer") for column in integers),
    ]
    return [
        sa.CheckConstraint(
            f"{column} IS NULL OR {condition}", name=f"ck_{table}_{column}_{suffix}"
        )
        for column, condition, suffix in bounds
    ]


def upgrade() -> None:
    """Create the 11 discussion tables and their secondary indexes."""
    bind = op.get_bind()
    with sqlite_ddl_savepoint("a99_upgrade"):
        flush_cockroachdb_schema_change()
        existing_tables = set(sa.inspect(bind).get_table_names())

        if "discussions" not in existing_tables:
            op.create_table(
                "discussions",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("owner_id", sa.String(128), nullable=True),
                sa.Column("question", _binary(DISCUSSION_QUESTION_MAX_BYTES), nullable=False),
                sa.Column(
                    "settings_payload", _binary(DISCUSSION_SETTINGS_MAX_BYTES), nullable=False
                ),
                sa.Column("status", sa.SmallInteger(), nullable=False),
                sa.Column("round", sa.Integer(), nullable=False),
                sa.Column("max_rounds", sa.Integer(), nullable=False),
                sa.Column("clock_checkpoint_s", sa.Integer(), nullable=False),
                sa.Column("clock_elapsed_ms", sa.BigInteger(), nullable=False),
                sa.Column("last_clock_tick_ms", sa.BigInteger(), nullable=True),
                sa.Column("max_time_s", sa.Integer(), nullable=False),
                sa.Column(
                    "extensions_payload", _binary(DISCUSSION_EXTENSIONS_MAX_BYTES), nullable=False
                ),
                sa.Column("hit_limits_mask", sa.SmallInteger(), nullable=False),
                sa.Column("deferred_transition", sa.SmallInteger(), nullable=False),
                sa.Column(
                    "pending_owes_payload", _binary(DISCUSSION_OWES_MAX_BYTES), nullable=False
                ),
                sa.Column("decision_version", sa.Integer(), nullable=False),
                sa.Column(
                    "decision_payload", _binary(DISCUSSION_DECISION_MAX_BYTES), nullable=False
                ),
                sa.Column("consecutive_skipped_syntheses", sa.SmallInteger(), nullable=False),
                sa.Column("consecutive_no_change", sa.SmallInteger(), nullable=False),
                sa.Column("open_ask_id", Uuid16(), nullable=True),
                sa.Column("summary_payload", _binary(DISCUSSION_SUMMARY_MAX_BYTES), nullable=True),
                sa.Column("auto_assembled", sa.Boolean(), nullable=False),
                sa.Column("stop_reason", sa.String(64), nullable=True),
                sa.Column("lease_owner", sa.String(128), nullable=True),
                sa.Column("lease_generation", sa.BigInteger(), nullable=False),
                sa.Column("lease_until", sa.BigInteger(), nullable=True),
                sa.Column("delete_fenced_at", sa.BigInteger(), nullable=True),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.Column("updated_at", sa.BigInteger(), nullable=False),
                sa.Column("adjourned_at", sa.BigInteger(), nullable=True),
                sa.PrimaryKeyConstraint("workspace_id", "id"),
                *_sqlite_checks(
                    "discussions",
                    text_chars={"owner_id": 128, "stop_reason": 64, "lease_owner": 128},
                    binary_bytes={
                        "question": DISCUSSION_QUESTION_MAX_BYTES,
                        "settings_payload": DISCUSSION_SETTINGS_MAX_BYTES,
                        "extensions_payload": DISCUSSION_EXTENSIONS_MAX_BYTES,
                        "pending_owes_payload": DISCUSSION_OWES_MAX_BYTES,
                        "decision_payload": DISCUSSION_DECISION_MAX_BYTES,
                        "summary_payload": DISCUSSION_SUMMARY_MAX_BYTES,
                    },
                    uuids=("id", "starting_session_id", "open_ask_id"),
                    integers=(
                        "workspace_id",
                        "status",
                        "round",
                        "max_rounds",
                        "clock_checkpoint_s",
                        "clock_elapsed_ms",
                        "last_clock_tick_ms",
                        "max_time_s",
                        "hit_limits_mask",
                        "deferred_transition",
                        "decision_version",
                        "consecutive_skipped_syntheses",
                        "consecutive_no_change",
                        "lease_generation",
                        "lease_until",
                        "delete_fenced_at",
                        "created_at",
                        "updated_at",
                        "adjourned_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_seats" not in existing_tables:
            op.create_table(
                "discussion_seats",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("letter", sa.String(8), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("session_id", Uuid16(), nullable=True),
                sa.Column("role", sa.SmallInteger(), nullable=False),
                sa.Column("origin", sa.SmallInteger(), nullable=False),
                sa.Column("state", sa.SmallInteger(), nullable=False),
                sa.Column("owes_round", sa.Boolean(), nullable=False),
                sa.Column("owes_reason", sa.String(256), nullable=True),
                sa.Column("active_wake_id", Uuid16(), nullable=True),
                sa.Column("text_only", sa.Boolean(), nullable=False),
                sa.Column("focus_required", sa.Boolean(), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.Column("updated_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "discussion_id", "letter"),
                *_sqlite_checks(
                    "discussion_seats",
                    text_chars={"letter": 8, "owes_reason": 256},
                    uuids=("discussion_id", "starting_session_id", "session_id", "active_wake_id"),
                    integers=(
                        "workspace_id",
                        "role",
                        "origin",
                        "state",
                        "created_at",
                        "updated_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_wakes" not in existing_tables:
            op.create_table(
                "discussion_wakes",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("wake_id", Uuid16(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("seat_letter", sa.String(8), nullable=False),
                sa.Column("session_id", Uuid16(), nullable=False),
                sa.Column("round", sa.Integer(), nullable=False),
                sa.Column("turn_phase", sa.SmallInteger(), nullable=False),
                sa.Column("turn_token", Uuid16(), nullable=False),
                sa.Column("capability_generation", sa.BigInteger(), nullable=False),
                sa.Column("input_id", sa.String(128), nullable=False),
                sa.Column("attempt_no", sa.SmallInteger(), nullable=False),
                sa.Column("runner_id", sa.String(128), nullable=True),
                sa.Column("response_id", sa.String(128), nullable=True),
                sa.Column("turn_id", sa.String(128), nullable=True),
                sa.Column("text_only", sa.Boolean(), nullable=False),
                sa.Column("state", sa.SmallInteger(), nullable=False),
                sa.Column("deadline_at", sa.BigInteger(), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.Column("updated_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "wake_id"),
                sa.UniqueConstraint("workspace_id", "input_id", name="uq_discussion_wakes_input"),
                *_sqlite_checks(
                    "discussion_wakes",
                    text_chars={
                        "seat_letter": 8,
                        "input_id": 128,
                        "runner_id": 128,
                        "response_id": 128,
                        "turn_id": 128,
                    },
                    uuids=(
                        "wake_id",
                        "discussion_id",
                        "starting_session_id",
                        "session_id",
                        "turn_token",
                    ),
                    integers=(
                        "workspace_id",
                        "round",
                        "turn_phase",
                        "capability_generation",
                        "attempt_no",
                        "state",
                        "deadline_at",
                        "created_at",
                        "updated_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_contributions" not in existing_tables:
            op.create_table(
                "discussion_contributions",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("seat_letter", sa.String(8), nullable=False),
                sa.Column("round", sa.Integer(), nullable=False),
                sa.Column("wake_id", Uuid16(), nullable=False),
                sa.Column("turn_token", Uuid16(), nullable=False),
                sa.Column("stance", sa.SmallInteger(), nullable=False),
                sa.Column(
                    "text_payload", _binary(DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES), nullable=False
                ),
                sa.Column("text_artifact_key", sa.String(256), nullable=True),
                sa.Column("artifact_state", sa.SmallInteger(), nullable=False),
                sa.Column(
                    "cites_payload",
                    _binary(DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES),
                    nullable=False,
                ),
                sa.Column(
                    "ops_payload", _binary(DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES), nullable=False
                ),
                sa.Column(
                    "tool_call_refs_payload",
                    _binary(DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES),
                    nullable=False,
                ),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "id"),
                sa.UniqueConstraint(
                    "workspace_id", "wake_id", name="uq_discussion_contributions_wake"
                ),
                *_sqlite_checks(
                    "discussion_contributions",
                    text_chars={"seat_letter": 8, "text_artifact_key": 256},
                    binary_bytes={
                        "text_payload": DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES,
                        "cites_payload": DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES,
                        "ops_payload": DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES,
                        "tool_call_refs_payload": DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES,
                    },
                    uuids=("id", "discussion_id", "starting_session_id", "wake_id", "turn_token"),
                    integers=("workspace_id", "round", "stance", "artifact_state", "created_at"),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_evidence" not in existing_tables:
            op.create_table(
                "discussion_evidence",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("ev_num", sa.Integer(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("source_session_id", Uuid16(), nullable=False),
                sa.Column("kind", sa.String(32), nullable=False),
                sa.Column("title", _binary(DISCUSSION_EVIDENCE_TITLE_MAX_BYTES), nullable=False),
                sa.Column(
                    "excerpt", _binary(DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES), nullable=False
                ),
                sa.Column("full_artifact_key", sa.String(256), nullable=False),
                sa.Column("artifact_state", sa.SmallInteger(), nullable=False),
                sa.Column("full_byte_len", sa.Integer(), nullable=False),
                sa.Column("redacted", sa.Boolean(), nullable=False),
                sa.Column("source", _binary(DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES), nullable=False),
                sa.Column("host", _binary(DISCUSSION_EVIDENCE_HOST_MAX_BYTES), nullable=False),
                sa.Column("by_seat", sa.String(8), nullable=False),
                sa.Column("round", sa.Integer(), nullable=False),
                sa.Column("source_item_id", sa.String(128), nullable=False),
                sa.Column("source_response_id", sa.String(128), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "discussion_id", "ev_num"),
                *_sqlite_checks(
                    "discussion_evidence",
                    text_chars={
                        "kind": 32,
                        "full_artifact_key": 256,
                        "by_seat": 8,
                        "source_item_id": 128,
                        "source_response_id": 128,
                    },
                    binary_bytes={
                        "title": DISCUSSION_EVIDENCE_TITLE_MAX_BYTES,
                        "excerpt": DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES,
                        "source": DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES,
                        "host": DISCUSSION_EVIDENCE_HOST_MAX_BYTES,
                    },
                    uuids=("discussion_id", "starting_session_id", "source_session_id"),
                    integers=(
                        "workspace_id",
                        "ev_num",
                        "artifact_state",
                        "full_byte_len",
                        "round",
                        "created_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_asks" not in existing_tables:
            op.create_table(
                "discussion_asks",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("ask_id", Uuid16(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("hit_limits_mask", sa.SmallInteger(), nullable=False),
                sa.Column("status", sa.SmallInteger(), nullable=False),
                sa.Column("card_elicitation_id", sa.String(128), nullable=True),
                sa.Column("card_expires_at", sa.BigInteger(), nullable=True),
                sa.Column("answer_choice", sa.String(64), nullable=True),
                sa.Column("answer_rounds", sa.Integer(), nullable=True),
                sa.Column("answer_minutes", sa.Integer(), nullable=True),
                sa.Column("answered_at", sa.BigInteger(), nullable=True),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "discussion_id", "ask_id"),
                *_sqlite_checks(
                    "discussion_asks",
                    text_chars={"card_elicitation_id": 128, "answer_choice": 64},
                    uuids=("discussion_id", "ask_id", "starting_session_id"),
                    integers=(
                        "workspace_id",
                        "hit_limits_mask",
                        "status",
                        "card_expires_at",
                        "answer_rounds",
                        "answer_minutes",
                        "answered_at",
                        "created_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_held_inputs" not in existing_tables:
            op.create_table(
                "discussion_held_inputs",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("session_id", Uuid16(), nullable=False),
                sa.Column("seq", sa.BigInteger(), nullable=False),
                sa.Column("input_id", sa.String(128), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("producer_kind", sa.SmallInteger(), nullable=False),
                sa.Column("acting_user_id", sa.String(128), nullable=True),
                sa.Column("event_type", sa.String(64), nullable=False),
                sa.Column(
                    "inline_payload", _binary(DISCUSSION_HELD_INLINE_MAX_BYTES), nullable=True
                ),
                sa.Column("payload_artifact_key", sa.String(256), nullable=True),
                sa.Column("artifact_state", sa.SmallInteger(), nullable=False),
                sa.Column(
                    "producer_context",
                    _binary(DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES),
                    nullable=False,
                ),
                sa.Column("cancel_generation", sa.BigInteger(), nullable=True),
                sa.Column("replay_state", sa.SmallInteger(), nullable=False),
                sa.Column("replay_attempt_id", Uuid16(), nullable=True),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.Column("settled_at", sa.BigInteger(), nullable=True),
                sa.PrimaryKeyConstraint("workspace_id", "session_id", "seq"),
                sa.UniqueConstraint(
                    "workspace_id", "session_id", "input_id", name="uq_discussion_held_inputs_id"
                ),
                *_sqlite_checks(
                    "discussion_held_inputs",
                    text_chars={
                        "input_id": 128,
                        "acting_user_id": 128,
                        "event_type": 64,
                        "payload_artifact_key": 256,
                    },
                    binary_bytes={
                        "inline_payload": DISCUSSION_HELD_INLINE_MAX_BYTES,
                        "producer_context": DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
                    },
                    uuids=("session_id", "discussion_id", "replay_attempt_id"),
                    integers=(
                        "workspace_id",
                        "seq",
                        "producer_kind",
                        "artifact_state",
                        "cancel_generation",
                        "replay_state",
                        "created_at",
                        "settled_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_release_obligations" not in existing_tables:
            op.create_table(
                "discussion_release_obligations",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("session_id", Uuid16(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("focus_state", sa.SmallInteger(), nullable=False),
                sa.Column("fence_generation", sa.BigInteger(), nullable=False),
                sa.Column("join_watermark_seq", sa.BigInteger(), nullable=False),
                sa.Column("drain_cursor_seq", sa.BigInteger(), nullable=False),
                sa.Column("label_sync_needed", sa.Boolean(), nullable=False),
                sa.Column("lease_owner", sa.String(128), nullable=True),
                sa.Column("lease_until", sa.BigInteger(), nullable=True),
                sa.Column("updated_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "session_id"),
                *_sqlite_checks(
                    "discussion_release_obligations",
                    text_chars={"lease_owner": 128},
                    uuids=("session_id", "discussion_id"),
                    integers=(
                        "workspace_id",
                        "focus_state",
                        "fence_generation",
                        "join_watermark_seq",
                        "drain_cursor_seq",
                        "lease_until",
                        "updated_at",
                    ),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_active_starters" not in existing_tables:
            op.create_table(
                "discussion_active_starters",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "starting_session_id"),
                *_sqlite_checks(
                    "discussion_active_starters",
                    uuids=("starting_session_id", "discussion_id"),
                    integers=("workspace_id", "created_at"),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_active_seats" not in existing_tables:
            op.create_table(
                "discussion_active_seats",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("session_id", Uuid16(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "session_id"),
                *_sqlite_checks(
                    "discussion_active_seats",
                    uuids=("session_id", "discussion_id"),
                    integers=("workspace_id", "created_at"),
                ),
            )
            flush_cockroachdb_schema_change()

        if "discussion_late_submissions" not in existing_tables:
            op.create_table(
                "discussion_late_submissions",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False),
                sa.Column("discussion_id", Uuid16(), nullable=False),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("starting_session_id", Uuid16(), nullable=False),
                sa.Column("seat_letter", sa.String(8), nullable=False),
                sa.Column("wake_id", Uuid16(), nullable=True),
                sa.Column("tool_name", sa.String(64), nullable=False),
                sa.Column("reason", sa.String(128), nullable=False),
                sa.Column("payload", _binary(DISCUSSION_LATE_PAYLOAD_MAX_BYTES), nullable=False),
                sa.Column("created_at", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "discussion_id", "id"),
                *_sqlite_checks(
                    "discussion_late_submissions",
                    text_chars={"seat_letter": 8, "tool_name": 64, "reason": 128},
                    binary_bytes={"payload": DISCUSSION_LATE_PAYLOAD_MAX_BYTES},
                    uuids=("discussion_id", "id", "starting_session_id", "wake_id"),
                    integers=("workspace_id", "created_at"),
                ),
            )
            flush_cockroachdb_schema_change()

        inspector = sa.inspect(bind)
        for table_name, indexes in _TABLE_INDEXES:
            existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
            for index_name, columns in indexes:
                if index_name not in existing_indexes:
                    op.create_index(index_name, table_name, columns, unique=False)
                    flush_cockroachdb_schema_change()


def downgrade() -> None:
    """Drop all 11 discussion tables once zero obligations, held inputs, or rows remain."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("discussion_release_obligations"):
        obligations = sa.table(
            "discussion_release_obligations",
            sa.column("session_id"),
        )
        pending = bind.execute(sa.select(obligations.c.session_id).limit(1)).first()
        if pending is not None:
            raise RuntimeError(
                "Discussion release obligations remain present; clear obligations "
                "before downgrading discussion tables."
            )
    if inspector.has_table("discussion_held_inputs"):
        held_inputs = sa.table(
            "discussion_held_inputs",
            sa.column("session_id"),
        )
        held = bind.execute(sa.select(held_inputs.c.session_id).limit(1)).first()
        if held is not None:
            raise RuntimeError(
                "Discussion held inputs remain present; clear held inputs "
                "before downgrading discussion tables."
            )
    if inspector.has_table("discussions"):
        discussions = sa.table("discussions", sa.column("id"))
        populated = bind.execute(sa.select(discussions.c.id).limit(1)).first()
        if populated is not None:
            raise RuntimeError(
                "Discussion records remain present; purge populated discussions "
                "before downgrading discussion tables."
            )
    preflight_deeper_downgrade()

    with sqlite_ddl_savepoint("a99_downgrade"):
        flush_cockroachdb_schema_change()
        existing_tables = set(inspector.get_table_names())
        for table_name, indexes in reversed(_TABLE_INDEXES):
            if table_name not in existing_tables:
                continue
            existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
            for index_name, _ in reversed(indexes):
                if index_name in existing_indexes:
                    op.drop_index(index_name, table_name=table_name)
                    flush_cockroachdb_schema_change()
            op.drop_table(table_name)
            flush_cockroachdb_schema_change()
