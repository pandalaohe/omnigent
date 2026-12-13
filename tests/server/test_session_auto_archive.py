"""Idle session auto-archive: exclusions under lock, the sweep, and the preview."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, update

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlDetachedCard,
    SqlScheduledTask,
    SqlScheduledTaskRun,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import (
    encode_scheduled_task_run_status,
    encode_scheduled_task_state,
    encode_session_live_status,
)
from omnigent.db.utils import generate_agent_id, get_or_create_engine
from omnigent.server.routes._sessions.common import (
    _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE,
    _ARCHIVE_REASON_LABEL_KEY,
    _ARCHIVED_BY_AUTO_ARCHIVE,
    _ARCHIVED_BY_LABEL_KEY,
    _KEEP_WARM_LABEL_KEY,
)
from omnigent.server.session_auto_archive import PROVENANCE_LABELS, SessionAutoArchive
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    ARTIFACT_LINK_KEY_LABEL,
    FAMILY_PIN_LABEL_PREFIX,
    PINNED_LABEL_KEY,
    RETAIN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_DAY = 86_400
_NOW = int(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC).timestamp())
_OLD = _NOW - 30 * _DAY


@pytest.fixture
def env(
    app: FastAPI, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    config: dict[str, object] = {
        "session_auto_archive_days": 7,
        "session_auto_archive_child_days": 7,
    }
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: config)
    monkeypatch.setattr("omnigent.server.session_auto_archive._sleep", _instant_sleep)
    # Admin overrides live under the data dir; keep them inside this test.
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="auto-archive-agent", bundle_location="test:///bundle")
    job = SessionAutoArchive(store, data_dir=tmp_path, clock=lambda: _NOW)
    return SimpleNamespace(
        app=app,
        store=store,
        job=job,
        agent_id=agent_id,
        config=config,
        engine=get_or_create_engine(db_uri),
        tmp_path=tmp_path,
    )


async def _instant_sleep(_seconds: float) -> None:
    """Yield without waiting so pacing never slows a test."""


def _age(env: SimpleNamespace, session_id: str, **values: object) -> None:
    with env.engine.begin() as connection:
        connection.execute(
            update(SqlConversation)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == session_id,
            )
            .values(**values)
        )


def _meta(env: SimpleNamespace, session_id: str, **values: object) -> None:
    with env.engine.begin() as connection:
        connection.execute(
            update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == session_id,
            )
            .values(**values)
        )


def _label(env: SimpleNamespace, session_id: str, key: str, value: str) -> None:
    """Write a server-owned label the store's public API refuses from a client."""
    with env.engine.begin() as connection:
        connection.execute(
            insert(SqlConversationLabel).values(
                workspace_id=current_workspace_id(),
                conversation_id=session_id,
                key=key,
                value=value,
                updated_at=_NOW,
            )
        )


def _idle(env: SimpleNamespace, *session_ids: str) -> None:
    for session_id in session_ids:
        _age(env, session_id, updated_at=_OLD)


def _conversation(env: SimpleNamespace, session_id: str):
    conversation = env.store.get_conversation(session_id)
    assert conversation is not None
    return conversation


# -- store: the conditional archive ---------------------------------------


async def test_archives_idle_session_with_provenance(env: SimpleNamespace) -> None:
    """An idle session gets the ordinary archive transition plus its provenance."""
    session = env.store.create_conversation(title="idle")
    _idle(env, session.id)

    outcome = env.store.archive_conversation_if_idle(
        session.id, idle_before=_NOW - 7 * _DAY, now=_NOW, provenance=PROVENANCE_LABELS
    )

    assert outcome == "archived"
    conversation = _conversation(env, session.id)
    assert conversation.archived is True
    assert conversation.labels[_ARCHIVE_REASON_LABEL_KEY] == _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE
    assert conversation.labels[_ARCHIVED_BY_LABEL_KEY] == _ARCHIVED_BY_AUTO_ARCHIVE
    assert conversation.labels[ARCHIVED_AT_LABEL_KEY] == str(_NOW)
    assert conversation.updated_at == _NOW
    with workspace_scope(current_workspace_id()):
        row = (
            env.engine.connect()
            .execute(SqlConversation.__table__.select().where(SqlConversation.id == session.id))
            .one()
        )
    assert row.archived_at == _NOW
    # No teardown was requested: nothing will delete a worktree or close a CLI.
    assert row.archive_close_requested_revision is None
    assert row.archive_revision == 1


