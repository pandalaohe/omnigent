"""Tests for attention digests: renderer, unseen logic, partial sources, and sys_digest."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlTaskBoardAttention,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardSource,
)
from omnigent.db.enum_codecs import encode_session_live_status
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import Conversation
from omnigent.inner._acp_omnigent_mcp import (
    _AGY_MCP_CATALOG_BUDGET_BYTES,
    _AGY_TOOL_PRIORITY_TIERS,
    _fit_agy_mcp_catalog,
)
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.task_board_tools import execute_digest_tool
from omnigent.runner.tool_dispatch import should_dispatch_locally
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.attention.digests import (
    MAX_DIGEST_INBOX_BODY_BYTES,
    MAX_DIGEST_SESSION_TEXT_LEN,
    due_occurrence,
    render_digest,
)
from omnigent.server.attention.dispatcher import AttentionDispatcher
from omnigent.server.attention.hub import AttentionHub
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.auth import RESERVED_USER_LOCAL, scope_allows
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.server.task_board.settings import (
    DigestSchedule,
    DigestScope,
    DigestSettings,
    PersonalAttentionSettings,
)
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.tools.builtins.digest import SysDigestTool, validate_digest_arguments
from omnigent.tools.exposure import CORE_TOOLS
from omnigent.tools.manager import ToolManager

_HOST_A = "aaaa0000000000000000000000000001"
_HOST_B = "bbbb0000000000000000000000000002"
_PROJ_1 = "cccc0000000000000000000000000001"
_PROJ_2 = "cccc0000000000000000000000000002"


def _utc(hour: int, minute: int = 0, second: int = 0, day: int = 10) -> float:
    return datetime(2026, 6, day, hour, minute, second, tzinfo=UTC).timestamp()


def _db_uri(tmp_path: Path) -> str:
    uri = f"sqlite:///{tmp_path / 'digests.db'}"
    # Ensure schema exists before standalone stores read/write.
    SqlAlchemyConversationStore(uri)
    return uri


def _build_app(
    uri: str,
    tmp_path: Path,
    *,
    server_config: dict[str, Any] | None = None,
    runner_tunnel_tokens: set[str] | None = None,
) -> Any:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(uri),
        conversation_store=SqlAlchemyConversationStore(uri),
        file_store=SqlAlchemyFileStore(uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
        inbox_item_store=SqlAlchemyInboxItemStore(uri),
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        runner_tunnel_tokens=runner_tunnel_tokens,
        server_config=server_config,
    )


def _make_conv(
    store: SqlAlchemyConversationStore,
    cid: str,
    *,
    host_id: str | None = None,
    runner_id: str | None = None,
    parent_id: str | None = None,
    project_id: str | None = None,
    archived: bool = False,
    labels: dict[str, str] | None = None,
    live_status: str = "idle",
    updated_at: float | None = None,
    pending_elicitation_count: int = 0,
) -> Conversation:
    store.create_conversation(
        kind="sub_agent" if parent_id else "default",
        title=f"Session {cid[:8]}",
        conversation_id=cid,
        host_id=host_id,
        runner_id=runner_id,
        workspace="/opt/work/project" if host_id else None,
        parent_conversation_id=parent_id,
        project_id=project_id,
        labels=labels or {},
    )
    if archived:
        store.update_conversation(cid, archived=True)
    engine = get_or_create_engine(store.storage_location)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_digest_conv")
    with maker("update_conv_fields") as session:
        session.execute(
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == cid)
            .values(
                live_status=encode_session_live_status(live_status),
                pending_elicitation_count=pending_elicitation_count,
            )
        )
        if updated_at is not None:
            session.execute(
                update(SqlConversation)
                .where(SqlConversation.id == cid)
                .values(updated_at=int(updated_at))
            )
    loaded = store.get_conversation(cid)
    assert loaded is not None
    return loaded


def _seed_external_task(
    board: TaskBoardStore,
    owner: str,
    source_id: str,
    uid: str,
    *,
    title: str,
    updated_ts: float,
    progress: str = "in-process",
    progress_updated_ts: float | None = None,
    group_id: str | None = None,
    waiting_on: str | None = None,
    waiting_since_ts: float | None = None,
    worked_by_session: str | None = None,
    item_owner: str | None = None,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "@type": "Task",
        "uid": uid,
        "title": title,
        "updated": utc_text(updated_ts),
        "progress": progress,
    }
    if progress_updated_ts is not None:
        task["progressUpdated"] = utc_text(progress_updated_ts)
    if group_id is not None:
        task["omnigent.ai:group"] = {"id": group_id, "name": f"Project {group_id[:4]}"}
    if waiting_on is not None:
        waiting_obj: dict[str, Any] = {"on": waiting_on}
        if waiting_since_ts is not None:
            waiting_obj["since"] = utc_text(waiting_since_ts)
        task["omnigent.ai:waiting"] = waiting_obj
    if worked_by_session is not None:
        task["omnigent.ai:workedBy"] = [
            {"session": worked_by_session, "from": utc_text(updated_ts)}
        ]
    if item_owner is not None:
        task["omnigent.ai:owner"] = item_owner
    report = parse_report(
        json.dumps(task).encode("utf-8"),
        "application/jscalendar+json",
        TaskBoardLimits(),
    )
    board.write(owner, source_id, report, datetime.fromtimestamp(updated_ts, UTC))
    loaded = board.get_item(owner, source_id, uid)
    assert loaded is not None
    return loaded


def _set_attention_timestamps(
    uri: str,
    owner: str,
    ref: str,
    *,
    star_at: float | None = None,
    updated_at: float | None = None,
    event_time: float | None = None,
    event_kind: str | None = None,
) -> None:
    engine = get_or_create_engine(uri)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_digest_att")
    with maker("backdate_attention") as session:
        att_vals: dict[str, Any] = {}
        if star_at is not None:
            att_vals["star_at"] = star_at
        if updated_at is not None:
            att_vals["updated_at"] = updated_at
        if att_vals:
            session.execute(
                update(SqlTaskBoardAttention)
                .where(
                    SqlTaskBoardAttention.owner_id == owner,
                    SqlTaskBoardAttention.ref == ref,
                )
                .values(**att_vals)
            )
        if event_time is not None:
            stmt = update(SqlTaskBoardAttentionEvent).where(
                SqlTaskBoardAttentionEvent.owner_id == owner,
                SqlTaskBoardAttentionEvent.ref == ref,
            )
            if event_kind is not None:
                stmt = stmt.where(SqlTaskBoardAttentionEvent.kind == event_kind)
            session.execute(stmt.values(time=event_time))


def _set_source_staging(uri: str, owner: str, source_id: str) -> None:
    engine = get_or_create_engine(uri)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_digest_stage")
    with maker("stage_source") as session:
        session.execute(
            update(SqlTaskBoardSource)
            .where(
                SqlTaskBoardSource.owner_id == owner,
                SqlTaskBoardSource.source_id == source_id,
            )
            .values(snapshot_state={"phase": "staging", "version": "v2"})
        )


def _seed_digest_prefs(
    prefs: SqlAlchemyUserPreferencesStore,
    owner: str,
    digests: list[dict[str, Any]],
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    doc: dict[str, Any] = {"digests": digests, **(extra or {})}
    with prefs._write_session("seed_digests") as session:
        prefs._upsert_row(
            session,
            user_id=owner,
            key="settings.attention",
            value=json.dumps(doc),
        )


def test_digest_unseen_logic_across_all_reasons_without_cursors(tmp_path: Path) -> None:
    """With unseen_only, each reason appears iff its start time is strictly after last_run_at."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    convs = SqlAlchemyConversationStore(uri)
    projects = SqlAlchemyProjectStore(uri)
    projects.create(
        name="Alpha",
        project_id=_PROJ_1,
        user_id=RESERVED_USER_LOCAL,
        config={
            "orchestration": {
                "attention": {
                    "stall_after_minutes": 60,
                    "max_nudges": 2,
                    "expected_default_hours": 24,
                }
            }
        },
    )

    worker_sid = uuid.uuid4().hex
    _make_conv(
        convs,
        worker_sid,
        project_id=_PROJ_1,
        live_status="idle",
        updated_at=_utc(6, 0),
    )

    # 1. Starred item: starred at 08:00 (before 09:00 cutoff).
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-star", title="Starred task", updated_ts=_utc(7, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-star", star=1, reason="Top")
    _set_attention_timestamps(
        uri,
        RESERVED_USER_LOCAL,
        "ext/t-star",
        star_at=_utc(8, 0),
        updated_at=_utc(8, 0),
        event_time=_utc(8, 0),
    )

    # 2. Star -1 item: excluded from starred and stalled/stuck, sorted last when watched.
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "ext",
        "t-muted",
        title="Muted task",
        updated_ts=_utc(6, 0),
        group_id=_PROJ_1,
        item_owner=f"session:{worker_sid}",
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-muted", star=-1, reason="Defer", watch=True)
    _set_attention_timestamps(
        uri,
        RESERVED_USER_LOCAL,
        "ext/t-muted",
        star_at=_utc(9, 10),
        updated_at=_utc(9, 10),
        event_time=_utc(9, 10),
    )

    # 3. Watched item: watched at 08:00, then checklist added at 09:15 (after 09:00 cutoff).
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-watch", title="Watched task", updated_ts=_utc(7, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-watch", watch=True)
    _set_attention_timestamps(
        uri,
        RESERVED_USER_LOCAL,
        "ext/t-watch",
        updated_at=_utc(8, 0),
        event_time=_utc(8, 0),
        event_kind="watch",
    )
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "ext/t-watch", "Check PR")
    _set_attention_timestamps(
        uri,
        RESERVED_USER_LOCAL,
        "ext/t-watch",
        updated_at=_utc(9, 15),
        event_time=_utc(9, 15),
        event_kind="check_add",
    )

    # 4. Overdue item: expected_by = 09:30 (crosses overdue AFTER 09:00 cutoff, before 10:00).
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-overdue", title="Overdue task", updated_ts=_utc(7, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-overdue", expected_by=_utc(9, 30))
    _set_attention_timestamps(
        uri, RESERVED_USER_LOCAL, "ext/t-overdue", updated_at=_utc(8, 0), event_time=_utc(8, 0)
    )

    # 5. Stalled & stuck item: last activity 06:00, stall_after=60m (stalled at 07:00),
    # max_nudges=2 -> stuck at 08:00. With cutoff 07:30, stalled is seen but stuck is UNSEEN!
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "ext",
        "t-stuck",
        title="Stuck task",
        updated_ts=_utc(6, 0),
        group_id=_PROJ_1,
        item_owner=f"session:{worker_sid}",
    )

    # 6. Waiting on user since 09:20.
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "ext",
        "t-wait",
        title="Needs approval",
        updated_ts=_utc(9, 20),
        waiting_on="user",
        waiting_since_ts=_utc(9, 20),
    )

    # 7. Closed at 09:40.
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "ext",
        "t-closed",
        title="Finished task",
        updated_ts=_utc(9, 40),
        progress="completed",
        progress_updated_ts=_utc(9, 40),
    )

    all_reasons: list[Any] = [
        "starred",
        "watched",
        "stalled",
        "overdue",
        "waiting_on_me",
        "closed",
        "stuck",
    ]
    digest = DigestSettings(
        id="daily",
        name="Daily digest",
        schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=10", timezone="UTC"),
        include=all_reasons,
        target="user",
        unseen_only=True,
        skip_empty=True,
        last_run_at=_utc(9, 0),
    )

    rendered = render_digest(
        RESERVED_USER_LOCAL,
        digest,
        task_board_store=board,
        conversation_store=convs,
        project_store=projects,
        now=_utc(10, 0),
    )
    by_ref = {entry.ref: entry for entry in rendered.items}

    # Unseen after 09:00: t-watch (check_add 09:15), t-overdue (expected 09:30),
    # t-wait (09:20), t-closed (09:40), t-muted (watch 09:10, NOT starred/stalled/stuck).
    assert "ext/t-star" not in by_ref  # star_at 08:00 <= 09:00
    assert "ext/t-stuck" not in by_ref  # stalled 07:00 and stuck 08:00 both <= 09:00
    assert by_ref["ext/t-watch"].reasons == ("watched",)
    assert by_ref["ext/t-overdue"].reasons == ("overdue",)
    assert by_ref["ext/t-wait"].reasons == ("waiting_on_me",)
    assert by_ref["ext/t-closed"].reasons == ("closed",)
    assert by_ref["ext/t-muted"].reasons == ("watched",)
    # Star -1 item is sorted last.
    assert rendered.items[-1].ref == "ext/t-muted"

    # With cutoff 07:30, t-stuck's stalled (07:00) is seen, but its stuck (08:00) is UNSEEN!
    digest_mid = digest.model_copy(update={"last_run_at": _utc(7, 30)})
    rendered_mid = render_digest(
        RESERVED_USER_LOCAL,
        digest_mid,
        task_board_store=board,
        conversation_store=convs,
        project_store=projects,
        now=_utc(10, 0),
    )
    mid_by_ref = {entry.ref: entry for entry in rendered_mid.items}
    assert mid_by_ref["ext/t-stuck"].reasons == ("stuck",)
    assert "ext/t-star" in mid_by_ref
    # Star +1 item is sorted first.
    assert rendered_mid.items[0].ref == "ext/t-star"

    # With cutoff 10:00 (no changes after 10:00): empty -> would_send is False.
    digest_after = digest.model_copy(update={"last_run_at": _utc(10, 0)})
    rendered_after = render_digest(
        RESERVED_USER_LOCAL,
        digest_after,
        task_board_store=board,
        conversation_store=convs,
        project_store=projects,
        now=_utc(10, 5),
    )
    assert rendered_after.empty is True
    assert rendered_after.would_send is False
    assert rendered_after.items == ()

    # With skip_empty=False, still sends "No matching items."
    digest_no_skip = digest_after.model_copy(update={"skip_empty": False})
    rendered_no_skip = render_digest(
        RESERVED_USER_LOCAL,
        digest_no_skip,
        task_board_store=board,
        conversation_store=convs,
        project_store=projects,
        now=_utc(10, 5),
    )
    assert rendered_no_skip.empty is True
    assert rendered_no_skip.would_send is True
    assert "No matching items." in rendered_no_skip.body_md

    # With unseen_only=False, all matching items appear even with cutoff 10:00.
    digest_all = digest_after.model_copy(update={"unseen_only": False})
    rendered_all = render_digest(
        RESERVED_USER_LOCAL,
        digest_all,
        task_board_store=board,
        conversation_store=convs,
        project_store=projects,
        now=_utc(10, 5),
    )
    all_refs = {entry.ref for entry in rendered_all.items}
    assert {
        "ext/t-star",
        "ext/t-watch",
        "ext/t-overdue",
        "ext/t-stuck",
        "ext/t-wait",
        "ext/t-closed",
    } <= all_refs