async def test_archives_revokes_artifact_link(env: SimpleNamespace) -> None:
    """The archive transition drops the artifact-link key like any other archive."""
    session = env.store.create_conversation(title="linked")
    env.store.set_labels(session.id, {ARTIFACT_LINK_KEY_LABEL: "secret"})
    _idle(env, session.id)

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )
    assert ARTIFACT_LINK_KEY_LABEL not in _conversation(env, session.id).labels


async def test_not_idle_and_already_archived_and_missing(env: SimpleNamespace) -> None:
    """The idle cutoff and the archived flag are rechecked, not trusted from the scan."""
    fresh = env.store.create_conversation(title="fresh")
    _aging = env.store.create_conversation(title="just under")
    _age(env, _aging.id, updated_at=_NOW - 60)
    archived = env.store.create_conversation(title="done")
    _idle(env, archived.id)
    env.store.update_conversation(archived.id, archived=True)

    assert (
        env.store.archive_conversation_if_idle(fresh.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "not_idle"
    )
    assert (
        env.store.archive_conversation_if_idle(_aging.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "not_idle"
    )
    assert (
        env.store.archive_conversation_if_idle(archived.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "already_archived"
    )
    assert (
        env.store.archive_conversation_if_idle(
            "0123456789abcdef0123456789abcdef",
            idle_before=_NOW - 7 * _DAY,
            now=_NOW,
        )
        == "not_found"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("live_status", encode_session_live_status("running")),
        ("live_status", encode_session_live_status("waiting")),
        ("background_work_running", True),
    ],
)
async def test_busy_metadata_blocks_archive(
    env: SimpleNamespace, field: str, value: object
) -> None:
    """A running or waiting turn and live background work always win."""
    session = env.store.create_conversation(title="busy")
    _idle(env, session.id)
    _meta(env, session.id, **{field: value})

    assert env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW) == "busy"
    assert _conversation(env, session.id).archived is False


async def test_pending_elicitation_count_blocks_archive(env: SimpleNamespace) -> None:
    """A stored outstanding approval count keeps the session in the list."""
    session = env.store.create_conversation(title="waiting on you")
    _idle(env, session.id)
    _meta(env, session.id, pending_elicitation_count=1)

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "pending_prompt"
    )


@pytest.mark.parametrize("state", ["pending", "answered"])
async def test_detached_card_blocks_archive(env: SimpleNamespace, state: str) -> None:
    """A durable card that is open or still owed a verdict keeps the session."""
    session = env.store.create_conversation(title="card")
    _idle(env, session.id)
    with env.engine.begin() as connection:
        connection.execute(
            insert(SqlDetachedCard).values(
                workspace_id=current_workspace_id(),
                elicitation_id="elicit-1",
                session_id=session.id,
                kind="approval",
                state=state,
                mirror=False,
                params="{}",
                payload="{}",
                created_at=_NOW - 60,
                expires_at=_NOW + 600,
            )
        )

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "pending_prompt"
    )


@pytest.mark.parametrize("wake_field", ["next_wake_at", "liveness_pending_wake_at"])
async def test_future_wake_blocks_archive(env: SimpleNamespace, wake_field: str) -> None:
    """A durable wake in the future is work the session still owes."""
    session = env.store.create_conversation(title="wake")
    _idle(env, session.id)
    _meta(env, session.id, **{wake_field: float(_NOW + 60)})

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "scheduled_or_timer"
    )
    _meta(env, session.id, **{wake_field: float(_NOW - 60)})
    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )


async def test_scheduled_task_bind_blocks_archive(env: SimpleNamespace) -> None:
    """A continue-mode target and a template source both keep the session."""
    by_session = env.store.create_conversation(title="continue target")
    by_source = env.store.create_conversation(title="template source")
    _idle(env, by_session.id, by_source.id)
    with env.engine.begin() as connection:
        connection.execute(
            insert(SqlScheduledTask).values(
                id="11111111111111111111111111111111",
                workspace_id=current_workspace_id(),
                name="nightly",
                prompt="go",
                agent_id="cd" * 16,
                rrule="FREQ=DAILY",
                timezone="UTC",
                state=encode_scheduled_task_state("paused"),
                session_id=by_session.id,
                next_run_at=_NOW + _DAY,
                created_at=_NOW - _DAY,
                updated_at=_NOW - _DAY,
            )
        )
        connection.execute(
            insert(SqlScheduledTask).values(
                id="22222222222222222222222222222222",
                workspace_id=current_workspace_id(),
                name="template",
                prompt="go",
                agent_id="cd" * 16,
                rrule="FREQ=DAILY",
                timezone="UTC",
                state=encode_scheduled_task_state("active"),
                source_session_id=by_source.id,
                next_run_at=_NOW + _DAY,
                created_at=_NOW - _DAY,
                updated_at=_NOW - _DAY,
            )
        )

    assert (
        env.store.archive_conversation_if_idle(by_session.id, idle_before=_NOW, now=_NOW)
        == "scheduled_or_timer"
    )
    # A template source stays live: archiving it would put it in front of cold
    # retention, and a fire whose source was packed pauses the automation.
    assert (
        env.store.archive_conversation_if_idle(by_source.id, idle_before=_NOW, now=_NOW)
        == "scheduled_or_timer"
    )


async def test_running_scheduled_run_blocks_archive(env: SimpleNamespace) -> None:
    """A run in flight is work the session is doing right now."""
    session = env.store.create_conversation(title="running run")
    _idle(env, session.id)
    with env.engine.begin() as connection:
        connection.execute(
            insert(SqlScheduledTaskRun).values(
                id="33333333333333333333333333333333",
                workspace_id=current_workspace_id(),
                scheduled_task_id="44444444444444444444444444444444",
                conversation_id=session.id,
                status=encode_scheduled_task_run_status("running"),
                scheduled_at=_NOW - 60,
            )
        )

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "scheduled_or_timer"
    )


@pytest.mark.parametrize(
    "key",
    [PINNED_LABEL_KEY, f"{PINNED_LABEL_KEY}.alice", f"{FAMILY_PIN_LABEL_PREFIX}alice"],
)
async def test_pin_labels_block_archive(env: SimpleNamespace, key: str) -> None:
    """Any user's pin or family pin is permanent, and the sweep never strips it."""
    session = env.store.create_conversation(title="pinned")
    _idle(env, session.id)
    if key.startswith(FAMILY_PIN_LABEL_PREFIX):
        _label(env, session.id, key, "1")
    else:
        env.store.set_labels(session.id, {key: "1"})

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW) == "pinned"
    )
    assert _conversation(env, session.id).labels[key] == "1"


async def test_retain_label_blocks_archive(env: SimpleNamespace) -> None:
    """``omnigent.retain`` is the explicit opt-out for an unpinned session."""
    session = env.store.create_conversation(title="keep")
    _idle(env, session.id)
    env.store.set_labels(session.id, {RETAIN_LABEL_KEY: "1"})

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW) == "pinned"
    )


async def test_active_keep_warm_episode_blocks_archive(env: SimpleNamespace) -> None:
    """A session the keep-warm sweeper is warming must not vanish mid-episode."""
    session = env.store.create_conversation(title="warm")
    _idle(env, session.id)
    env.store.set_labels(session.id, {_KEEP_WARM_LABEL_KEY: '{"s":"w","t":1}'})

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "keep_warm"
    )
    # An episode that already went cold but still has a ping attempt outstanding
    # is also active work: the attempt can land as a real turn.
    env.store.set_labels(session.id, {_KEEP_WARM_LABEL_KEY: '{"s":"c","why":"cap","a":"at-1"}'})
    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "keep_warm"
    )
    # A closed episode with no attempt protects nothing.
    env.store.set_labels(session.id, {_KEEP_WARM_LABEL_KEY: '{"s":"c","why":"cap"}'})
    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )


async def test_task_board_hook_failure_rolls_the_archive_back(
    env: SimpleNamespace,
) -> None:
    """The work-span close shares the archive transaction, so a failure undoes it."""
    session = env.store.create_conversation(title="boarded")
    _idle(env, session.id)

    def explode(_session: object, _rows: object, _now: object) -> int:
        raise RuntimeError("task board unavailable")

    env.store.set_task_board_archive_hook(explode)  # type: ignore[arg-type]
    try:
        with pytest.raises(RuntimeError):
            env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
    finally:
        env.store.set_task_board_archive_hook(None)

    conversation = _conversation(env, session.id)
    assert conversation.archived is False
    assert _ARCHIVE_REASON_LABEL_KEY not in conversation.labels