def test_digest_snooze_and_snooze_on_activity(tmp_path: Path) -> None:
    """Active snooze suppresses overdue until expiry or activity when snooze_on_activity=True."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-1", title="Snoozed", updated_ts=_utc(8, 0)
    )
    att.set(
        RESERVED_USER_LOCAL,
        "user:local",
        "ext/t-1",
        expected_by=_utc(9, 0),
        snooze_until=_utc(12, 0),
        snooze_on_activity=False,
    )
    _set_attention_timestamps(
        uri, RESERVED_USER_LOCAL, "ext/t-1", updated_at=_utc(8, 30), event_time=_utc(8, 30)
    )
    digest = DigestSettings(
        id="d1",
        name="Overdue check",
        schedule=DigestSchedule(rrule="FREQ=HOURLY", timezone="UTC"),
        include=["overdue"],
        target="user",
        unseen_only=False,
    )
    # Snoozed until 12:00 -> suppressed at 10:00.
    r1 = render_digest(RESERVED_USER_LOCAL, digest, task_board_store=board, now=_utc(10, 0))
    assert r1.empty is True

    # Enable snooze_on_activity and bump item activity after the snooze event -> wakes up!
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-1", snooze_on_activity=True)
    _set_attention_timestamps(
        uri, RESERVED_USER_LOCAL, "ext/t-1", event_time=_utc(8, 30), event_kind="snooze"
    )
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-1", title="Snoozed", updated_ts=_utc(9, 30)
    )
    r2 = render_digest(RESERVED_USER_LOCAL, digest, task_board_store=board, now=_utc(10, 0))
    assert [entry.ref for entry in r2.items] == ["ext/t-1"]


def test_digest_partial_sources_skips_staging_without_failing(tmp_path: Path) -> None:
    """A staging snapshot source is skipped and named in partial, body_md, and session_text."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "committed",
        "c-1",
        title="Committed item",
        updated_ts=_utc(9, 0),
    )
    _seed_external_task(
        board, RESERVED_USER_LOCAL, "staged", "s-1", title="Staging item", updated_ts=_utc(9, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "committed/c-1", star=1, reason="Keep")
    att.set(RESERVED_USER_LOCAL, "user:local", "staged/s-1", star=1, reason="Keep")
    _set_source_staging(uri, RESERVED_USER_LOCAL, "staged")

    digest = DigestSettings(
        id="d-partial",
        name="Partial check",
        schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9", timezone="UTC"),
        include=["starred"],
        target="user",
        unseen_only=False,
    )
    rendered = render_digest(RESERVED_USER_LOCAL, digest, task_board_store=board, now=_utc(10, 0))
    assert [entry.ref for entry in rendered.items] == ["committed/c-1"]
    assert rendered.partial == ("staged",)
    assert "staged" in rendered.body_md
    assert "staged" in rendered.session_text


def test_digest_scope_projects_sources_and_session_kind(tmp_path: Path) -> None:
    """scope.projects, scope.sources, and session_kind filter items and sessions accurately."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    convs = SqlAlchemyConversationStore(uri)

    root_sid = uuid.uuid4().hex
    child_sid = uuid.uuid4().hex
    _make_conv(convs, root_sid, project_id=_PROJ_1, updated_at=_utc(9, 0))
    _make_conv(convs, child_sid, parent_id=root_sid, project_id=_PROJ_1, updated_at=_utc(9, 0))

    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "src-a",
        "r-1",
        title="Root task",
        updated_ts=_utc(9, 0),
        group_id=_PROJ_1,
        item_owner=f"session:{root_sid}",
    )
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "src-a",
        "c-1",
        title="Child task",
        updated_ts=_utc(9, 0),
        group_id=_PROJ_1,
        item_owner=f"session:{child_sid}",
    )
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "src-b",
        "o-1",
        title="Other project",
        updated_ts=_utc(9, 0),
        group_id=_PROJ_2,
        item_owner=f"session:{root_sid}",
    )
    for ref in (
        "src-a/r-1",
        "src-a/c-1",
        "src-b/o-1",
        f"session:{root_sid}",
        f"session:{child_sid}",
    ):
        att.set(RESERVED_USER_LOCAL, "user:local", ref, watch=True)

    base = DigestSettings(
        id="scope",
        name="Scoped",
        schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9", timezone="UTC"),
        include=["watched"],
        target="user",
        unseen_only=False,
    )

    root_only = base.model_copy(
        update={"session_kind": "root", "scope": DigestScope(projects=[_PROJ_1])}
    )
    r_root = render_digest(
        RESERVED_USER_LOCAL,
        root_only,
        task_board_store=board,
        conversation_store=convs,
        now=_utc(10, 0),
    )
    assert {e.ref for e in r_root.items} == {"src-a/r-1", f"session:{root_sid}"}

    child_only = base.model_copy(
        update={"session_kind": "child", "scope": DigestScope(projects=[_PROJ_1])}
    )
    r_child = render_digest(
        RESERVED_USER_LOCAL,
        child_only,
        task_board_store=board,
        conversation_store=convs,
        now=_utc(10, 0),
    )
    assert {e.ref for e in r_child.items} == {"src-a/c-1", f"session:{child_sid}"}

    source_only = base.model_copy(update={"scope": DigestScope(sources=["src-b"])})
    r_src = render_digest(
        RESERVED_USER_LOCAL,
        source_only,
        task_board_store=board,
        conversation_store=convs,
        now=_utc(10, 0),
    )
    assert {e.ref for e in r_src.items} == {"src-b/o-1"}


def test_digest_body_md_12kb_cap_and_session_text_1000_char_cap(tmp_path: Path) -> None:
    """Large digests stay <= 12 KB UTF-8 for Inbox and <= 1000 chars for wakes with '+N more'."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    for i in range(120):
        uid = f"item-{i:03d}"
        # Multi-byte UTF-8 characters exercise UTF-8 byte boundary truncation.
        _seed_external_task(
            board,
            RESERVED_USER_LOCAL,
            "bulk",
            uid,
            title=f"任务标题-{i:03d}-" + ("长内容" * 45),
            updated_ts=_utc(9, 0) + i,
        )
        att.set(RESERVED_USER_LOCAL, "user:local", f"bulk/{uid}", star=1, reason="Priority")

    digest = DigestSettings(
        id="huge",
        name="Huge digest",
        schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9", timezone="UTC"),
        include=["starred"],
        target="user",
        unseen_only=False,
        max_items=120,
    )
    rendered = render_digest(RESERVED_USER_LOCAL, digest, task_board_store=board, now=_utc(10, 0))
    assert rendered.total_matched == 120
    assert len(rendered.body_md.encode("utf-8")) <= MAX_DIGEST_INBOX_BODY_BYTES
    assert rendered.truncated_count > 0
    assert f"+{rendered.truncated_count} more" in rendered.body_md
    assert len(rendered.session_text) <= MAX_DIGEST_SESSION_TEXT_LEN
    assert "more)" in rendered.session_text

    # Also verify max_items truncation adds +N more even when well under 12 KB.
    small_cap = digest.model_copy(update={"max_items": 5})
    rendered_small = render_digest(
        RESERVED_USER_LOCAL, small_cap, task_board_store=board, now=_utc(10, 0)
    )
    assert len(rendered_small.items) == 5
    assert rendered_small.truncated_count == 115
    assert "+115 more" in rendered_small.body_md


@pytest.mark.asyncio
async def test_eleven_user_digests_all_arrive_under_system_cap_and_respect_quiet_hours(
    tmp_path: Path,
) -> None:
    """11 user digests arrive as system Inbox items (not capped at 10) and respect quiet hours."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    convs = SqlAlchemyConversationStore(uri)
    inbox = SqlAlchemyInboxItemStore(uri)
    prefs = SqlAlchemyUserPreferencesStore(uri)

    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-1", title="Important work", updated_ts=_utc(7, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-1", star=1, reason="Top")

    digest_defs = [
        DigestSettings(
            id=f"d-{i:02d}",
            name=f"Digest {i:02d}",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9", timezone="UTC"),
            include=["starred"],
            target="user",
            unseen_only=False,
            next_run_at=_utc(9, 0),
        ).model_dump()
        for i in range(11)
    ]
    _seed_digest_prefs(
        prefs,
        RESERVED_USER_LOCAL,
        digest_defs,
        extra={
            "quiet_hours": {"enabled": True, "start": "22:00", "end": "08:00"},
            "timezone": "UTC",
        },
    )

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=convs,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=prefs,
        task_board_store=board,
        true_state=AsyncMock(return_value=("idle", True)),
        post_event=AsyncMock(return_value={"forwarded": True}),
    )

    # Move one digest into quiet hours (07:30): held until 08:00.
    prefs.update_digest_runtime(RESERVED_USER_LOCAL, "d-00", next_run_at=_utc(7, 30))
    stats_quiet = await dispatcher.tick(_utc(7, 30))
    assert stats_quiet["digests_run"] == 0
    items_q, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=50)
    assert items_q == []

    # At 09:00 (outside quiet hours): all 11 digests fire and arrive in Inbox as system items.
    stats_run = await dispatcher.tick(_utc(9, 0))
    assert stats_run["digests_run"] == 11
    items, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=50)
    assert len(items) == 11
    assert all(item.origin == "system" for item in items)
    assert all(item.source_session_id is None and item.agent_id is None for item in items)

    # Running a second tick immediately produces zero duplicates (next_run_at advanced).
    stats_again = await dispatcher.tick(_utc(9, 1))
    assert stats_again["digests_run"] == 0
    items_after, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=50)
    assert len(items_after) == 11


@pytest.mark.asyncio
async def test_session_and_coordinator_digests_deliver_through_hub_and_handle_dead_targets(
    tmp_path: Path,
) -> None:
    """Session & coordinator digests flow through AttentionHub; archived targets move or pause."""
    uri = _db_uri(tmp_path)
    board = TaskBoardStore(uri)
    att = AttentionStore(uri, board=board)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    convs = SqlAlchemyConversationStore(uri)
    projects = SqlAlchemyProjectStore(uri)
    inbox = SqlAlchemyInboxItemStore(uri)
    prefs = SqlAlchemyUserPreferencesStore(uri)

    # 1. Live session on host A; 2. Archived session with successor; 3. Dead session;
    # 4. Project coordinator (archived -> successor); 5. Project with no coordinator.
    live_sid = uuid.uuid4().hex
    old_sid = uuid.uuid4().hex
    succ_sid = uuid.uuid4().hex
    dead_sid = uuid.uuid4().hex
    coord_old = uuid.uuid4().hex
    coord_new = uuid.uuid4().hex

    _make_conv(convs, live_sid, host_id=_HOST_A)
    _make_conv(convs, succ_sid, host_id=_HOST_A)
    _make_conv(
        convs, old_sid, host_id=_HOST_A, archived=True, labels={"omnigent.succeeded_by": succ_sid}
    )
    _make_conv(convs, dead_sid, host_id=_HOST_A, archived=True)
    _make_conv(convs, coord_new, host_id=_HOST_A)
    _make_conv(
        convs,
        coord_old,
        host_id=_HOST_A,
        archived=True,
        labels={"omnigent.succeeded_by": coord_new},
    )

    projects.create(
        name="Proj1",
        project_id=_PROJ_1,
        user_id=RESERVED_USER_LOCAL,
        config={"orchestration": {"attention": {"coordinator_session_id": coord_old}}},
    )
    projects.create(
        name="Proj2",
        project_id=_PROJ_2,
        user_id=RESERVED_USER_LOCAL,
        config={},
    )

    _seed_external_task(
        board, RESERVED_USER_LOCAL, "ext", "t-1", title="Ship D", updated_ts=_utc(8, 0)
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "ext/t-1", star=1, reason="Focus")

    digests = [
        DigestSettings(
            id="d-live",
            name="Live wake",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=10", timezone="UTC"),
            include=["starred"],
            target=f"session:{live_sid}",
            unseen_only=False,
            next_run_at=_utc(9, 10),
        ).model_dump(),
        DigestSettings(
            id="d-move",
            name="Moved wake",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone="UTC"),
            include=["starred"],
            target=f"session:{old_sid}",
            unseen_only=False,
            next_run_at=_utc(9, 0),
        ).model_dump(),
        DigestSettings(
            id="d-dead",
            name="Dead wake",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone="UTC"),
            include=["starred"],
            target=f"session:{dead_sid}",
            unseen_only=False,
            next_run_at=_utc(9, 0),
        ).model_dump(),
        DigestSettings(
            id="d-coord",
            name="Coord wake",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone="UTC"),
            include=["starred"],
            target=f"coordinator:{_PROJ_1}",
            unseen_only=False,
            next_run_at=_utc(9, 0),
        ).model_dump(),
        DigestSettings(
            id="d-nocoord",
            name="No coord",
            schedule=DigestSchedule(rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone="UTC"),
            include=["starred"],
            target=f"coordinator:{_PROJ_2}",
            unseen_only=False,
            next_run_at=_utc(9, 0),
        ).model_dump(),
    ]
    _seed_digest_prefs(prefs, RESERVED_USER_LOCAL, digests)

    posted: list[tuple[str, str]] = []

    async def fake_post(
        request: Any, session_id: str, body: Any, acting_user_id: str
    ) -> dict[str, Any]:
        posted.append((session_id, body.data["content"][0]["text"]))
        return {"forwarded": True}

    # Replica B owns only host B -> skips all host A digests.
    dispatcher_b = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=convs,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=prefs,
        task_board_store=board,
        project_store=projects,
        true_state=AsyncMock(return_value=("idle", True)),
        post_event=fake_post,
        owned_hosts=AsyncMock(side_effect=lambda keys: {k for k in keys if k == _HOST_B}),
    )
    stats_b = await dispatcher_b.tick(_utc(9, 15))
    assert stats_b["digests_run"] == 0
    assert posted == []

    # Replica A owns host A and hostless ("0") targets.
    dispatcher_a = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=convs,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=prefs,
        task_board_store=board,
        project_store=projects,
        true_state=AsyncMock(return_value=("idle", True)),
        post_event=fake_post,
        owned_hosts=AsyncMock(side_effect=lambda keys: {k for k in keys if k in {_HOST_A, "0"}}),
    )
    stats_a = await dispatcher_a.tick(_utc(9, 15))
    # d-live (09:10 -> windowed to 09:30), d-move (09:00 -> delivered now to succ_sid),
    # d-coord (09:00 -> delivered now to coord_new); d-dead and d-nocoord paused with Inbox lines.
    assert stats_a["digests_run"] == 3
    delivered_sids = {sid for sid, _ in posted}
    assert delivered_sids == {succ_sid, coord_new}

    # d-live is queued in the hub for the 09:30 window!
    pending_live = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{live_sid}", states={"pending"}
    )
    assert len(pending_live) == 1
    assert pending_live[0].kind == "digest"
    assert pending_live[0].window_at == _utc(9, 30)

    # At 09:30, d-live delivers through the hub.
    await dispatcher_a.tick(_utc(9, 30))
    assert any(sid == live_sid and "Live wake" in text for sid, text in posted)

    # Verify stored preferences: d-move moved to succ_sid; d-dead & d-nocoord paused.
    saved = PersonalAttentionSettings.model_validate(
        prefs.get(RESERVED_USER_LOCAL)["settings"]["attention"]  # type: ignore[index]
    )
    by_id = {d.id: d for d in saved.digests}
    assert by_id["d-move"].target == f"session:{succ_sid}"
    assert by_id["d-dead"].paused is True
    assert by_id["d-nocoord"].paused is True
    assert by_id["d-coord"].target == f"coordinator:{_PROJ_1}"

    # Exactly two dead-target Inbox notices (d-dead and d-nocoord).
    inbox_items, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=20)
    assert len(inbox_items) == 2
    assert all(item.origin == "system" for item in inbox_items)
    assert all("Digest paused" in item.title for item in inbox_items)


@pytest.mark.asyncio
async def test_digest_preview_route_and_sys_digest_tool_root_vs_child(tmp_path: Path) -> None:
    """End-to-end REST preview + sys_digest tool: CRUD, child 403 refusal, read-only preview."""
    uri = _db_uri(tmp_path)
    runner_token = "test-digest-runner-token"
    app = _build_app(uri, tmp_path, runner_tunnel_tokens={runner_token})
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore(uri, board=board)
    convs: SqlAlchemyConversationStore = app.state.conversation_store
    inbox: SqlAlchemyInboxItemStore = app.state.inbox_item_store

    runner_id = token_bound_runner_id(runner_token)
    root_sid = uuid.uuid4().hex
    child_sid = uuid.uuid4().hex
    _make_conv(convs, root_sid, runner_id=runner_id)
    _make_conv(convs, child_sid, parent_id=root_sid, runner_id=runner_id)

    _seed_external_task(
        board, RESERVED_USER_LOCAL, "good", "g-1", title="Ship digest", updated_ts=_utc(9, 0)
    )
    _seed_external_task(
        board,
        RESERVED_USER_LOCAL,
        "staging-src",
        "s-1",
        title="Staged item",
        updated_ts=_utc(9, 0),
    )
    att.set(RESERVED_USER_LOCAL, "user:local", "good/g-1", star=1, reason="Important")
    att.set(RESERVED_USER_LOCAL, "user:local", "staging-src/s-1", star=1, reason="Staged")
    _set_source_staging(uri, RESERVED_USER_LOCAL, "staging-src")

    digest_payload = {
        "id": "morning",
        "name": "Morning brief",
        "schedule": {"rrule": "FREQ=DAILY;BYHOUR=9", "timezone": "UTC"},
        "include": ["starred"],
        "target": "user",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: runner_token},
    ) as client:
        # No auto-created default digest.
        listed0 = json.loads(
            await execute_digest_tool(
                {"action": "list"}, server_client=client, conversation_id=root_sid
            )
        )
        assert listed0 == {"digests": []}

        # Child session is refused on upsert (403) and delete (403, even for absent id).
        child_upsert = json.loads(
            await execute_digest_tool(
                {"action": "upsert", "digest": digest_payload},
                server_client=client,
                conversation_id=child_sid,
            )
        )
        assert child_upsert["status_code"] == 403

        child_del_missing = json.loads(
            await execute_digest_tool(
                {"action": "delete", "id": "does-not-exist"},
                server_client=client,
                conversation_id=child_sid,
            )
        )
        assert child_del_missing["status_code"] == 403

        # Root session upserts -> sets updated_actor, computes next_run_at, posts Inbox notice.
        upserted = json.loads(
            await execute_digest_tool(
                {"action": "upsert", "digest": digest_payload},
                server_client=client,
                conversation_id=root_sid,
            )
        )
        assert "digest" in upserted, upserted
        assert upserted["digest"]["id"] == "morning"
        assert upserted["digest"]["updated_actor"] == f"session:{root_sid}"
        assert upserted["digest"]["last_run_at"] is None
        assert upserted["digest"]["next_run_at"] is not None

        notices, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=10)
        assert len(notices) == 1
        assert notices[0].origin == "system"
        assert "Attention settings changed" in notices[0].title

        # Preview by id (root and child allowed) renders without mutating last_run_at or Inbox.
        preview_child = json.loads(
            await execute_digest_tool(
                {"action": "preview", "id": "morning"},
                server_client=client,
                conversation_id=child_sid,
            )
        )
        assert preview_child["digest_id"] == "morning"
        assert preview_child["item_count"] == 1
        assert preview_child["partial"] == ["staging-src"]
        assert "good/g-1" in preview_child["body_md"]
        assert "staging-src" in preview_child["body_md"]

        # Preview did NOT write to Inbox or mutate last_run_at.
        notices_after_preview, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=10)
        assert len(notices_after_preview) == 1
        listed1 = json.loads(
            await execute_digest_tool(
                {"action": "list"}, server_client=client, conversation_id=root_sid
            )
        )
        assert listed1["digests"][0]["last_run_at"] is None

        # Preview inline draft digest without saving.
        draft_preview = json.loads(
            await execute_digest_tool(
                {
                    "action": "preview",
                    "digest": {**digest_payload, "id": "draft-1", "name": "Draft"},
                },
                server_client=client,
                conversation_id=root_sid,
            )
        )
        assert draft_preview["digest_id"] == "draft-1"
        assert draft_preview["name"] == "Draft"

        # Direct REST POST /v1/me/digests/preview?id=missing -> 404; no id or body -> 422.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as user_client:
            resp_404 = await user_client.post("/v1/me/digests/preview", params={"id": "missing"})
            assert resp_404.status_code == 404
            resp_422 = await user_client.post("/v1/me/digests/preview")
            assert resp_422.status_code == 422
            resp_ok = await user_client.post("/v1/me/digests/preview", params={"id": "morning"})
            assert resp_ok.status_code == 200
            assert resp_ok.json()["item_count"] == 1

        # Child session still refused deleting existing digest (403).
        child_del_existing = json.loads(
            await execute_digest_tool(
                {"action": "delete", "id": "morning"},
                server_client=client,
                conversation_id=child_sid,
            )
        )
        assert child_del_existing["status_code"] == 403

        # Root deletes missing -> 404 (and writes no extra Inbox notice).
        root_del_missing = json.loads(
            await execute_digest_tool(
                {"action": "delete", "id": "missing"},
                server_client=client,
                conversation_id=root_sid,
            )
        )
        assert root_del_missing["status_code"] == 404
        notices_after_miss, _ = inbox.list_for_user(RESERVED_USER_LOCAL, limit=10)
        assert len(notices_after_miss) == 1

        # Root deletes existing -> succeeds and clears digests list.
        deleted = json.loads(
            await execute_digest_tool(
                {"action": "delete", "id": "morning"},
                server_client=client,
                conversation_id=root_sid,
            )
        )
        assert deleted == {"deleted": "morning", "digests": []}


@pytest.mark.asyncio
async def test_digest_preview_hidden_when_hub_gate_disabled_and_denied_for_tasks_key(
    tmp_path: Path,
) -> None:
    """When attention_hub gate is off, preview returns 404; tasks API key cannot access digests."""
    assert scope_allows("tasks", "POST", "/v1/me/digests/preview") is False
    assert scope_allows("tasks", "PATCH", "/v1/me/preferences/attention") is False

    uri = _db_uri(tmp_path)
    app = _build_app(uri, tmp_path, server_config={"attention_hub": False})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/v1/me/digests/preview", params={"id": "any"})
        assert resp.status_code == 404


def test_sys_digest_registration_validation_and_agy_catalog_tier() -> None:
    """sys_digest registers under task_board, validates strictly, and sits in optional AGY tier."""
    spec_on = AgentSpec(spec_version=1, skills_filter="none", tool_groups=ToolGroupsConfig())
    spec_off = AgentSpec(
        spec_version=1, skills_filter="none", tool_groups=ToolGroupsConfig(task_board=False)
    )
    names_on = {s["function"]["name"] for s in ToolManager(spec_on).get_tool_schemas()}
    names_off = {s["function"]["name"] for s in ToolManager(spec_off).get_tool_schemas()}
    assert "sys_digest" in names_on
    assert "sys_digest" not in names_off
    assert should_dispatch_locally("sys_digest", spec_on) is True
    assert "sys_digest" not in CORE_TOOLS

    # Validation checks.
    assert validate_digest_arguments({"action": "list"}) == "list"
    assert validate_digest_arguments({"action": "preview", "id": "morning"}) == "preview"
    with pytest.raises(ValueError, match="Invalid digest"):
        validate_digest_arguments(
            {
                "action": "upsert",
                "digest": {
                    "id": "bad-rrule",
                    "name": "Bad",
                    "schedule": {"rrule": "NOT_AN_RRULE", "timezone": "UTC"},
                    "include": ["starred"],
                    "target": "user",
                },
            }
        )
    with pytest.raises(ValueError, match="Invalid digest"):
        validate_digest_arguments(
            {
                "action": "upsert",
                "digest": {
                    "id": "dup",
                    "name": "Dup",
                    "schedule": {"rrule": "FREQ=DAILY", "timezone": "UTC"},
                    "include": ["starred", "starred"],
                    "target": "user",
                },
            }
        )

    # AGY catalog tier: optional settings tier beside sys_keep_warm_* and sys_schedule, not core.
    last_tier = _AGY_TOOL_PRIORITY_TIERS[-1]
    assert "sys_digest" in last_tier.patterns
    assert "sys_schedule" in last_tier.patterns
    assert last_tier.core is False

    # Under catalog byte pressure, adding sys_digest must not evict core tools or exceed budget.
    core_tools = [
        {
            "name": "sys_session_list",
            "description": "Core tool " + ("x" * 200),
            "inputSchema": {"type": "object"},
        },
        {
            "name": "sys_read_inbox",
            "description": "Core inbox " + ("y" * 200),
            "inputSchema": {"type": "object"},
        },
    ]
    digest_schema = SysDigestTool().get_schema()["function"]
    mcp_tools = [
        *core_tools,
        {
            "name": digest_schema["name"],
            "description": digest_schema["description"],
            "inputSchema": digest_schema["parameters"],
        },
        *[
            {"name": f"ext__tool_{i}", "description": "d" * 600, "inputSchema": {"type": "object"}}
            for i in range(95)
        ],
    ]
    fitted = _fit_agy_mcp_catalog(mcp_tools)
    fitted_names = {t["name"] for t in fitted}
    assert {"sys_session_list", "sys_read_inbox"} <= fitted_names
    wire_bytes = len(json.dumps({"tools": fitted}, separators=(",", ":")).encode("utf-8"))
    assert wire_bytes <= _AGY_MCP_CATALOG_BUDGET_BYTES


def test_due_occurrence_collapses_missed_runs_and_skips_paused() -> None:
    """Missed occurrences during downtime collapse to the latest <= now; paused returns None."""
    digest = DigestSettings(
        id="hourly",
        name="Hourly",
        schedule=DigestSchedule(rrule="FREQ=HOURLY", timezone="UTC"),
        include=["starred"],
        target="user",
        next_run_at=_utc(9, 0),
    )
    assert due_occurrence(digest, _utc(8, 59)) is None
    assert due_occurrence(digest, _utc(9, 0)) == _utc(9, 0)
    # After 3 hours offline, collapses to 12:00 (not 09:00).
    assert due_occurrence(digest, _utc(12, 15)) == _utc(12, 0)
    assert due_occurrence(digest.model_copy(update={"paused": True}), _utc(12, 15)) is None