async def test_local_live_cache_blocks_archive(env: SimpleNamespace) -> None:
    """A replica's fresher live cache keeps a session the row still calls idle."""
    session = env.store.create_conversation(title="cached running")
    _idle(env, session.id)
    env.job._local_busy = lambda session_id: session_id == session.id

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.archived == 0
    assert summary.excluded_counts["busy"] == 1
    assert _conversation(env, session.id).archived is False


async def test_unarchived_descendant_blocks_parent(env: SimpleNamespace) -> None:
    """A parent never hides a live child, even a grandchild under an archived one."""
    root = env.store.create_conversation(title="root")
    child = env.store.create_conversation(parent_conversation_id=root.id)
    grandchild = env.store.create_conversation(parent_conversation_id=child.id)
    _idle(env, root.id, child.id, grandchild.id)

    assert (
        env.store.archive_conversation_if_idle(grandchild.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )
    assert (
        env.store.archive_conversation_if_idle(child.id, idle_before=_NOW, now=_NOW) == "archived"
    )
    assert (
        env.store.archive_conversation_if_idle(root.id, idle_before=_NOW, now=_NOW) == "archived"
    )


async def test_subtree_check_reaches_past_an_archived_child(env: SimpleNamespace) -> None:
    """The check walks the whole subtree, not just the direct children.

    The intermediate child is archived out of band, as a retention-era row would
    be, while its own child is still live: a direct-children query would report
    the root free and hide a live grandchild.
    """
    root = env.store.create_conversation(title="root")
    child = env.store.create_conversation(parent_conversation_id=root.id)
    grandchild = env.store.create_conversation(parent_conversation_id=child.id)
    _idle(env, root.id, child.id, grandchild.id)
    _age(env, child.id, archived=True, archived_at=_OLD)

    assert (
        env.store.archive_conversation_if_idle(root.id, idle_before=_NOW, now=_NOW)
        == "active_descendant"
    )
    assert _conversation(env, root.id).archived is False


# -- store: candidate scan ------------------------------------------------


async def test_candidates_seek_by_tier_and_keyset(env: SimpleNamespace) -> None:
    """The scan pages oldest first inside a tier and reports archived parents."""
    root = env.store.create_conversation(title="root")
    child = env.store.create_conversation(parent_conversation_id=root.id)
    orphan = env.store.create_conversation(parent_conversation_id=child.id)
    _idle(env, root.id, child.id, orphan.id)
    _age(env, child.id, updated_at=_OLD - 1000)
    _age(env, orphan.id, updated_at=_OLD - 500)

    tops = env.store.list_idle_archive_candidates(updated_before=_NOW, tier="top_level", limit=10)
    assert [candidate.id for candidate in tops] == [root.id]
    assert tops[0].tier == "top_level"

    children = env.store.list_idle_archive_candidates(updated_before=_NOW, tier="child", limit=1)
    assert [candidate.id for candidate in children] == [child.id]
    page_two = env.store.list_idle_archive_candidates(
        updated_before=_NOW,
        tier="child",
        limit=10,
        after=(children[-1].updated_at, children[-1].id),
    )
    assert [candidate.id for candidate in page_two] == [orphan.id]

    # An archived parent makes the orphan a row no sidebar view reaches. That
    # flag is only read when the caller asks for it: it costs a join.
    _age(env, child.id, archived=True, archived_at=_OLD)
    refreshed = env.store.list_idle_archive_candidates(
        updated_before=_NOW, tier="child", limit=10, with_parent_state=True
    )
    assert [candidate.id for candidate in refreshed] == [orphan.id]
    assert [candidate.parent_archived for candidate in refreshed] == [True]


async def test_blockers_classify_without_writing(env: SimpleNamespace) -> None:
    """The bulk classification is read-only and covers every database protection."""
    session = env.store.create_conversation(title="busy")
    _idle(env, session.id)
    _meta(env, session.id, pending_elicitation_count=2)

    reasons = env.store.idle_archive_blockers([session.id], idle_before=_NOW, now=_NOW)

    assert reasons == {session.id: "pending_prompt"}
    assert _conversation(env, session.id).archived is False


async def test_parent_ids_reports_live_children(env: SimpleNamespace) -> None:
    """Only parents that still have an unarchived child are reported."""
    parent = env.store.create_conversation(title="parent")
    child = env.store.create_conversation(parent_conversation_id=parent.id)
    leaf = env.store.create_conversation(title="leaf")

    assert env.store.idle_archive_parent_ids([parent.id, child.id, leaf.id]) == {parent.id}
    env.store.update_conversation(child.id, archived=True)
    assert env.store.idle_archive_parent_ids([parent.id, child.id]) == set()


async def test_split_database_path_proves_metadata_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With separate conversation and Omnigent databases both checks still fire."""
    config: dict[str, object] = {
        "session_auto_archive_days": 7,
        "session_auto_archive_child_days": 7,
    }
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: config)
    omni_uri = f"sqlite:///{tmp_path / 'omni.db'}"
    conv_uri = f"sqlite:///{tmp_path / 'conv.db'}"
    store = SqlAlchemyConversationStore(omni_uri, conv_uri)
    job = SessionAutoArchive(store, data_dir=tmp_path, clock=lambda: _NOW)
    idle = store.create_conversation(title="idle")
    busy = store.create_conversation(title="busy")
    with store._conv_session("test_age_idle_rows") as session:
        session.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_((idle.id, busy.id)))
            .values(updated_at=_OLD)
        )
    with get_or_create_engine(omni_uri).begin() as connection:
        connection.execute(
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == busy.id)
            .values(live_status=encode_session_live_status("running"))
        )

    assert (
        store.archive_conversation_if_idle(idle.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "archived"
    )
    assert (
        store.archive_conversation_if_idle(busy.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "busy"
    )
    assert store.get_conversation(busy.id).archived is False
    summary = await job.sweep_once(now=_NOW)
    assert summary.archived == 0 and summary.excluded_counts["busy"] == 1


# -- sweep ----------------------------------------------------------------


async def test_off_writes_status_and_touches_nothing(env: SimpleNamespace) -> None:
    """Both windows at 0 disables the sweep entirely."""
    session = env.store.create_conversation(title="idle")
    _idle(env, session.id)
    env.config["session_auto_archive_days"] = 0
    env.config["session_auto_archive_child_days"] = 0

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.mode == "off" and summary.archived == 0
    assert _conversation(env, session.id).archived is False
    status = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())
    assert status["mode"] == "off"


async def test_sweep_archives_tree_bottom_up(env: SimpleNamespace) -> None:
    """Idle children archive first; their parents follow when the tree frees up."""
    root = env.store.create_conversation(title="root")
    child = env.store.create_conversation(parent_conversation_id=root.id)
    grandchild = env.store.create_conversation(parent_conversation_id=child.id)
    _idle(env, root.id, child.id, grandchild.id)

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.mode == "on"
    assert summary.archived == 3
    assert summary.child_archived == 2 and summary.top_level_archived == 1
    assert _conversation(env, grandchild.id).archived is True
    assert _conversation(env, child.id).archived is True
    assert _conversation(env, root.id).archived is True


async def test_sweep_keeps_protected_sessions(env: SimpleNamespace) -> None:
    """Every exclusion is reported in its bucket and nothing protected moves."""
    idle = env.store.create_conversation(title="idle")
    busy = env.store.create_conversation(title="busy")
    pinned = env.store.create_conversation(title="pinned")
    warm = env.store.create_conversation(title="warm")
    parent = env.store.create_conversation(title="parent")
    kept_child = env.store.create_conversation(parent_conversation_id=parent.id)
    _idle(env, idle.id, busy.id, pinned.id, warm.id, parent.id)
    _idle(env, kept_child.id)
    _age(env, kept_child.id, updated_at=_NOW - 60)
    _meta(env, busy.id, live_status=encode_session_live_status("running"))
    env.store.set_labels(pinned.id, {PINNED_LABEL_KEY: "1"})
    env.store.set_labels(warm.id, {_KEEP_WARM_LABEL_KEY: '{"s":"w"}'})

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.archived == 1
    assert _conversation(env, idle.id).archived is True
    assert summary.excluded_counts["busy"] == 1
    assert summary.excluded_counts["pinned"] == 1
    assert summary.excluded_counts["keep_warm"] == 1
    assert summary.excluded_counts["active_descendant"] == 1
    for session_id in (busy.id, pinned.id, warm.id, parent.id, kept_child.id):
        assert _conversation(env, session_id).archived is False


async def test_dry_run_reports_without_writing(env: SimpleNamespace) -> None:
    """Dry run counts candidates and samples them, and archives nothing."""
    env.config["session_auto_archive_dry_run"] = True
    first = env.store.create_conversation(title="first")
    second = env.store.create_conversation(title="second")
    pinned = env.store.create_conversation(title="pinned")
    _idle(env, first.id, second.id, pinned.id)
    env.store.set_labels(pinned.id, {PINNED_LABEL_KEY: "1"})

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.mode == "dry-run"
    assert summary.archived == 0 and summary.would_archive == 2
    assert summary.excluded_counts["pinned"] == 1
    assert {sample["id"] for sample in summary.samples} == {first.id, second.id}
    assert _conversation(env, first.id).archived is False
    status = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())
    assert status["mode"] == "dry-run" and status["would_archive"] == 2


async def test_sweep_caps_and_resumes(env: SimpleNamespace) -> None:
    """The per-sweep cap bounds one run; the next run continues where it stopped."""
    sessions = [env.store.create_conversation(title=f"idle-{index}") for index in range(3)]
    _idle(env, *[session.id for session in sessions])

    first = await env.job.sweep_once(now=_NOW, max_archives=2)
    assert first.archived == 2 and first.capped is True
    assert sum(_conversation(env, s.id).archived for s in sessions) == 2

    second = await env.job.sweep_once(now=_NOW, max_archives=2)
    assert second.archived == 1
    assert all(_conversation(env, session.id).archived for session in sessions)


async def test_workspace_discovery_is_cached_between_sweeps(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hourly sweeps reuse the recorded workspace list; discovery runs daily."""
    session = env.store.create_conversation(title="idle")
    _idle(env, session.id)
    calls: list[int] = []
    original = env.store.list_workspace_ids_with_unarchived_before

    def counting(*, updated_before: int) -> list[int]:
        calls.append(updated_before)
        return original(updated_before=updated_before)

    monkeypatch.setattr(env.store, "list_workspace_ids_with_unarchived_before", counting)

    await env.job.sweep_once(now=_NOW)
    assert len(calls) == 1
    status = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())
    assert status["workspaces"] == [current_workspace_id()]
    assert status["workspaces_discovered_at"] == _NOW

    await env.job.sweep_once(now=_NOW + 3_600)
    assert len(calls) == 1, "an hourly sweep must not rediscover workspaces"

    await env.job.sweep_once(now=_NOW + 86_400)
    assert len(calls) == 2, "a day-old discovery is refreshed"


async def test_sweep_respects_workspace_scope(env: SimpleNamespace, tmp_path: Path) -> None:
    """A workspace's sweep only touches that workspace's sessions."""
    mine = env.store.create_conversation(title="mine")
    _idle(env, mine.id)
    with workspace_scope(7):
        theirs = env.store.create_conversation(title="theirs")
        _age(env, theirs.id, updated_at=_OLD)

    summary = await env.job.sweep_once(now=_NOW, workspace_ids=[current_workspace_id()])

    assert summary.archived == 1
    with workspace_scope(7):
        assert env.store.get_conversation(theirs.id).archived is False


async def test_job_lifecycle_is_cancellable(env: SimpleNamespace) -> None:
    """The lifespan task starts once and shuts down cleanly."""
    await env.job.start()
    task = env.job._task
    assert task is not None
    await env.job.shutdown()
    assert env.job._task is None and task.done()
    assert task.cancelled() or task.exception() is None


# -- preview --------------------------------------------------------------


async def test_preview_classifies_and_counts(env: SimpleNamespace) -> None:
    """The preview reports candidates, buckets and the orphan bucket, writing nothing."""
    idle = env.store.create_conversation(title="idle")
    _idle(env, idle.id)
    archived_parent = env.store.create_conversation(title="gone parent")
    orphan = env.store.create_conversation(parent_conversation_id=archived_parent.id)
    _idle(env, archived_parent.id, orphan.id)
    _age(env, archived_parent.id, archived=True, archived_at=_OLD)
    busy = env.store.create_conversation(title="busy")
    _idle(env, busy.id)
    _meta(env, busy.id, live_status=encode_session_live_status("running"))
    recent = env.store.create_conversation(title="recent")

    preview = await env.job.preview(current_workspace_id(), now=_NOW)

    assert preview["days"] == 7 and preview["child_days"] == 7
    assert preview["top_level_count"] == 1
    assert preview["child_count"] == 1
    assert preview["total_count"] == 2
    assert preview["truncated"] is False
    assert preview["excluded_counts"]["busy"] == 1
    assert preview["excluded_counts"]["pinned"] == 0
    assert preview["orphaned_under_archived"] == 1
    assert {row["id"] for row in preview["candidates"]} == {idle.id, orphan.id}
    assert preview["top_level_cutoff_iso"].endswith("Z")
    assert _conversation(env, idle.id).archived is False
    assert _conversation(env, recent.id).archived is False


async def test_preview_honors_overrides_and_limit(env: SimpleNamespace) -> None:
    """Preview windows and the listed-candidate cap are caller-controlled."""
    sessions = [env.store.create_conversation(title=f"idle-{index}") for index in range(3)]
    _idle(env, *[session.id for session in sessions])

    preview = await env.job.preview(
        current_workspace_id(), days=1, child_days=1, limit=2, now=_NOW
    )

    assert preview["days"] == 1
    assert preview["total_count"] == 3
    assert len(preview["candidates"]) == 2


# -- routes ---------------------------------------------------------------


async def test_state_payload_carries_auto_archive(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    """``GET /v1/session-archive`` exposes the windows, state and last sweep."""
    body = (await client.get("/v1/session-archive")).json()

    auto_archive = body["auto_archive"]
    assert auto_archive["days"] == 7 and auto_archive["child_days"] == 7
    assert auto_archive["days_config_default"] == 7
    assert auto_archive["state"] == "running"
    assert auto_archive["max_days"] >= 7
    assert auto_archive["last_run"] is None


async def test_put_updates_auto_archive_windows(
    env: SimpleNamespace, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    """One PUT can save only the auto-archive windows, without the retention field."""
    response = await client.put("/v1/session-archive", json={"auto_archive_days": 3})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_archive"]["days"] == 3
    assert body["auto_archive"]["days_override"] == 3
    assert body["auto_archive"]["child_days"] == 7
    child = await client.put("/v1/session-archive", json={"auto_archive_child_days": 0})
    assert child.json()["auto_archive"]["child_days"] == 0
    empty = await client.put("/v1/session-archive", json={})
    assert empty.status_code == 400
    too_big = await client.put("/v1/session-archive", json={"auto_archive_days": 10_000})
    assert too_big.status_code == 400


async def test_put_rejects_nothing_to_update_when_only_partial(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    """An explicit null is not a value to write."""
    response = await client.put("/v1/session-archive", json={"retention_months": None})
    assert response.status_code == 400


async def test_admin_preview_route(env: SimpleNamespace, client: httpx.AsyncClient) -> None:
    """The admin preview classifies the backlog and rejects bad limits."""
    idle = env.store.create_conversation(title="idle")
    _idle(env, idle.id)

    response = await client.post(
        "/v1/session-archive/auto-archive-preview", json={"days": 7, "child_days": 7}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_count"] == 1
    assert body["candidates"][0]["id"] == idle.id
    assert body["candidates"][0]["tier"] == "top_level"
    bad_limit = await client.post("/v1/session-archive/auto-archive-preview", json={"limit": 0})
    assert bad_limit.status_code == 400
    bad_days = await client.post("/v1/session-archive/auto-archive-preview", json={"days": -1})
    assert bad_days.status_code == 400


async def test_unarchive_clears_auto_archive_provenance(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    """Restoring an auto-archived session drops its provenance and resets its clock."""
    session = env.store.create_conversation(title="idle", agent_id=env.agent_id)
    _idle(env, session.id)
    assert (
        env.store.archive_conversation_if_idle(
            session.id, idle_before=_NOW, now=_NOW, provenance=PROVENANCE_LABELS
        )
        == "archived"
    )

    response = await client.patch(f"/v1/sessions/{session.id}", json={"archived": False})

    assert response.status_code == 200, response.text
    conversation = _conversation(env, session.id)
    assert conversation.archived is False
    assert _ARCHIVE_REASON_LABEL_KEY not in conversation.labels
    assert _ARCHIVED_BY_LABEL_KEY not in conversation.labels
    # The unarchive moved the clock past the archive stamp, so an idle sweep at
    # that same clock finds nothing to do (no wall-clock dependence).
    assert conversation.updated_at >= _NOW
    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "not_idle"
    )


async def test_unarchive_keeps_other_archive_provenance(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    """Only the auto-archive reason is cleared; other provenance stays."""
    session = env.store.create_conversation(title="by hand", agent_id=env.agent_id)
    env.store.set_labels(
        session.id,
        {_ARCHIVE_REASON_LABEL_KEY: "user", _ARCHIVED_BY_LABEL_KEY: "ui"},
    )
    env.store.update_conversation(session.id, archived=True)

    response = await client.patch(f"/v1/sessions/{session.id}", json={"archived": False})

    assert response.status_code == 200, response.text
    conversation = _conversation(env, session.id)
    assert conversation.labels[_ARCHIVE_REASON_LABEL_KEY] == "user"
    assert conversation.labels[_ARCHIVED_BY_LABEL_KEY] == "ui"


async def test_label_mirror_matches_common() -> None:
    """The store mirrors the keep-warm label key rather than importing the routes."""
    from omnigent.stores.conversation_store.sqlalchemy_store import _KEEP_WARM_LABEL_KEY as mirror

    assert mirror == _KEEP_WARM_LABEL_KEY


async def test_label_rows_survive_sweep_untouched(env: SimpleNamespace) -> None:
    """A label write during the sweep is not rolled back by the transition."""
    session = env.store.create_conversation(title="labelled")
    _idle(env, session.id)
    env.store.set_labels(session.id, {"team": "alpha"})

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )
    assert _conversation(env, session.id).labels["team"] == "alpha"


async def test_sweep_ignores_rows_without_metadata(env: SimpleNamespace) -> None:
    """A conversation without a metadata row still archives on its own clock."""
    session = env.store.create_conversation(title="orphan metadata")
    _idle(env, session.id)
    with env.engine.begin() as connection:
        connection.execute(
            SqlConversationMetadata.__table__.delete().where(
                SqlConversationMetadata.id == session.id
            )
        )

    assert (
        env.store.archive_conversation_if_idle(session.id, idle_before=_NOW, now=_NOW)
        == "archived"
    )


async def test_summary_status_file_is_atomic(env: SimpleNamespace) -> None:
    """The status file is replaced, never appended to, and holds the sample cap."""
    sessions = [env.store.create_conversation(title=f"idle-{index}") for index in range(3)]
    _idle(env, *[session.id for session in sessions])
    env.config["session_auto_archive_dry_run"] = True

    await env.job.sweep_once(now=_NOW)
    first = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())
    await env.job.sweep_once(now=_NOW + 60)
    second = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())

    assert first["would_archive"] == second["would_archive"] == 3
    assert second["ran_at"] == _NOW + 60
    assert len(second["samples"]) <= 50


async def test_sweep_error_in_a_workspace_is_counted(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure inside one workspace is recorded, and status still lands."""
    session = env.store.create_conversation(title="idle")
    _idle(env, session.id)

    async def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(env.job, "_sweep_tier", explode)

    summary = await env.job.sweep_once(now=_NOW)

    assert summary.errors == 1 and summary.archived == 0
    status = json.loads((env.tmp_path / "system-status/session-auto-archive.json").read_text())
    assert status["errors"] == 1
    assert _conversation(env, session.id).archived is False


async def test_status_payload_round_trips(env: SimpleNamespace) -> None:
    """``settings_payload`` reports overrides and the effective state."""
    env.config["session_auto_archive_dry_run"] = True
    payload = SessionAutoArchive.settings_payload()

    assert payload["dry_run"] is True
    assert payload["state"] == "dry-run"
    assert payload["days"] == 7
    assert payload["days_override"] is None
