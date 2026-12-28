"""User-scoped, cross-device preferences API tests."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.requests import HTTPConnection

from omnigent.db.db_models import SqlPreference, current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    AuthProvider,
    UnifiedAuthProvider,
)
from omnigent.server.child_idle import DEFAULT_CHECKIN_INSTRUCTIONS
from omnigent.server.peer_reach import PeerReach
from omnigent.server.routes.sessions.routes_hooks import _approval_timeout_owner
from omnigent.server.schemas import UserPreferenceNamespace
from omnigent.server.user_preferences_store import (
    KEEP_WARM_DEFAULT_MAX_S,
    USER_PREFERENCE_NAMESPACES,
    AgentKeepWarm,
    ApprovalTimeout,
    CollabSettings,
    KeepWarmIdentity,
    KeepWarmSettings,
    ResolvedAgentKeepWarm,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
    _parse_keep_warm_layers,
    clamp_host_offline_archive_s,
    clamp_keep_warm,
    keep_warm_for_agent,
    keep_warm_row,
    migrate_legacy_keep_warm,
    read_approval_timeout,
    read_collab_settings,
    read_keep_warm_settings,
    read_worktree_archive_mode,
    read_worktree_archive_preference_for_cleanup,
    read_worktree_path_template,
    resolve_keep_warm_layers,
    touch_runner_log_warning_dismissals,
    validate_preferences_envelope,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore


class _HeaderAuthProvider(AuthProvider):
    """Resolve a test identity from ``X-Test-User``."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


class _AccountsAuthProvider(UnifiedAuthProvider):
    """Expose test-header identity while exercising accounts-mode guards."""

    def __init__(self) -> None:
        super().__init__(source="header", local_single_user=False)

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


def _preferences_app(db_uri: str, tmp_path: Path, **kwargs: Any) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts-preferences"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache-preferences",
        ),
        auth_provider=_HeaderAuthProvider(),
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
        **kwargs,
    )


def _deleted_account_app(db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts-deleted-account"))
    auth_provider = _AccountsAuthProvider()
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache-deleted-account",
        ),
        auth_provider=auth_provider,
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
    )
    # create_app only mounts accounts-only auth routes when accounts mode is
    # active at construction. Switch after construction so this focused test
    # exercises the preferences guard without bootstrapping a real account.
    auth_provider._source = "accounts"
    return app


def test_store_preserves_uninitialized_vs_initialized_defaults(db_uri: str) -> None:
    """NULL and an explicit empty settings envelope have different meaning."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    assert store.get("alice@example.com") is None

    empty = {"version": 1, "settings": {}}
    assert store.initialize("alice@example.com", empty) == empty
    assert store.get("alice@example.com") == empty

    # First-device migration is idempotent and cannot overwrite an already
    # initialized account with stale localStorage from another device.
    stale = {"version": 1, "settings": {"usage_context": {"visible": False}}}
    assert store.initialize("alice@example.com", stale) == empty


def test_worktree_archive_preference_validates_and_migrates_once(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    assert read_worktree_archive_mode(store, "alice@example.com") == "never"
    assert read_worktree_archive_mode(store, None) == "never"
    assert read_worktree_archive_mode(None, "alice@example.com") == "never"
    store.patch_namespace(RESERVED_USER_LOCAL, "worktree_archive", {"mode": "never"})
    assert read_worktree_archive_mode(store, None) == "never"
    store.patch_namespace("bob@example.com", "usage_context", {"visible": True})
    assert read_worktree_archive_mode(store, "bob@example.com") == "never"
    assert store.migrate_worktree_archive("alice@example.com", True)["mode"] == "green_only"
    assert store.migrate_worktree_archive("alice@example.com", False)["mode"] == "green_only"
    assert read_worktree_archive_mode(store, "alice@example.com") == "green_only"
    assert read_worktree_archive_mode(store, "bob@example.com") == "never"
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace("alice@example.com", "worktree_archive", {"mode": "force"})
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace("alice@example.com", "worktree_archive", {"extra": True})
    for incomplete_mode in ("green_only", "yellow_too"):
        with pytest.raises(UserPreferencesValidationError):
            store.patch_namespace(
                "alice@example.com", "worktree_archive", {"mode": incomplete_mode}
            )
    for invalid_path in ("/tmp/cache/", "../cache/", ".git/objects/", "./", "*"):
        with pytest.raises(UserPreferencesValidationError):
            store.patch_namespace(
                "alice@example.com",
                "worktree_archive",
                {
                    "mode": "yellow_too",
                    "ask_before_archive": True,
                    "rebuildable_paths": [invalid_path],
                },
            )
    store.patch_namespace("alice@example.com", "worktree_archive", {"mode": "never"})
    retained = store.migrate_worktree_archive("alice@example.com", True)
    assert retained["mode"] == "never"
    assert retained["ask_before_archive"] is False
    with workspace_scope(101):
        assert store.migrate_worktree_archive("alice@example.com", True)["mode"] == "green_only"
    assert read_worktree_archive_mode(store, "alice@example.com") == "never"


def test_worktree_archive_reader_keeps_invalid_data_and_read_errors_safe(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    unset = read_worktree_archive_preference_for_cleanup(store, "new@example.com")
    assert unset is not None and unset["mode"] == "never"
    assert read_worktree_archive_preference_for_cleanup(None, "new@example.com") is None
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id="corrupt@example.com",
                key="settings.worktree_archive",
                value="null",
            )
        )
        session.commit()
    assert read_worktree_archive_mode(store, "corrupt@example.com") == "never"
    assert read_worktree_archive_preference_for_cleanup(store, "corrupt@example.com") is None
    with pytest.raises(UserPreferencesValidationError):
        store.migrate_worktree_archive("corrupt@example.com", True)
    assert read_worktree_archive_mode(store, "corrupt@example.com") == "never"

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise OperationalError("select", {}, Exception("database unavailable"))

    assert read_worktree_archive_mode(_RaisingStore(), "alice@example.com") == "never"
    assert (
        read_worktree_archive_preference_for_cleanup(_RaisingStore(), "alice@example.com") is None
    )


@pytest.mark.asyncio
async def test_worktree_archive_preference_api_is_scoped_and_first_value_wins(
    db_uri: str, tmp_path: Path
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(
            "/v1/me/preferences/worktree_archive/migrate",
            headers={"x-test-user": "alice@example.com"},
            json={"delete_safe": True},
        )
        assert first.status_code == 200
        assert first.json()["mode"] == "green_only"
        assert first.json()["ask_before_archive"] is True
        second = await client.post(
            "/v1/me/preferences/worktree_archive/migrate",
            headers={"x-test-user": "alice@example.com"},
            json={"delete_safe": False},
        )
        assert second.json() == first.json()
        other = await client.post(
            "/v1/me/preferences/worktree_archive/migrate",
            headers={"x-test-user": "bob@example.com"},
            json={"delete_safe": False},
        )
        assert other.json()["mode"] == "never"
        assert other.json()["ask_before_archive"] is False
        invalid = await client.patch(
            "/v1/me/preferences/worktree_archive",
            headers={"x-test-user": "alice@example.com"},
            json={"value": {"mode": "force"}},
        )
        assert invalid.status_code == 422


def test_store_merges_one_namespace_and_keeps_users_isolated(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    first = store.patch_namespace(
        "alice@example.com",
        "keyboard_shortcuts",
        {"enabled": True, "actions": {"archive": "Alt+W"}},
    )
    assert first["settings"]["keyboard_shortcuts"]["enabled"] is True

    merged = store.patch_namespace(
        "alice@example.com",
        "keyboard_shortcuts",
        {"enabled": False},
    )
    assert merged["settings"]["keyboard_shortcuts"] == {
        "enabled": False,
        "actions": {"archive": "Alt+W"},
    }
    assert store.get("bob@example.com") is None

    removed = store.patch_namespace("alice@example.com", "keyboard_shortcuts", None)
    assert removed == {"version": 1, "settings": {}}

    compact = store.patch_namespace("alice@example.com", "context_indicator", "compact")
    assert compact["settings"]["context_indicator"] == "compact"

    with pytest.raises(UserPreferencesValidationError, match="unsupported preferences namespace"):
        store.patch_namespace("alice@example.com", "not_allowed", {})


def test_store_patch_namespace_round_trips_sound_alerts(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    value = {
        "levels": {
            "done": {"enabled": True, "sound": "chime"},
            "error": {"enabled": False, "sound": "alert"},
            "needs_response": {"enabled": True, "sound": "ping"},
        },
        "quietHours": {"enabled": True, "start": "23:00", "end": "08:00"},
        "primaryDeviceId": None,
        "mutedSessionIds": ["conv_a", "conv_b"],
    }

    merged = store.patch_namespace("alice@example.com", "sound_alerts", value)

    assert merged["settings"]["sound_alerts"] == value
    assert store.get("alice@example.com") == merged


def test_store_patch_namespace_round_trips_mobile_menu_pins(db_uri: str) -> None:
    """The phone session-menu pins are a namespace of their own."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    value = {"version": 1, "pinnedMenuItems": ["shells", "files"]}

    merged = store.patch_namespace("alice@example.com", "mobile_menu_pins", value)

    assert merged["settings"]["mobile_menu_pins"] == value
    assert store.get("alice@example.com") == merged
    # The pins namespace is independent of the phone layout namespace.
    assert "mobile_assistant" not in merged["settings"]
    terminal = store.patch_namespace(
        "alice@example.com", "mobile_assistant", {"version": 2, "enabled": True, "buttons": []}
    )
    assert terminal["settings"]["mobile_menu_pins"] == value


def test_store_patch_namespace_round_trips_prompt_snippets(db_uri: str) -> None:
    """Saved prompt snippets persist in their own user preference namespace."""
    from omnigent.server.user_preferences_store import (
        SqlAlchemyUserPreferencesStore,
        UserPreferencesValidationError,
    )

    store = SqlAlchemyUserPreferencesStore(db_uri)
    value = {
        "version": 1,
        "snippets": [
            {
                "id": "snip-1",
                "abbreviation": "zhd",
                "title": "Check item",
                "content": "你这个东西帮我看一下",
                "shortcut": {"code": "Digit1", "modifiers": ["alt", "shift"]},
                "updatedAt": 1765900000000,
            }
        ],
    }

    merged = store.patch_namespace("alice@example.com", "prompt_snippets", value)

    assert merged["settings"]["prompt_snippets"] == value
    assert store.get("alice@example.com") == merged
    assert "keyboard_shortcuts" not in merged["settings"]
    shortcuts = store.patch_namespace(
        "alice@example.com",
        "keyboard_shortcuts",
        {"version": 1, "actions": {}},
    )
    assert shortcuts["settings"]["prompt_snippets"] == value

    # Unsupported keys such as legacy "items" or invalid shortcuts fail closed.
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {"version": 1, "items": value["snippets"]},
        )
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "snippets": [
                    {
                        "id": "bad",
                        "content": "test",
                        "shortcut": {"code": "KeyA", "modifiers": ["shift"]},
                        "updatedAt": 1,
                    }
                ],
            },
        )
    # Reject IDs exceeding 64 chars (both full snapshot and delta), case-insensitive duplicate
    # abbreviations, and payloads above the 128 KiB serialized limit.
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "snippets": [
                    {
                        "id": "x" * 65,
                        "content": "Too long ID",
                        "updatedAt": 1,
                    }
                ],
            },
        )
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "upserts": [
                    {
                        "id": "x" * 65,
                        "content": "Too long ID in delta",
                        "updatedAt": 1,
                    }
                ],
                "deletes": [],
            },
        )
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "snippets": [
                    {"id": "dup-1", "abbreviation": "Test", "content": "One", "updatedAt": 1},
                    {"id": "dup-2", "abbreviation": "test", "content": "Two", "updatedAt": 2},
                ],
            },
        )
    oversized = {
        "version": 1,
        "snippets": [{"id": f"big-{i}", "content": "x" * 7800, "updatedAt": i} for i in range(18)],
    }
    assert len(json.dumps(oversized, separators=(",", ":")).encode("utf-8")) > 128 * 1024
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace("alice@example.com", "prompt_snippets", oversized)


def test_store_patch_namespace_merges_concurrent_prompt_snippet_deltas(db_uri: str) -> None:
    """Per-ID delta patches from concurrent devices preserve both devices' snippets."""
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice@example.com",
        "prompt_snippets",
        {
            "version": 1,
            "snippets": [
                {
                    "id": "snip-initial",
                    "abbreviation": "init",
                    "content": "Initial prompt",
                    "updatedAt": 100,
                }
            ],
        },
    )

    # Device A creates snip-a; Device B concurrently creates snip-b.
    store.patch_namespace(
        "alice@example.com",
        "prompt_snippets",
        {
            "version": 1,
            "upserts": [
                {
                    "id": "snip-a",
                    "abbreviation": "a",
                    "content": "Prompt from device A",
                    "updatedAt": 200,
                }
            ],
            "deletes": [],
        },
    )
    after_b = store.patch_namespace(
        "alice@example.com",
        "prompt_snippets",
        {
            "version": 1,
            "upserts": [
                {
                    "id": "snip-b",
                    "abbreviation": "b",
                    "content": "Prompt from device B",
                    "updatedAt": 201,
                }
            ],
            "deletes": [],
        },
    )
    ids = [item["id"] for item in after_b["settings"]["prompt_snippets"]["snippets"]]
    assert ids == ["snip-b", "snip-a", "snip-initial"]

    # Updating an existing ID preserves order while deleting another leaves siblings intact.
    after_edit = store.patch_namespace(
        "alice@example.com",
        "prompt_snippets",
        {
            "version": 1,
            "upserts": [
                {
                    "id": "snip-a",
                    "abbreviation": "a2",
                    "content": "Updated A",
                    "updatedAt": 202,
                }
            ],
            "deletes": ["snip-initial"],
        },
    )
    snippets = after_edit["settings"]["prompt_snippets"]["snippets"]
    assert [item["id"] for item in snippets] == ["snip-b", "snip-a"]
    assert snippets[1]["content"] == "Updated A"

    # Case-insensitive duplicate abbreviation against merged state fails closed.
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "upserts": [
                    {
                        "id": "snip-dup-abbr",
                        "abbreviation": "A2",
                        "content": "Conflicting abbr case",
                        "updatedAt": 203,
                    }
                ],
                "deletes": [],
            },
        )


def test_store_patch_namespace_true_concurrent_prompt_snippet_deltas(db_uri: str) -> None:
    """Two simultaneous worker threads patching distinct IDs preserve both deltas."""
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    seed_store = SqlAlchemyUserPreferencesStore(db_uri)
    seed_store.patch_namespace(
        "alice@example.com",
        "prompt_snippets",
        {
            "version": 1,
            "snippets": [
                {"id": "snip-seed", "abbreviation": "seed", "content": "Seed", "updatedAt": 1}
            ],
        },
    )

    store_a = SqlAlchemyUserPreferencesStore(db_uri)
    store_b = SqlAlchemyUserPreferencesStore(db_uri)
    barrier = threading.Barrier(2)

    def patch_worker(
        worker_store: SqlAlchemyUserPreferencesStore, snippet_id: str, abbr: str
    ) -> dict[str, Any]:
        barrier.wait(timeout=10)
        return worker_store.patch_namespace(
            "alice@example.com",
            "prompt_snippets",
            {
                "version": 1,
                "upserts": [
                    {
                        "id": snippet_id,
                        "abbreviation": abbr,
                        "content": f"Prompt {abbr}",
                        "updatedAt": 2,
                    }
                ],
                "deletes": [],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(patch_worker, store_a, "snip-thread-a", "ta")
        fut_b = pool.submit(patch_worker, store_b, "snip-thread-b", "tb")
        fut_a.result(timeout=10)
        fut_b.result(timeout=10)

    final = seed_store.get("alice@example.com")["settings"]["prompt_snippets"]["snippets"]
    final_ids = {item["id"] for item in final}
    assert final_ids == {"snip-seed", "snip-thread-a", "snip-thread-b"}


def test_usage_board_rebases_stale_arrangement_without_overwriting_other_edits(
    db_uri: str,
) -> None:
    phone = SqlAlchemyUserPreferencesStore(db_uri)
    desktop = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "local"
    first = {"id": "one", "name": "One", "open": True, "accounts": ["a", "b"]}
    second = {"id": "two", "name": "Two", "open": True, "accounts": []}
    original = [first, second]
    moved = [{**first, "accounts": ["b"]}, {**second, "accounts": ["a"]}]
    phone.patch_namespace(
        owner,
        "usage_context",
        {"board": {"enabled": True}},
        usage_board_bands={"expected": [], "next": original},
    )
    phone.patch_namespace(
        owner, "usage_context", {}, usage_board_bands={"expected": original, "next": moved}
    )
    displayed = desktop.patch_namespace(
        owner, "usage_context", {"board": {"windows": {"b": "weekly"}, "bands": original}}
    )
    assert displayed["settings"]["usage_context"]["board"] == {
        "bands": moved,
        "enabled": True,
        "windows": {"b": "weekly"},
    }
    with pytest.raises(ValueError, match="changed"):
        desktop.patch_namespace(
            owner, "usage_context", {}, usage_board_bands={"expected": original, "next": []}
        )
    renamed = [moved[0], {**moved[1], "name": "Renamed"}]
    saved = desktop.patch_namespace(
        owner, "usage_context", {}, usage_board_bands={"expected": moved, "next": renamed}
    )
    assert saved["settings"]["usage_context"]["board"]["bands"] == renamed


def test_usage_board_visibility_merges_independent_pool_edits(db_uri: str) -> None:
    phone = SqlAlchemyUserPreferencesStore(db_uri)
    desktop = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "local"
    phone.patch_namespace(owner, "usage_context", {"board": {"hidden": {"a": False}}})
    saved = desktop.patch_namespace(owner, "usage_context", {"board": {"hidden": {"b": False}}})
    assert saved["settings"]["usage_context"]["board"]["hidden"] == ["a", "b"]
    phone.patch_namespace(owner, "usage_context", {"board": {"hidden": {"a": True}}})
    saved = desktop.patch_namespace(owner, "usage_context", {"board": {"hidden": ["a"]}})
    assert saved["settings"]["usage_context"]["board"]["hidden"] == ["b"]


def test_usage_board_drops_obsolete_pool_members_under_the_arrangement_lock(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    band = {"id": "all", "name": "All", "open": True, "accounts": ["deleted", "live"]}
    saved = store.patch_namespace(
        "local",
        "usage_context",
        {},
        usage_board_bands={"expected": [], "next": [band]},
        live_usage_pools={"live"},
    )
    assert saved["settings"]["usage_context"]["board"]["bands"] == [{**band, "accounts": ["live"]}]


@pytest.mark.asyncio
async def test_usage_board_api_rejects_stale_pool_membership(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    from omnigent.usage.contract import UsageReportV2

    app = _preferences_app(db_uri, tmp_path)
    service = app.state.agent_quota_service
    owner = "alice@example.test"
    for subject, account in (
        (owner, "live"),
        (owner, "deleted"),
        ("other@example.test", "foreign"),
    ):
        service.report_account(
            subject, account, UsageReportV2(schema_version=2, observed_at=time.time())
        )
    assert service.delete_account(owner, "deleted")
    band = {
        "id": "all",
        "name": "All",
        "open": True,
        "accounts": ["deleted", "live", "foreign", "codex"],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": owner},
    ) as client:
        saved = await client.patch(
            "/v1/me/preferences/usage_context",
            json={"value": {}, "usage_board_bands": {"expected": [], "next": [band]}},
        )
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["usage_context"]["board"]["bands"] == [
        {**band, "accounts": ["live", "codex"]}
    ]


def test_store_patches_of_sibling_namespaces_merge_across_instances(db_uri: str) -> None:
    """Two stores patching different namespaces: the second envelope has both."""
    first = SqlAlchemyUserPreferencesStore(db_uri)
    second = SqlAlchemyUserPreferencesStore(db_uri)

    first.patch_namespace("alice@example.com", "usage_context", {"visible": True})
    merged = second.patch_namespace("alice@example.com", "context_indicator", "compact")

    expected = {
        "version": 1,
        "settings": {
            "usage_context": {"visible": True},
            "context_indicator": "compact",
        },
    }
    assert merged == expected
    assert first.get("alice@example.com") == expected


@pytest.mark.parametrize("create_if_missing", [True, False], ids=["external", "accounts"])
def test_concurrent_patches_of_sibling_namespaces_serialize_per_user(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, create_if_missing: bool
) -> None:
    """A racing patch waits on the per-user lock, so it merges the committed one."""
    from omnigent.server import user_preferences_store as store_module

    first = SqlAlchemyUserPreferencesStore(db_uri)
    if first._engine.dialect.name == "sqlite":
        pytest.skip("SQLite already serializes writers with its database-wide write lock")
    second = SqlAlchemyUserPreferencesStore(db_uri)
    if not create_if_missing:
        SqlAlchemyAccountStore(db_uri).create_user_with_password(
            "alice@example.com", "test-password-hash"
        )

    entered = [threading.Event(), threading.Event()]
    release = threading.Event()
    read_settings = store_module._read_settings

    def gated_read_settings(session: Session, user_id: str, **kwargs: Any):
        result = read_settings(session, user_id, **kwargs)
        writer = int(threading.current_thread().name.rsplit("_", 1)[1])
        entered[writer].set()
        assert writer != 0 or release.wait(10)
        return result

    monkeypatch.setattr(store_module, "_read_settings", gated_read_settings)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="writer") as pool:
        first_patch = pool.submit(
            first.patch_namespace,
            "alice@example.com",
            "usage_context",
            {"visible": True},
            create_if_missing=create_if_missing,
        )
        # Writer 0 pauses holding its write transaction open.
        assert entered[0].wait(10)
        second_patch = pool.submit(
            second.patch_namespace,
            "alice@example.com",
            "context_indicator",
            "compact",
            create_if_missing=create_if_missing,
        )
        # Writer 1 must block on the account lock (accounts mode) or the
        # version-row lock before it reads, so it cannot assemble an envelope
        # missing the still-open patch.
        assert not entered[1].wait(0.5)
        release.set()
        assert first_patch.result(timeout=10) == {
            "version": 1,
            "settings": {"usage_context": {"visible": True}},
        }
        assert second_patch.result(timeout=10) == {
            "version": 1,
            "settings": {
                "usage_context": {"visible": True},
                "context_indicator": "compact",
            },
        }


def test_store_round_trips_namespaces_through_settings_rows(db_uri: str) -> None:
    """Each namespace is one settings.<namespace> row; reads reassemble them."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    envelope = {
        "version": 1,
        "settings": {
            "keyboard_shortcuts": {"enabled": True},
            "context_indicator": "compact",
        },
    }
    assert store.initialize("alice@example.com", envelope) == envelope

    with Session(get_or_create_engine(db_uri)) as session:
        rows = {
            row.key: row.value
            for row in session.scalars(
                select(SqlPreference).where(SqlPreference.user_id == "alice@example.com")
            )
        }

    assert rows == {
        "settings.version": "1",
        "settings.keyboard_shortcuts": '{"enabled":true}',
        "settings.context_indicator": '"compact"',
    }
    assert store.get("alice@example.com") == envelope


def test_store_patch_touches_only_its_namespace_row(db_uri: str) -> None:
    """A namespace patch leaves sibling settings rows and project order alone."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.initialize(
        "alice@example.com",
        {"version": 1, "settings": {"usage_context": {"visible": True}}},
    )
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=0,
                user_id="alice@example.com",
                key="project_order",
                value='{"sort_mode":"alphabetical"}',
            )
        )
        session.commit()

    store.patch_namespace("alice@example.com", "agent_badges", {"enabled": False})

    with Session(get_or_create_engine(db_uri)) as session:
        rows = {
            row.key: row.value
            for row in session.scalars(
                select(SqlPreference).where(SqlPreference.user_id == "alice@example.com")
            )
        }
    assert rows == {
        "settings.version": "1",
        "settings.usage_context": '{"visible":true}',
        "settings.agent_badges": '{"enabled":false}',
        "project_order": '{"sort_mode":"alphabetical"}',
    }


def test_store_size_limit_spans_namespaces(db_uri: str) -> None:
    """The 256 KiB cap covers the merged envelope, not one namespace row."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    padding = "x" * (150 * 1024)
    store.patch_namespace("alice@example.com", "usage_context", padding)

    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        store.patch_namespace("alice@example.com", "keyboard_shortcuts", padding)

    assert store.get("alice@example.com") == {
        "version": 1,
        "settings": {"usage_context": padding},
    }


def test_store_scopes_rows_to_the_current_workspace(db_uri: str) -> None:
    """The same user id in another workspace never shares preferences."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    with workspace_scope(101):
        store.patch_namespace("alice@example.com", "usage_context", {"visible": True})
    with workspace_scope(102):
        assert store.get("alice@example.com") is None
        store.patch_namespace("alice@example.com", "usage_context", {"visible": False})
    with workspace_scope(101):
        assert store.get("alice@example.com") == {
            "version": 1,
            "settings": {"usage_context": {"visible": True}},
        }


def test_repeated_read_reuses_only_an_unchanged_user_snapshot(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.server.user_preferences_store as preferences

    store = SqlAlchemyUserPreferencesStore(db_uri)
    other = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "alice@example.com"
    expected = store.patch_namespace(owner, "usage_context", {"visible": True})
    assemble = Mock(wraps=preferences._assemble_envelope)
    monkeypatch.setattr(preferences, "_assemble_envelope", assemble)
    first = store.get(owner)
    assert first == expected
    first["settings"]["usage_context"]["visible"] = False
    second = store.get(owner)
    assert second == expected
    second["settings"].clear()
    assert store.get(owner) == expected
    assert assemble.call_count == 1

    updated = other.patch_namespace(owner, "usage_context", {"visible": False})
    assert updated != expected
    assert store.get(owner) == updated
    assert store.get("bob@example.com") is None
    with workspace_scope(101):
        assert store.get(owner) is None

    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id=owner,
                key="settings.agent_badges",
                value="{not json",
            )
        )
        session.commit()
    with pytest.raises(UserPreferencesValidationError):
        store.get(owner)


def test_large_compressible_prompts_skip_extra_envelope_serialization(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.builtin_agent_prompts import NAMESPACE, PROMPT_MAX_CHARS

    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "alice@example.com"
    prompts = {"a" * 32: {"text": "x" * PROMPT_MAX_CHARS, "base_sha256": "b" * 64, "saved_at": 1}}
    expected = store.patch_namespace(owner, NAMESPACE, prompts)
    encode = Mock(wraps=json.dumps)
    monkeypatch.setattr(json, "dumps", encode)
    assert store.get(owner) == expected
    assert store.get(owner) == expected
    assert not any(call.args[0] == expected for call in encode.call_args_list)


def test_store_can_refuse_to_recreate_a_deleted_account(db_uri: str) -> None:
    """Accounts-mode routes fail closed when a JWT outlives its user row."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    with pytest.raises(UserPreferencesUserNotFoundError):
        store.initialize(
            "deleted@example.com",
            {"version": 1, "settings": {}},
            create_if_missing=False,
        )
    with pytest.raises(UserPreferencesUserNotFoundError):
        store.patch_namespace(
            "deleted@example.com",
            "usage_context",
            {"version": 1},
            create_if_missing=False,
        )
    assert store.get("deleted@example.com") is None


def test_store_rejects_an_unpaired_unicode_surrogate_as_a_validation_error() -> None:
    with pytest.raises(UserPreferencesValidationError, match="valid UTF-8"):
        validate_preferences_envelope({"version": 1, "settings": {"usage_context": "\ud800"}})


def test_validate_preferences_envelope_counts_session_choice_under_its_own_budget() -> None:
    base_envelope: dict[str, Any] = {"version": 1, "settings": {"usage_context": {"pad": ""}}}
    base_bytes = len(
        json.dumps(
            base_envelope,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    exact_pad = "x" * (256 * 1024 - base_bytes)
    choice_base = len(b'{"blob":"","enabled":true}')
    exact_choice = {"enabled": True, "blob": "c" * (256 * 1024 - choice_base)}
    envelope = {
        "version": 1,
        "settings": {
            "usage_context": {"pad": exact_pad},
            "session_collab": {"sessionChoice": exact_choice},
        },
    }
    assert validate_preferences_envelope(envelope) == envelope

    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        validate_preferences_envelope(
            {
                "version": 1,
                "settings": {
                    "usage_context": {"pad": exact_pad},
                    "session_collab": {"childCap": 2, "sessionChoice": exact_choice},
                },
            }
        )

    over_choice = {"enabled": True, "blob": "c" * (256 * 1024 - choice_base + 1)}
    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        validate_preferences_envelope(
            {
                "version": 1,
                "settings": {"session_collab": {"sessionChoice": over_choice}},
            }
        )

    with pytest.raises(UserPreferencesValidationError, match="valid UTF-8"):
        validate_preferences_envelope(
            {"version": 1, "settings": {"session_collab": {"sessionChoice": {"bad": "\ud800"}}}}
        )


def test_terminal_bar_and_saved_preset_share_the_utf8_envelope_budget() -> None:
    """Legal per-key limits do not imply that a layout plus preset fits."""
    bar = {
        row: {
            "enabled": True,
            "pinned": 0,
            "keys": [
                {
                    "id": f"{row}-{index}",
                    "label": "快捷" * 6,
                    "width": 1,
                    "display": "text",
                    "kind": "text",
                    "text": "输入" * 32,
                }
                for index in range(60)
            ],
        }
        for row in ("top", "bottom")
    }
    mobile = {"version": 2, "enabled": True, "buttons": [], "terminalBar": bar}
    envelope = {
        "version": 1,
        "settings": {"mobile_assistant": mobile, "usage_context": "u" * (200 * 1024)},
    }
    assert validate_preferences_envelope(envelope) == envelope
    mobile["terminalBarPreset"] = bar
    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        validate_preferences_envelope(envelope)


def test_terminal_bar_size_fixtures_match_the_server_boundary() -> None:
    fixtures = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "terminal_bar_preference_sizes.json").read_text()
    )
    for fixture in fixtures:
        envelope = fixture["envelope"]
        assert (
            len(
                json.dumps(
                    envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            )
            == fixture["expected_bytes"]
        )
        if fixture["expected_bytes"] == 262_144:
            assert validate_preferences_envelope(envelope) == envelope
        else:
            with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
                validate_preferences_envelope(envelope)


@pytest.mark.asyncio
async def test_terminal_keyboard_patches_merge_stale_platform_edits_and_accept_older_clients(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    defaults = {"version": 2, "enabled": True, "buttons": [], "chatActionsRevision": 1}
    common = [{"code": "F9", "modifiers": []}]
    mac_binding = [{"code": "F10", "modifiers": []}]
    windows_binding = [{"code": "F11", "modifiers": []}]
    mac_map = {"ctrl": "ctrl", "alt": "cmd", "meta": "alt"}
    windows_map = {"ctrl": "ctrl", "alt": "alt", "meta": "cmd"}
    route = "/v1/me/preferences/mobile_assistant"
    headers = {"x-test-user": "alice@example.com"}
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as mac,
        httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as windows,
    ):
        # Old client sends a complete keyboard object.
        original = {
            "version": 2,
            "enabled": False,
            "buttons": [],
            "terminalKeyboard": {"v": 1, "bindings": {"newline": {"common": common}}},
        }
        initial = await mac.patch(route, json={"value": original})
        assert initial.status_code == 200
        mac_snapshot = (await mac.get("/v1/me")).json()["preferences"]
        assert (await windows.get("/v1/me")).json()["preferences"] == mac_snapshot

        for client, platform, mode, modifier_map, binding in (
            (windows, "windows", "always", windows_map, windows_binding),
            (mac, "macos", "never", mac_map, mac_binding),
        ):
            response = await client.patch(
                route,
                json={
                    "value": {},
                    "terminal_keyboard": {
                        "defaults": defaults,
                        "changes": [
                            {"platform": platform, "field": field, "value": value}
                            for field, value in (
                                ("pasteBoxMode", mode),
                                ("modifierMap", modifier_map),
                                ("newline", binding),
                            )
                        ],
                    },
                },
            )
            assert response.status_code == 200, response.text

        synced = (await windows.get("/v1/me")).json()["preferences"]["settings"][
            "mobile_assistant"
        ]
        assert synced == {
            **original,
            "terminalKeyboard": {
                "v": 1,
                "pasteBoxMode": {"windows": "always", "macos": "never"},
                "modifierMap": {"windows": windows_map, "macos": mac_map},
                "bindings": {
                    "newline": {
                        "common": common,
                        "platformOverrides": {"windows": windows_binding, "macos": mac_binding},
                    },
                },
            },
        }
        invalid = await mac.patch(
            route,
            json={
                "value": {},
                "terminal_keyboard": {
                    "defaults": defaults,
                    "changes": [
                        {"platform": "macos", "field": "pasteBoxMode", "value": "always"},
                        {"platform": "macos", "field": "newline", "value": [{"code": "F8"}]},
                    ],
                },
            },
        )
        assert invalid.status_code == 422
        after_invalid = (await mac.get("/v1/me")).json()["preferences"]["settings"]
        assert after_invalid["mobile_assistant"] == synced

        restored = await mac.patch(
            route,
            json={
                "value": {},
                "terminal_keyboard": {
                    "defaults": defaults,
                    "changes": [{"platform": "macos", "field": "newline", "value": None}],
                },
            },
        )
        assert restored.status_code == 200
        expected = synced["terminalKeyboard"]
        expected["bindings"]["newline"]["platformOverrides"].pop("macos")
        assert restored.json()["settings"]["mobile_assistant"]["terminalKeyboard"] == expected

        replacement = {"v": 1, "pasteBoxMode": {"linux": "never"}}
        legacy = await windows.patch(route, json={"value": {"terminalKeyboard": replacement}})
        assert legacy.status_code == 200
        assert legacy.json()["settings"]["mobile_assistant"] == {
            **original,
            "terminalKeyboard": replacement,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "used_by"),
    [
        ("lineStart", "killLine", "Move to start of line"),
        ("killLine", "lineStart", "Delete to start of line"),
    ],
)
async def test_terminal_keyboard_rejects_stale_conflicting_binding(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    first: str,
    second: str,
    used_by: str,
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    mobile = {"version": 2, "enabled": True, "buttons": []}
    route = "/v1/me/preferences/mobile_assistant"
    headers = {"x-test-user": "alice@example.com"}

    def patch(field: str, modifiers: list[str], platform: str = "macos") -> dict[str, Any]:
        return {
            "value": {},
            "terminal_keyboard": {
                "defaults": mobile,
                "changes": [
                    {
                        "platform": platform,
                        "field": field,
                        "value": [{"code": "F8", "modifiers": modifiers}],
                    }
                ],
            },
        }

    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as a,
        httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as b,
    ):
        assert (await a.patch(route, json={"value": mobile})).status_code == 200
        assert (await a.get("/v1/me")).json() == (await b.get("/v1/me")).json()
        saved = await a.patch(route, json=patch(first, ["primary"]))
        assert saved.status_code == 200
        # Primary and Meta match the same chord on macOS.
        batch = patch(second, ["meta"])
        paste = {"platform": "linux", "field": "pasteBoxMode", "value": "always"}
        batch["terminal_keyboard"]["changes"].insert(0, paste)
        rejected = await b.patch(route, json=batch)
        assert rejected.status_code == 422
        detail = rejected.json()["detail"]
        assert detail == {
            "code": "terminal_keyboard_conflict",
            "change_index": 1,
            "message": f"That shortcut is already used by {used_by}.",
        }
        assert (await b.get("/v1/me")).json()["preferences"] == saved.json()

        batch["terminal_keyboard"]["changes"].pop(detail["change_index"])
        retried = await b.patch(route, json=batch)
        assert retried.status_code == 200
        keyboard = retried.json()["settings"]["mobile_assistant"]["terminalKeyboard"]
        assert keyboard["pasteBoxMode"] == {"linux": "always"}

        separate_platform = await b.patch(route, json=patch(second, ["primary"], "windows"))
        assert separate_platform.status_code == 200
        bindings = separate_platform.json()["settings"]["mobile_assistant"]["terminalKeyboard"][
            "bindings"
        ]
        assert bindings == {
            first: {"platformOverrides": {"macos": [{"code": "F8", "modifiers": ["primary"]}]}},
            second: {"platformOverrides": {"windows": [{"code": "F8", "modifiers": ["primary"]}]}},
        }


@pytest.mark.asyncio
async def test_terminal_keyboard_patch_model_error_uses_current_server_detail(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rejected = await client.patch(
            "/v1/me/preferences/mobile_assistant",
            headers={"x-test-user": "alice@example.com"},
            json={"value": {}, "terminal_keyboard": []},
        )
    assert rejected.status_code == 422
    assert rejected.json() == {"detail": "Invalid preference update"}


@pytest.mark.asyncio
async def test_preferences_api_initializes_merges_and_returns_from_me(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "alice@example.com"}

        initial_me = await client.get("/v1/me", headers=headers)
        assert initial_me.status_code == 200
        assert initial_me.headers["cache-control"] == "private, no-store"
        assert initial_me.json() == {
            "user_id": "alice@example.com",
            "is_admin": False,
            "preferences": None,
        }

        initialized = await client.put(
            "/v1/me/preferences",
            headers=headers,
            json={
                "version": 1,
                "settings": {"session_navigation": {"activeHours": 12}},
            },
        )
        assert initialized.status_code == 200

        # Once initialized, PUT is idempotent and cannot replace the first
        # device's value with stale state from a second device.
        repeated = await client.put(
            "/v1/me/preferences",
            headers=headers,
            json={"version": 1, "settings": {}},
        )
        assert repeated.json() == initialized.json()

        patched = await client.patch(
            "/v1/me/preferences/session_navigation",
            headers=headers,
            json={"value": {"showMobileTitle": True}},
        )
        assert patched.status_code == 200
        assert patched.json()["settings"]["session_navigation"] == {
            "activeHours": 12,
            "showMobileTitle": True,
        }

        patched = await client.patch(
            "/v1/me/preferences/agent_badges",
            headers=headers,
            json={
                "value": {
                    "version": 1,
                    "enabled": False,
                    "entries": {
                        "agent-a": {
                            "label": "A",
                            "borderColor": "#123456",
                            "textColor": "#abcdef",
                        }
                    },
                }
            },
        )
        assert patched.status_code == 200
        assert patched.json()["settings"]["agent_badges"]["enabled"] is False
        assert "agent-a" in patched.json()["settings"]["agent_badges"]["entries"]

        patched = await client.patch(
            "/v1/me/preferences/agent_pins",
            headers=headers,
            json={"value": {"ids": ["ag_polly", "ag_debby"]}},
        )
        assert patched.status_code == 200
        assert patched.json()["settings"]["agent_pins"] == {"ids": ["ag_polly", "ag_debby"]}

        snippet_payload = {
            "version": 1,
            "snippets": [
                {
                    "id": "snip-route-1",
                    "abbreviation": "zhd",
                    "title": "Quick review",
                    "content": "Please inspect this diff.",
                    "updatedAt": 1765900000000,
                }
            ],
        }
        patched = await client.patch(
            "/v1/me/preferences/prompt_snippets",
            headers=headers,
            json={"value": snippet_payload},
        )
        assert patched.status_code == 200
        assert patched.json()["settings"]["prompt_snippets"] == snippet_payload

        synced_me = await client.get("/v1/me", headers=headers)
        assert synced_me.json()["preferences"] == patched.json()


def test_preference_namespace_literal_covers_store_allowlist() -> None:
    missing = USER_PREFERENCE_NAMESPACES - set(get_args(UserPreferenceNamespace))
    assert not missing, f"Store namespaces missing from the HTTP contract: {sorted(missing)}"


def test_namespace_transform_serializes_and_validates_provider_aliases(db_uri):
    from omnigent.models.model_reference import ALIASES_NAMESPACE

    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "owner@example.test"
    store.patch_namespace(owner, "usage_context", {"visible": True})
    store.transform_namespace(owner, ALIASES_NAMESPACE, lambda _: {"pairs": [["old", "new"]]})
    with pytest.raises(UserPreferencesValidationError):
        store.transform_namespace(
            owner, ALIASES_NAMESPACE, lambda _: {"pairs": [["old", "bad/provider"]]}
        )
    current = store.get(owner)["settings"]
    assert current[ALIASES_NAMESPACE] == {"pairs": [["old", "new"]]}
    assert current["usage_context"] == {"visible": True}

    def fail(_):
        raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        store.transform_namespace(owner, "calling_defaults", fail)
    assert "calling_defaults" not in store.get(owner)["settings"]


@pytest.mark.parametrize(
    ("namespace", "value"),
    [
        pytest.param("child_idle", {"enabled": True}, id="idle-switch"),
        pytest.param(
            "child_idle",
            {
                "agents": {
                    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
                        "enabled": True,
                        "resumeOnce": True,
                        "checkIntervalSeconds": 3600,
                        "freezeThresholdSeconds": 3600,
                    }
                }
            },
            id="freeze-switch",
        ),
        pytest.param("project_host_agents", {"host-a": "agent-a"}, id="project-host-agent"),
    ],
)
async def test_preferences_api_accepts_child_idle_and_project_host_agents(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    namespace: str,
    value: dict[str, Any],
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"x-test-user": "alice@example.com"}
        initialized = await client.put(
            "/v1/me/preferences", headers=headers, json={"version": 1, "settings": {}}
        )
        assert initialized.status_code == 200, initialized.text
        patched = await client.patch(
            f"/v1/me/preferences/{namespace}", headers=headers, json={"value": value}
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"][namespace] == value
        synced = await client.get("/v1/me", headers=headers)
        assert synced.json()["preferences"] == patched.json()
        envelope = {"version": 1, "settings": {namespace: value}}
        initialized = await client.put(
            "/v1/me/preferences", headers={"x-test-user": "bob@example.com"}, json=envelope
        )
        assert initialized.status_code == 200, initialized.text
        assert initialized.json() == envelope


@pytest.mark.asyncio
async def test_preferences_api_holds_reach_selector_writes_until_activation(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"x-test-user": "reach-rollout@example.com"}
        initialized = await client.put(
            "/v1/me/preferences", headers=headers, json={"version": 1, "settings": {}}
        )
        assert initialized.status_code == 200, initialized.text
        blocked = await client.patch(
            "/v1/me/preferences/session_collab",
            headers=headers,
            json={"value": {"childPeerReach": "tree"}},
        )
        assert blocked.status_code == 409
        allowed = await client.patch(
            "/v1/me/preferences/session_collab",
            headers=headers,
            json={"value": {"enabled": False}},
        )
        assert allowed.status_code == 200, allowed.text

        app.state.session_peer_reach_ready = True
        activated = await client.patch(
            "/v1/me/preferences/session_collab",
            headers=headers,
            json={"value": {"childPeerReach": "tree"}},
        )
        assert activated.status_code == 200, activated.text
        assert activated.json()["settings"]["session_collab"] == {
            "enabled": False,
            "childPeerReach": "tree",
        }


async def test_checkin_instructions_defaults_validation_and_reset(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/v1/child-checkin/defaults")).status_code == 401
        headers = {"x-test-user": "alice@example.com"}
        defaults = await client.get("/v1/child-checkin/defaults", headers=headers)
        assert defaults.status_code == 200
        assert defaults.json() == {"instructions": DEFAULT_CHECKIN_INSTRUCTIONS}
        for value, status in [
            (None, 200),
            ("", 200),
            ("  custom\ntext  ", 200),
            ("x" * 16_000, 200),
            ("x" * 16_001, 422),
            ("   ", 422),
            (123, 422),
            ("\x00" + "x" * 16_000, 200),
            (None, 200),
        ]:
            response = await client.patch(
                "/v1/me/preferences/child_idle",
                headers=headers,
                json={"value": {"checkinInstructions": value}},
            )
            assert response.status_code == status, response.text
            if status == 200:
                expected = value.replace("\x00", "") if isinstance(value, str) else value
                assert response.json()["settings"]["child_idle"]["checkinInstructions"] == expected
                synced = await client.get("/v1/me", headers=headers)
                assert synced.json()["preferences"] == response.json()
        initialized = await client.put(
            "/v1/me/preferences",
            headers={"x-test-user": "bob@example.com"},
            json={"version": 1, "settings": {"child_idle": {"checkinInstructions": "A\x00B"}}},
        )
        assert initialized.status_code == 200
        assert initialized.json()["settings"]["child_idle"]["checkinInstructions"] == "AB"


@pytest.mark.asyncio
async def test_preferences_api_isolates_users_and_rejects_invalid_payloads(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        alice = {"x-test-user": "alice@example.com"}
        bob = {"x-test-user": "bob@example.com"}
        payload = {
            "version": 1,
            "settings": {"mobile_assistant": {"enabled": True}},
        }
        assert (
            await client.put("/v1/me/preferences", headers=alice, json=payload)
        ).status_code == 200

        bob_me = await client.get("/v1/me", headers=bob)
        assert bob_me.status_code == 200
        assert bob_me.json()["preferences"] is None

        unauthorized = await client.patch(
            "/v1/me/preferences/mobile_assistant",
            json={"value": {"enabled": False}},
        )
        assert unauthorized.status_code == 401

        unknown = await client.patch(
            "/v1/me/preferences/not_allowed",
            headers=alice,
            json={"value": {}},
        )
        assert unknown.status_code == 422

        oversized = await client.put(
            "/v1/me/preferences",
            headers=alice,
            json={
                "version": 1,
                "settings": {"usage_context": {"padding": "x" * (256 * 1024)}},
            },
        )
        assert oversized.status_code == 422

        raw_oversized = await client.put(
            "/v1/me/preferences",
            headers={**alice, "content-type": "application/json"},
            content=b'{"version":1,"settings":{"usage_context":{"padding":"'
            + (b"x" * (1024 * 1024))
            + b'"}}}',
        )
        assert raw_oversized.status_code == 413

        extra = await client.put(
            "/v1/me/preferences",
            headers=alice,
            json={"version": 1, "settings": {}, "unexpected": True},
        )
        assert extra.status_code == 422

        invalid_unicode = await client.patch(
            "/v1/me/preferences/usage_context",
            headers={**alice, "content-type": "application/json"},
            content=b'{"value":"\\ud800"}',
        )
        assert invalid_unicode.status_code == 422

        wrong_media_type = await client.put(
            "/v1/me/preferences",
            headers={**alice, "content-type": "text/plain"},
            content=b'{"version":1,"settings":{}}',
        )
        assert wrong_media_type.status_code == 415


@pytest.mark.asyncio
async def test_preferences_api_does_not_recreate_a_deleted_account(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _deleted_account_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.patch(
            "/v1/me/preferences/usage_context",
            headers={"x-test-user": "deleted@example.com"},
            json={"value": {"visible": True}},
        )

    assert response.status_code == 401
    assert response.json()["detail"] == "Account no longer exists"
    assert SqlAlchemyUserPreferencesStore(db_uri).get("deleted@example.com") is None


@pytest.mark.asyncio
async def test_preferences_api_rate_limits_writes_per_user(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "rate-limited@example.com"}
        for index in range(120):
            response = await client.patch(
                "/v1/me/preferences/usage_context",
                headers=headers,
                json={"value": {"counter": index}},
            )
            assert response.status_code == 200

        limited = await client.patch(
            "/v1/me/preferences/usage_context",
            headers=headers,
            json={"value": {"counter": 120}},
        )
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "60"


def test_read_approval_timeout_defaults_on_missing_store_or_owner(db_uri: str) -> None:
    """S15: every gap resolves to 60 minutes and stop enabled."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    default = ApprovalTimeout(timeout_s=3600.0, stop_turn=True)
    assert read_approval_timeout(None, "alice@example.com") == default
    assert read_approval_timeout(store, None) == default
    assert read_approval_timeout(store, "alice@example.com") == default


def test_read_approval_timeout_clamps_and_defaults_invalid_fields(db_uri: str) -> None:
    """S15: timeoutMinutes clamps to 30..1440; invalid fields take defaults."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    default = ApprovalTimeout(timeout_s=3600.0, stop_turn=True)

    store.patch_namespace(
        "ten@example.com", "approval_timeout", {"timeoutMinutes": 45, "stopTurn": False}
    )
    assert read_approval_timeout(store, "ten@example.com") == ApprovalTimeout(
        timeout_s=2700.0, stop_turn=False
    )

    store.patch_namespace(
        "low@example.com", "approval_timeout", {"timeoutMinutes": 0, "stopTurn": "yes"}
    )
    assert read_approval_timeout(store, "low@example.com") == ApprovalTimeout(
        timeout_s=1800.0, stop_turn=True
    )

    store.patch_namespace("high@example.com", "approval_timeout", {"timeoutMinutes": 5000})
    assert read_approval_timeout(store, "high@example.com") == ApprovalTimeout(
        timeout_s=1440.0 * 60.0, stop_turn=True
    )

    store.patch_namespace(
        "text@example.com", "approval_timeout", {"timeoutMinutes": "x", "stopTurn": True}
    )
    assert read_approval_timeout(store, "text@example.com") == default

    store.patch_namespace("null@example.com", "approval_timeout", None)
    assert read_approval_timeout(store, "null@example.com") == default


def test_read_approval_timeout_reads_and_defaults_async_approvals(db_uri: str) -> None:
    """The async-approval switch: explicit False reads back; any gap is True."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    default = ApprovalTimeout(timeout_s=3600.0, stop_turn=True)
    assert default.async_approvals is True

    store.patch_namespace(
        "off@example.com",
        "approval_timeout",
        {"timeoutMinutes": 45, "stopTurn": False, "asyncApprovals": False},
    )
    assert read_approval_timeout(store, "off@example.com") == ApprovalTimeout(
        timeout_s=2700.0,
        stop_turn=False,
        async_approvals=False,
    )

    store.patch_namespace(
        "on@example.com",
        "approval_timeout",
        {"asyncApprovals": True},
    )
    on = read_approval_timeout(store, "on@example.com")
    assert on.async_approvals is True
    assert on == default

    store.patch_namespace(
        "garbage@example.com",
        "approval_timeout",
        {"asyncApprovals": "yes"},
    )
    garbage = read_approval_timeout(store, "garbage@example.com")
    assert garbage.async_approvals is True
    assert garbage == default


def test_read_approval_timeout_tolerates_bad_rows_and_shapes() -> None:
    """S15: a corrupt row or malformed value never fails a hook."""
    default = ApprovalTimeout(timeout_s=3600.0, stop_turn=True)

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise UserPreferencesValidationError("stored preferences are invalid JSON")

    class _ShapeStore:
        def __init__(self, value: object) -> None:
            self._value = value

        def get(self, user_id: str) -> object:
            return self._value

    assert read_approval_timeout(_RaisingStore(), "alice@example.com") == default
    assert read_approval_timeout(_ShapeStore([]), "alice@example.com") == default
    assert (
        read_approval_timeout(
            _ShapeStore({"settings": {"approval_timeout": "compact"}}),
            "alice@example.com",
        )
        == default
    )


def test_read_collab_settings_defaults_on_missing_store_owner_or_namespace(
    db_uri: str,
) -> None:
    """Every gap resolves to the fail-safe collaboration defaults."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    default = CollabSettings()
    assert read_collab_settings(None, "alice@example.com") == default
    assert read_collab_settings(store, None) == default
    empty = read_collab_settings(store, "alice@example.com")
    assert empty == default
    assert empty.open_rate_count == 10
    assert empty.open_rate_window_s == 60
    assert empty.keep_warm_enabled is False
    assert empty.session_restrictions == "subagents"

    store.patch_namespace("alice@example.com", "agent_badges", {"enabled": False})
    assert read_collab_settings(store, "alice@example.com") == default


@pytest.mark.parametrize("approval_key", ["standingPassDefault", "standingApprovalDefault"])
def test_read_collab_settings_reads_all_fields(db_uri: str, approval_key: str) -> None:
    """Stored collaboration settings load; unknown keys are ignored."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "all@example.com",
        "session_collab",
        {
            "enabled": False,
            "openRateCount": 9,
            "openRateWindowSeconds": 90,
            "relayDepthMax": 12,
            "pairRateCount": 3,
            "pairRateWindowSeconds": 30,
            "senderRateCount": 120,
            "senderRateWindowSeconds": 1200,
            "duplicateWindowSeconds": 300,
            "undeliveredTtlSeconds": 7200,
            "flowTimerEnabled": False,
            "sessionRestrictions": "all",
            "childKeepWarmEnabled": True,
            "childKeepWarmClaudeIntervalSeconds": 3000,
            "childKeepWarmCodexIntervalSeconds": 1200,
            "childKeepWarmMaxSeconds": 14400,
            "childCap": 4,
            approval_key: ["install", "merge"],
            "quotaTightBelowPct": 45.5,
            "quotaLowBelowPct": 15,
            "quotaFloorPct": 2.5,
            "quotaPeriodDefault": "month",
            "quotaPeriods": {"claude": "5h", "codex": "7d"},
            "unexpectedKey": {"nested": True},
        },
    )
    assert read_collab_settings(store, "all@example.com") == CollabSettings(
        enabled=False,
        open_rate_count=9,
        open_rate_window_s=90,
        relay_depth_max=12,
        pair_rate_count=3,
        pair_rate_window_s=30,
        sender_rate_count=120,
        sender_rate_window_s=1200,
        duplicate_window_s=300,
        undelivered_ttl_s=7200,
        flow_timer_enabled=False,
        session_restrictions="all",
        keep_warm_enabled=True,
        keep_warm_claude_interval_s=3000,
        keep_warm_codex_interval_s=1200,
        keep_warm_max_s=14400,
        child_cap=4,
        standing_approval_default=["install", "merge"],
        quota_tight_below_pct=45.5,
        quota_low_below_pct=15,
        quota_floor_pct=2.5,
        quota_period_default="month",
        quota_periods={"claude": "5h", "codex": "7d"},
    )


def test_read_collab_settings_old_empty_default_overrides_new_grants(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "owner@example.test",
        "session_collab",
        {"standingApprovalDefault": ["install"], "standingPassDefault": []},
    )
    assert read_collab_settings(store, "owner@example.test").standing_approval_default == []


@pytest.mark.parametrize("operation", ["initialize", "patch"])
def test_approval_preference_outputs_new_key_and_persists_rollback_key(
    db_uri: str, operation: str
) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "owner@example.test"
    value = {"standingApprovalDefault": ["install"]}
    if operation == "initialize":
        result = store.initialize(owner, {"version": 1, "settings": {"session_collab": value}})
    else:
        result = store.patch_namespace(owner, "session_collab", value)
    assert result["settings"]["session_collab"] == value
    assert store.get(owner)["settings"]["session_collab"] == value
    with store._session("read_rollback_preference") as session:
        persisted = session.scalar(
            select(SqlPreference.value).where(
                SqlPreference.user_id == owner,
                SqlPreference.key == "settings.session_collab",
            )
        )
    assert json.loads(persisted) == {"standingPassDefault": ["install"]}
    store.patch_namespace(owner, "session_collab", {"standingPassDefault": []})
    assert store.get(owner)["settings"]["session_collab"] == {"standingApprovalDefault": []}


def test_read_collab_settings_defaults_invalid_quota_pair_without_losing_other_fields(
    db_uri: str,
) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "quota@example.com",
        "session_collab",
        {
            "relayDepthMax": 12,
            "childCap": True,
            "quotaLowBelowPct": 60,
            "quotaTightBelowPct": 50,
            "quotaFloorPct": 0,
            "quotaPeriodDefault": "bad period",
            "quotaPeriods": {
                "claude": "5h",
                "codex": "7d",
                "opencode": "bad period",
                "antigravity": "x" * 33,
                "unknown": "month",
            },
        },
    )
    settings = read_collab_settings(store, "quota@example.com")
    assert settings.relay_depth_max == 12
    assert settings.child_cap is None
    assert (settings.quota_low_below_pct, settings.quota_tight_below_pct) == (20, 50)
    assert settings.quota_floor_pct == 0
    assert settings.quota_period_default is None
    assert settings.quota_periods == {"claude": "5h", "codex": "7d"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("childCap", 0),
        ("childCap", 1.5),
        ("quotaFloorPct", True),
        ("quotaFloorPct", -1),
    ],
)
def test_read_collab_settings_rejects_bad_optional_values(
    db_uri: str, field: str, value: object
) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace("bad@example.com", "session_collab", {field: value})
    settings = read_collab_settings(store, "bad@example.com")
    assert settings.child_cap is None
    assert settings.quota_floor_pct is None


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 10**1000])
def test_read_collab_settings_tolerates_nonfinite_quota_values(value: object) -> None:
    class _ShapeStore:
        def get(self, user_id: str) -> object:
            return {"settings": {"session_collab": {"quotaFloorPct": value}}}

    assert read_collab_settings(_ShapeStore(), "bad@example.com").quota_floor_pct is None


@pytest.mark.parametrize(
    ("stored_key", "invalid", "attribute"),
    [
        ("openRateCount", True, "open_rate_count"),
        ("openRateCount", 0, "open_rate_count"),
        ("openRateCount", -1, "open_rate_count"),
        ("openRateCount", "5", "open_rate_count"),
        ("openRateCount", 5.5, "open_rate_count"),
        ("childKeepWarmEnabled", "yes", "keep_warm_enabled"),
        ("childKeepWarmEnabled", 1, "keep_warm_enabled"),
        ("childKeepWarmClaudeIntervalSeconds", 0, "keep_warm_claude_interval_s"),
        ("childKeepWarmCodexIntervalSeconds", True, "keep_warm_codex_interval_s"),
        ("childKeepWarmMaxSeconds", "28800", "keep_warm_max_s"),
    ],
)
def test_read_collab_settings_falls_back_per_field(
    db_uri: str, stored_key: str, invalid: object, attribute: str
) -> None:
    """An invalid field takes its own default while valid siblings survive."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "field@example.com",
        "session_collab",
        {stored_key: invalid, "relayDepthMax": 12},
    )
    settings = read_collab_settings(store, "field@example.com")
    assert settings.relay_depth_max == 12
    assert getattr(settings, attribute) == getattr(CollabSettings(), attribute)


def test_clamp_keep_warm_returns_defaults_inside_the_bounds() -> None:
    """The defaults are already inside every bound and pass through unchanged."""
    assert clamp_keep_warm(CollabSettings()) == (3300, 1500, 28800)


def test_clamp_keep_warm_clamps_stored_values_to_the_bounds(db_uri: str) -> None:
    """A hand-written out-of-range window is clamped on read, not rejected."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "clamp@example.com",
        "session_collab",
        {
            "childKeepWarmClaudeIntervalSeconds": 99999,
            "childKeepWarmCodexIntervalSeconds": 1,
            "childKeepWarmMaxSeconds": 999999,
        },
    )
    settings = read_collab_settings(store, "clamp@example.com")
    assert settings.keep_warm_claude_interval_s == 99999
    assert clamp_keep_warm(settings) == (3540, 300, 172800)

    store.patch_namespace(
        "low@example.com",
        "session_collab",
        {
            "childKeepWarmClaudeIntervalSeconds": 1,
            "childKeepWarmCodexIntervalSeconds": 99999,
            "childKeepWarmMaxSeconds": 1,
        },
    )
    assert clamp_keep_warm(read_collab_settings(store, "low@example.com")) == (
        300,
        1740,
        3600,
    )


def test_read_collab_settings_tolerates_bad_rows_and_shapes() -> None:
    """A corrupt row or malformed namespace value never fails a caller."""
    default = CollabSettings()

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise UserPreferencesValidationError("stored preferences are invalid JSON")

    class _ShapeStore:
        def __init__(self, value: object) -> None:
            self._value = value

        def get(self, user_id: str) -> object:
            return self._value

    assert read_collab_settings(_RaisingStore(), "alice@example.com") == default
    assert read_collab_settings(_ShapeStore([]), "alice@example.com") == default
    assert (
        read_collab_settings(
            _ShapeStore({"settings": {"session_collab": "compact"}}),
            "alice@example.com",
        )
        == default
    )


def test_read_collab_settings_defaults_on_sqlalchemy_error() -> None:
    """A database failure resolves to defaults instead of raising."""

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise SQLAlchemyError("database unavailable")

    assert read_collab_settings(_RaisingStore(), "alice@example.com") == CollabSettings()


def test_store_accepts_session_collab_patch_and_reads_it_back(db_uri: str) -> None:
    """The namespace is allowlisted; a partial patch keeps field defaults."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    patched = store.patch_namespace(
        "collab@example.com",
        "session_collab",
        {"enabled": False, "openRateCount": 10},
    )
    assert patched["settings"]["session_collab"] == {"enabled": False, "openRateCount": 10}
    assert read_collab_settings(store, "collab@example.com") == CollabSettings(
        enabled=False, open_rate_count=10
    )


@pytest.mark.parametrize(
    "invalid", [{"enabled": 1}, {"childPeerReach": None}, {"crossTreeInitiator": "invalid"}]
)
def test_collab_rejects_invalid_policy_writes_and_retains_prior(
    db_uri: str, invalid: dict[str, object]
) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "policy@example.test"
    before = store.patch_namespace(owner, "session_collab", {"childPeerReach": "tree"})
    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(owner, "session_collab", invalid)
    assert store.get(owner) == before
    with pytest.raises(UserPreferencesValidationError):
        store.initialize(
            "other@example.test", {"version": 1, "settings": {"session_collab": invalid}}
        )


@pytest.mark.parametrize(
    "invalid", [{"enabled": 1}, {"childPeerReach": "invalid"}, {"crossTreeInitiator": None}]
)
def test_strict_collab_read_rejects_corrupt_policy(invalid: dict[str, object]) -> None:
    class ShapeStore:
        def get(self, user_id: str) -> object:
            return {"settings": {"session_collab": invalid}}

    store = ShapeStore()
    with pytest.raises(UserPreferencesValidationError):
        read_collab_settings(store, "policy@example.test", strict=True)  # type: ignore[arg-type]
    if "enabled" not in invalid:
        assert read_collab_settings(store, "policy@example.test").reach is None  # type: ignore[arg-type]


@pytest.mark.parametrize("reset", [None, "old-page"])
def test_legacy_collab_reset_preserves_policy_and_child_idle(db_uri: str, reset: object) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "policy@example.test"
    store.patch_namespace(owner, "child_idle", {"enabled": False})
    store.patch_namespace(
        owner,
        "session_collab",
        {
            "enabled": False,
            "childPeerReach": "tree",
            "crossTreeInitiator": "parent",
            "childCap": 3,
        },
    )
    store.patch_namespace(owner, "session_collab", {"crossTreeInitiator": "child"})
    settings = read_collab_settings(store, owner, strict=True)
    assert settings.reach == PeerReach("tree", "child")
    result = store.patch_namespace(owner, "session_collab", reset)
    assert result["settings"]["session_collab"] == {
        "enabled": False,
        "childPeerReach": "tree",
        "crossTreeInitiator": "child",
    }
    assert result["settings"]["child_idle"]["enabled"] is False
    result = store.patch_namespace(
        owner,
        "session_collab",
        {"enabled": True, "childPeerReach": "owner", "crossTreeInitiator": "both"},
    )
    assert read_collab_settings(store, owner, strict=True).reach == PeerReach()
    assert result["settings"]["session_collab"]["enabled"] is True


def test_read_keep_warm_settings_defaults_on_missing_store_owner_or_namespace(
    db_uri: str,
) -> None:
    """Every gap resolves to the fail-safe keep-warm defaults with present=False."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    default = KeepWarmSettings(
        agents={}, host_offline_archive_s=0, migrated_from_legacy_at=None, present=False
    )
    assert read_keep_warm_settings(None, "alice@example.com") == default
    assert read_keep_warm_settings(store, None) == default
    assert read_keep_warm_settings(store, "alice@example.com") == default

    store.patch_namespace("alice@example.com", "session_collab", {"childKeepWarmEnabled": True})
    assert read_keep_warm_settings(store, "alice@example.com") == default


def test_read_keep_warm_settings_parses_rows_and_defaults_invalid_fields(db_uri: str) -> None:
    """Per-row fields validate independently; a non-object row is skipped."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "kw@example.com",
        "keep_warm",
        {
            "agents": {
                "agent-a": {
                    "main": True,
                    "child": False,
                    "intervalSeconds": 900,
                    "maxSeconds": 7200,
                },
                "agent-b": {"main": "yes", "child": 1, "intervalSeconds": 0, "maxSeconds": -3},
                "agent-c": {"child": True},
                "agent-d": "not-a-row",
            },
            "hostOfflineArchiveSeconds": 0,
            "migratedFromLegacyAt": 123,
            "unexpectedKey": {"ignored": True},
        },
    )
    settings = read_keep_warm_settings(store, "kw@example.com")
    assert settings.present is True
    assert settings.host_offline_archive_s == 0
    assert settings.migrated_from_legacy_at == 123
    assert settings.agents == {
        "agent-a": AgentKeepWarm(main=True, child=False, interval_s=900, max_s=7200),
        "agent-b": AgentKeepWarm(main=False, child=False, interval_s=None, max_s=14400),
        "agent-c": AgentKeepWarm(main=False, child=True, interval_s=None, max_s=14400),
    }

    # The host-offline delay clamps to the shared keep-warm bounds on read.
    store.patch_namespace("clamped@example.com", "keep_warm", {"hostOfflineArchiveSeconds": 100})
    assert read_keep_warm_settings(store, "clamped@example.com").host_offline_archive_s == 3600


def test_read_keep_warm_settings_parses_cold_after_seconds(db_uri: str) -> None:
    """coldAfterSeconds keeps 0, clamps to 60..172800, else reads as None."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "cold@example.com",
        "keep_warm",
        {
            "agents": {
                "never": {"coldAfterSeconds": 0},
                "short": {"coldAfterSeconds": 30},
                "exact": {"coldAfterSeconds": 600},
                "huge": {"coldAfterSeconds": 999999},
                "negative": {"coldAfterSeconds": -1},
                "string": {"coldAfterSeconds": "5"},
                "float": {"coldAfterSeconds": 1.5},
                "bool": {"coldAfterSeconds": True},
                "missing": {},
            }
        },
    )
    settings = read_keep_warm_settings(store, "cold@example.com")
    assert settings.agents["never"].cold_after_s == 0
    assert settings.agents["short"].cold_after_s == 60
    assert settings.agents["exact"].cold_after_s == 600
    assert settings.agents["huge"].cold_after_s == 172800
    for agent_id in ("negative", "string", "float", "bool", "missing"):
        assert settings.agents[agent_id].cold_after_s is None


def test_read_keep_warm_settings_tolerates_bad_rows_and_shapes() -> None:
    """A corrupt row or malformed namespace value never fails a caller."""
    default = KeepWarmSettings(
        agents={}, host_offline_archive_s=0, migrated_from_legacy_at=None, present=False
    )

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise UserPreferencesValidationError("stored preferences are invalid JSON")

    class _SQLStore:
        def get(self, user_id: str) -> None:
            raise SQLAlchemyError("database unavailable")

    class _ShapeStore:
        def __init__(self, value: object) -> None:
            self._value = value

        def get(self, user_id: str) -> object:
            return self._value

    assert read_keep_warm_settings(_RaisingStore(), "alice@example.com") == default
    assert read_keep_warm_settings(_SQLStore(), "alice@example.com") == default
    assert read_keep_warm_settings(_ShapeStore([]), "alice@example.com") == default

    # A non-object namespace value reads as defaults, but the namespace exists.
    garbage = read_keep_warm_settings(
        _ShapeStore({"settings": {"keep_warm": "compact"}}), "alice@example.com"
    )
    assert garbage == KeepWarmSettings(
        agents={}, host_offline_archive_s=0, migrated_from_legacy_at=None, present=True
    )

    # An invalid host-offline value takes the default while the rows survive.
    partial = read_keep_warm_settings(
        _ShapeStore(
            {
                "settings": {
                    "keep_warm": {
                        "agents": {"agent-a": {"main": True, "child": True}},
                        "hostOfflineArchiveSeconds": True,
                    }
                }
            }
        ),
        "alice@example.com",
    )
    assert partial.host_offline_archive_s == 0
    assert partial.agents == {
        "agent-a": AgentKeepWarm(main=True, child=True, interval_s=None, max_s=14400)
    }


def test_keep_warm_for_agent_resolves_family_defaults_and_clamps(db_uri: str) -> None:
    """Absent agents are off; stored values clamp to the family bounds."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "resolve@example.com",
        "keep_warm",
        {
            "agents": {
                "defaulted": {"main": True, "child": True},
                "tight-claude": {
                    "main": True,
                    "child": False,
                    "intervalSeconds": 10,
                    "maxSeconds": 999999,
                },
                "wide-codex": {
                    "main": False,
                    "child": True,
                    "intervalSeconds": 5000,
                    "maxSeconds": 100,
                },
            }
        },
    )
    settings = read_keep_warm_settings(store, "resolve@example.com")
    assert keep_warm_for_agent(settings, None, "claude") == ResolvedAgentKeepWarm(
        main=False, child=False, interval_s=3300, max_s=14400
    )
    assert keep_warm_for_agent(settings, "absent", "claude") == ResolvedAgentKeepWarm(
        main=False, child=False, interval_s=3300, max_s=14400
    )
    assert keep_warm_for_agent(settings, "defaulted", "claude") == ResolvedAgentKeepWarm(
        main=True, child=True, interval_s=3300, max_s=14400
    )
    assert keep_warm_for_agent(settings, "defaulted", "codex") == ResolvedAgentKeepWarm(
        main=True, child=True, interval_s=1500, max_s=14400
    )
    assert keep_warm_for_agent(settings, "tight-claude", "claude") == ResolvedAgentKeepWarm(
        main=True, child=False, interval_s=300, max_s=172800
    )
    assert keep_warm_for_agent(settings, "wide-codex", "codex") == ResolvedAgentKeepWarm(
        main=False, child=True, interval_s=1740, max_s=3600
    )


def test_keep_warm_default_and_exception_precedence_survive_shallow_patch(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "resolve@example.com",
        "keep_warm",
        {
            "default": {
                "main": True,
                "child": True,
                "maxSeconds": 7200,
                "coldAfterSeconds": 45,
                "intervalSeconds": 100,
            },
            "agents": {
                "harness:codex-native": {"main": True, "child": False},
                "legacy-agent": {"main": False, "child": True, "intervalSeconds": 1200},
                "ca_42": {"main": False, "child": False},
            },
        },
    )
    store.patch_namespace("resolve@example.com", "keep_warm", {"hostOfflineArchiveSeconds": 0})
    stored = store.get("resolve@example.com")["settings"]["keep_warm"]
    assert stored["default"]["maxSeconds"] == 7200
    assert set(stored["agents"]) == {"harness:codex-native", "legacy-agent", "ca_42"}
    settings = read_keep_warm_settings(store, "resolve@example.com")
    assert settings.default == AgentKeepWarm(True, True, None, 7200, 60)
    assert settings.host_offline_archive_s == 0
    assert keep_warm_for_agent(settings, None, "claude").interval_s == 3300
    assert keep_warm_for_agent(settings, None, "codex").interval_s == 1500
    assert keep_warm_for_agent(
        settings, "new-agent", "codex", harness="codex-native"
    ) == ResolvedAgentKeepWarm(True, False, 1500, 14400)
    assert keep_warm_for_agent(
        settings, "legacy-agent", "codex", harness="codex-native"
    ) == ResolvedAgentKeepWarm(False, True, 1200, 14400)
    assert keep_warm_for_agent(
        settings, "legacy-agent", "codex", template_id="ca_42", harness="codex-native"
    ) == ResolvedAgentKeepWarm(False, False, 1500, 14400)


def test_clamp_host_offline_archive_s_keeps_zero_and_clamps() -> None:
    """0 disables auto-archive and stays 0; other values take the shared bounds."""
    assert clamp_host_offline_archive_s(0) == 0
    assert clamp_host_offline_archive_s(100) == 3600
    assert clamp_host_offline_archive_s(14400) == 14400
    assert clamp_host_offline_archive_s(999999) == 172800


def test_migrate_legacy_keep_warm_writes_rows_for_the_given_agents(db_uri: str) -> None:
    """The migration writes one row per given agent and stamps the write."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "mig@example.com",
        "session_collab",
        {
            "childKeepWarmEnabled": True,
            "childKeepWarmClaudeIntervalSeconds": 3000,
            "childKeepWarmCodexIntervalSeconds": 1200,
        },
    )
    wrote = migrate_legacy_keep_warm(
        store,
        "mig@example.com",
        [("agent-claude", "claude"), ("agent-codex", "codex")],
        now=111,
    )
    assert wrote is True
    envelope = store.get("mig@example.com")
    assert envelope is not None
    assert envelope["settings"]["keep_warm"] == {
        "agents": {
            "agent-claude": {
                "main": False,
                "child": True,
                "intervalSeconds": 3000,
                "maxSeconds": 14400,
            },
            "agent-codex": {
                "main": False,
                "child": True,
                "intervalSeconds": 1200,
                "maxSeconds": 14400,
            },
        },
        "hostOfflineArchiveSeconds": 0,
        "migratedFromLegacyAt": 111,
    }
    # The legacy keys are never changed or deleted.
    collab = read_collab_settings(store, "mig@example.com")
    assert collab.keep_warm_enabled is True
    assert (collab.keep_warm_claude_interval_s, collab.keep_warm_codex_interval_s) == (3000, 1200)
    # A second run is a no-op: the namespace now exists.
    assert (
        migrate_legacy_keep_warm(store, "mig@example.com", [("other", "claude")], now=222) is False
    )
    envelope = store.get("mig@example.com")
    assert envelope is not None
    assert envelope["settings"]["keep_warm"]["migratedFromLegacyAt"] == 111


def test_migrate_legacy_keep_warm_noops_when_namespace_exists_or_legacy_off(
    db_uri: str,
) -> None:
    """No namespace and no legacy switch means nothing is ever written."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    assert migrate_legacy_keep_warm(None, "none@example.com", [("a", "claude")], now=1) is False
    assert migrate_legacy_keep_warm(store, None, [("a", "claude")], now=1) is False

    # Legacy switch off (the default): nothing written.
    assert migrate_legacy_keep_warm(store, "off@example.com", [("a", "claude")], now=1) is False
    assert read_keep_warm_settings(store, "off@example.com").present is False

    # Legacy switch on but collaboration disabled: the legacy sweeper required
    # both flags, so nothing is written.
    store.patch_namespace(
        "disabled@example.com",
        "session_collab",
        {"enabled": False, "childKeepWarmEnabled": True},
    )
    assert (
        migrate_legacy_keep_warm(store, "disabled@example.com", [("a", "claude")], now=1) is False
    )
    assert read_keep_warm_settings(store, "disabled@example.com").present is False

    # Namespace already present: no-op even with the legacy switch on.
    store.patch_namespace("on@example.com", "session_collab", {"childKeepWarmEnabled": True})
    existing = {
        "agents": {"a": {"main": True, "child": False, "intervalSeconds": 600, "maxSeconds": 7200}}
    }
    store.patch_namespace("on@example.com", "keep_warm", existing)
    assert migrate_legacy_keep_warm(store, "on@example.com", [("b", "codex")], now=2) is False
    envelope = store.get("on@example.com")
    assert envelope is not None
    assert envelope["settings"]["keep_warm"] == existing


def test_migrate_legacy_keep_warm_leaves_later_agents_off(db_uri: str) -> None:
    """Scenario 27: an agent created after the migration is absent = off."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace("late@example.com", "session_collab", {"childKeepWarmEnabled": True})
    assert migrate_legacy_keep_warm(store, "late@example.com", [("agent-old", "claude")], now=7)
    settings = read_keep_warm_settings(store, "late@example.com")
    assert keep_warm_for_agent(settings, "agent-new", "claude") == ResolvedAgentKeepWarm(
        main=False, child=False, interval_s=3300, max_s=14400
    )
    assert keep_warm_for_agent(settings, "agent-old", "claude") == ResolvedAgentKeepWarm(
        main=False, child=True, interval_s=3300, max_s=14400
    )


def test_migrate_legacy_keep_warm_returns_false_on_store_error() -> None:
    """A store failure logs and returns False instead of raising."""

    class _FailingStore:
        def get(self, user_id: str) -> object:
            return {
                "version": 1,
                "settings": {"session_collab": {"childKeepWarmEnabled": True}},
            }

        def patch_namespace(self, *args: object, **kwargs: object) -> None:
            raise SQLAlchemyError("database unavailable")

    assert (
        migrate_legacy_keep_warm(_FailingStore(), "err@example.com", [("a", "claude")], now=1)
        is False
    )


def test_migrate_legacy_keep_warm_returns_false_when_the_read_fails() -> None:
    """A transient read failure is not an absent namespace: nothing is written."""

    class _FlakyStore:
        def __init__(self) -> None:
            self.get_calls = 0
            self.patch_calls: list[object] = []

        def get(self, user_id: str) -> object:
            self.get_calls += 1
            if self.get_calls == 1:
                raise SQLAlchemyError("database unavailable")
            return {
                "version": 1,
                "settings": {"session_collab": {"childKeepWarmEnabled": True}},
            }

        def patch_namespace(self, *args: object, **kwargs: object) -> None:
            self.patch_calls.append(args)

    store = _FlakyStore()
    assert migrate_legacy_keep_warm(store, "err@example.com", [("a", "claude")], now=1) is False
    assert store.get_calls == 1
    assert store.patch_calls == []


class _OwnerGrantStore:
    """Minimal permission store returning fixed grants for owner resolution."""

    def __init__(self, grants: list[object]) -> None:
        self._grants = grants

    def list_for_session(
        self, conversation_id: str, limit: int = 1000
    ) -> tuple[list[object], None]:
        return self._grants, None


def test_approval_timeout_owner_resolution() -> None:
    """S16: local mode resolves to the reserved user; accounts need an owner grant."""
    assert (
        _approval_timeout_owner("conv_1", auth_provider=None, permission_store=None)
        == RESERVED_USER_LOCAL
    )

    provider = _HeaderAuthProvider()
    assert _approval_timeout_owner("conv_1", auth_provider=provider, permission_store=None) is None

    owner = SimpleNamespace(level=LEVEL_OWNER, user_id="owner@example.com")
    assert (
        _approval_timeout_owner(
            "conv_1",
            auth_provider=provider,
            permission_store=_OwnerGrantStore([owner]),
        )
        == "owner@example.com"
    )

    member = SimpleNamespace(level=LEVEL_EDIT, user_id="member@example.com")
    assert (
        _approval_timeout_owner(
            "conv_1",
            auth_provider=provider,
            permission_store=_OwnerGrantStore([member]),
        )
        is None
    )


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_calling_defaults_namespaces(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Calling defaults use a revisioned write route; carry-over remains a preference patch."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "calling@example.com"}
        master = {"workstation": {"codex": {"model": "gpt-6-sol", "effort": "high"}}}
        patched = await client.patch(
            "/v1/me/preferences/calling_defaults",
            headers=headers,
            json={"value": master},
        )
        assert patched.status_code == 409, patched.text

        last = {"enabled": True, "p:proj": {"workstation": {"last_agent_id": "codex-sdk"}}}
        patched = await client.patch(
            "/v1/me/preferences/calling_last",
            headers=headers,
            json={"value": last},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["calling_last"] == last


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_approval_timeout_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The new namespace is in the allowlist and survives the API round trip."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "timeout@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/approval_timeout",
            headers=headers,
            json={"value": {"timeoutMinutes": 45, "stopTurn": False}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["approval_timeout"] == {
            "timeoutMinutes": 45,
            "stopTurn": False,
        }

        assert read_approval_timeout(
            SqlAlchemyUserPreferencesStore(db_uri), "timeout@example.com"
        ) == ApprovalTimeout(timeout_s=2700.0, stop_turn=False)


@pytest.mark.asyncio
async def test_preferences_api_syncs_worktree_defaults_per_user(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The worktree default survives a device reload and stays user-scoped."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "alice@example.test"}
        for enabled in (True, False):
            patched = await client.patch(
                "/v1/me/preferences/worktree_defaults",
                headers=headers,
                json={"value": {"alwaysUseWorktree": enabled}},
            )
            assert patched.status_code == 200, patched.text
            loaded = await client.get("/v1/me", headers=headers)
            assert loaded.json()["preferences"]["settings"]["worktree_defaults"] == {
                "alwaysUseWorktree": enabled
            }
        other = await client.get("/v1/me", headers={"x-test-user": "bob@example.test"})
        assert other.json()["preferences"] is None


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_host_colors_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The host_colors namespace is allowlisted and merges one host per patch."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "hostcolors@example.com"}
        first_host = {"51dc949aba31e24ca8f047d6fba31a0d": "teal"}
        patched = await client.patch(
            "/v1/me/preferences/host_colors",
            headers=headers,
            json={"value": first_host},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["host_colors"] == first_host

        # One-key patch: a second host colour merges without clobbering the
        # first, which is what keeps concurrent per-host picks safe.
        second_host = {"9b2ec6de30f5e014c7056afe505510c3": "amber"}
        patched = await client.patch(
            "/v1/me/preferences/host_colors",
            headers=headers,
            json={"value": second_host},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["host_colors"] == {**first_host, **second_host}


@pytest.mark.asyncio
async def test_preferences_api_accepts_host_badges_and_file_browser_namespaces(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """host_badges merges per-host keys and file_browser merges independent top-level keys."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "filebrowser@example.com"}

        first_badge = {"host-1": {"pattern": "dashed", "label": "T"}}
        patched = await client.patch(
            "/v1/me/preferences/host_badges",
            headers=headers,
            json={"value": first_badge},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["host_badges"] == first_badge

        # Two devices editing different hosts do not overwrite each other.
        second_badge = {"host-2": {"pattern": "dotted", "label": "HD"}}
        patched = await client.patch(
            "/v1/me/preferences/host_badges",
            headers=headers,
            json={"value": second_badge},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["host_badges"] == {**first_badge, **second_badge}

        # Reset tombstone persists cleanly.
        reset_badge = {"host-1": {"pattern": "auto", "label": ""}}
        patched = await client.patch(
            "/v1/me/preferences/host_badges",
            headers=headers,
            json={"value": reset_badge},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["host_badges"] == {**second_badge, **reset_badge}

        # file_browser merges independent top-level keys across patches.
        favorites_patch = {"favorites": [{"hostId": "host-1", "path": "/opt/work/project"}]}
        patched = await client.patch(
            "/v1/me/preferences/file_browser",
            headers=headers,
            json={"value": favorites_patch},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["file_browser"] == favorites_patch

        aliases_patch = {"aliases": {"host:host-1:/opt/work/project": "demo"}}
        patched = await client.patch(
            "/v1/me/preferences/file_browser",
            headers=headers,
            json={"value": aliases_patch},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["file_browser"] == {
            **favorites_patch,
            **aliases_patch,
        }

        marker_patch = {"sendViewingMarker": "checked"}
        patched = await client.patch(
            "/v1/me/preferences/file_browser",
            headers=headers,
            json={"value": marker_patch},
        )
        assert patched.status_code == 200, patched.text
        expected_file_browser = {**favorites_patch, **aliases_patch, **marker_patch}
        assert patched.json()["settings"]["file_browser"] == expected_file_browser

        synced_me = await client.get("/v1/me", headers=headers)
        assert synced_me.status_code == 200, synced_me.text
        assert synced_me.json()["preferences"]["settings"]["host_badges"] == {
            **second_badge,
            **reset_badge,
        }
        assert synced_me.json()["preferences"]["settings"]["file_browser"] == expected_file_browser


@pytest.mark.asyncio
async def test_preferences_api_validates_and_merges_the_task_board_namespace(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    headers = {"x-test-user": "board@example.test"}
    initial = {
        "hostAliases": {"host-1": "desk"},
        "pins": {"tasks": ["task-1"], "groups": []},
        "pinnedQuota": ["account-1"],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        saved = await client.put(
            "/v1/me/preferences",
            headers=headers,
            json={"version": 1, "settings": {"task_board": initial}},
        )
        assert saved.status_code == 200, saved.text
        patch_url = "/v1/me/preferences/task_board"
        updated = await client.patch(
            patch_url,
            headers=headers,
            json={"value": {"replyTier": True, "defaultView": "overview"}},
        )
        assert updated.status_code == 200, updated.text
        # The account order replaces the old pins; saving it clears them.
        ordered = await client.patch(
            patch_url,
            headers=headers,
            json={"value": {"quotaOrder": ["account-2", "account-1"], "pinnedQuota": []}},
        )
        assert ordered.status_code == 200, ordered.text
        doc_filter = {"id": "design", "name": "Designs", "suffix": "_design.md html"}
        saved = await client.patch(
            patch_url,
            headers=headers,
            json={"value": {"docFilters": [doc_filter], "askPrefixes": ["Need input:"]}},
        )
        assert saved.status_code == 200, saved.text
        # Unknown fields and nested keys are rejected, including on partial PATCH.
        for invalid in (
            {"replyTier": "yes"},
            {"defaultView": "unknown"},
            {"maxUnits": 0},
            {"doneDays": True},
            {"lodStation": True},
            {"refresh": 17},
            {"hostAliases": []},
            {"extraBoardKey": True},
            {"laneOrder": [False]},
            {"savedViews": [None]},
            {
                "savedViews": [
                    {"id": "view", "name": "Example", "filters": {"extra": "x"}, "mode": "host"}
                ]
            },
            {"savedFilters": [{"id": "filter", "name": "Example", "filters": {"project": False}}]},
            {"routeScope": 123},
            {"pins": {"other": ["task-1"]}},
            {"quotaOrder": [1]},
            {"askPrefixes": [""]},
            {"askPrefixes": ["x" * 81]},
            {"quotaOrder": [f"account-{index}" for index in range(65)]},
            {"docFilters": [{"id": "d", "name": "D", "kind": "video"}]},
            {"docFilters": [{"id": "d", "name": "D", "extra": True}]},
            {"docFilters": [{"id": f"d{index}", "name": "D"} for index in range(21)]},
        ):
            rejected = await client.patch(patch_url, headers=headers, json={"value": invalid})
            assert rejected.status_code == 422, rejected.text
        account = await client.get("/v1/me", headers=headers)
        assert account.json()["preferences"]["settings"]["task_board"] == {
            **initial,
            "replyTier": True,
            "defaultView": "overview",
            "quotaOrder": ["account-2", "account-1"],
            "pinnedQuota": [],
            "docFilters": [doc_filter],
            "askPrefixes": ["Need input:"],
        }
        other = await client.get("/v1/me", headers={"x-test-user": "other@example.test"})
        assert other.json()["preferences"] is None


@pytest.mark.asyncio
async def test_task_board_import_keeps_current_fields_and_alias_edits_merge_by_host(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    headers = {"x-test-user": "board@example.test"}
    url = "/v1/me/preferences/task_board"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        latest = {"replyTier": True, "theme": "dark", "hostAliases": {"first": "desk"}}
        assert (
            await client.patch(url, headers=headers, json={"value": latest})
        ).status_code == 200
        legacy = {"refresh": None, "theme": "light", "pins": {"tasks": ["task-1"]}}
        imported = await client.patch(
            url, headers=headers, json={"value": {}, "task_board_import": legacy}
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["settings"]["task_board"] == {**latest, "pins": legacy["pins"]}
        added = await client.patch(
            url,
            headers=headers,
            json={"value": {}, "task_board_host_aliases": {"second": "bench"}},
        )
        assert added.status_code == 200, added.text
        assert added.json()["settings"]["task_board"]["hostAliases"] == {
            "first": "desk",
            "second": "bench",
        }
        removed = await client.patch(
            url, headers=headers, json={"value": {}, "task_board_host_aliases": {"first": None}}
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["settings"]["task_board"]["hostAliases"] == {"second": "bench"}


@pytest.mark.asyncio
async def test_task_board_legacy_row_keeps_me_and_sibling_patch_available(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    owner = "legacy-board@example.test"
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    SqlAlchemyUserPreferencesStore(db_uri).initialize(owner, {"version": 1, "settings": {}})
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id=owner,
                key="settings.task_board",
                value=json.dumps({"refresh": None, "theme": "dark", "laneOrder": [False]}),
            )
        )
        session.commit()
    headers = {"x-test-user": owner}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        me = await client.get("/v1/me", headers=headers)
        assert me.status_code == 200, me.text
        assert me.json()["preferences"]["settings"]["task_board"] == {"theme": "dark"}
        sibling = await client.patch(
            "/v1/me/preferences/host_colors", headers=headers, json={"value": {"host-1": "teal"}}
        )
        assert sibling.status_code == 200, sibling.text
        assert sibling.json()["settings"] == {
            "task_board": {"theme": "dark"},
            "host_colors": {"host-1": "teal"},
        }
        rejected = await client.patch(
            "/v1/me/preferences/task_board",
            headers=headers,
            json={"value": {"refresh": None}},
        )
        assert rejected.status_code == 422


@pytest.mark.asyncio
async def test_task_board_whole_alias_map_preserves_older_clients_removal(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_preferences_app(db_uri, tmp_path))
    headers = {"x-test-user": "board@example.test"}
    url = "/v1/me/preferences/task_board"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.patch(
            url,
            headers=headers,
            json={"value": {"hostAliases": {"first": "desk", "second": "bench"}}},
        )
        assert first.status_code == 200, first.text
        cleaned = await client.patch(
            url,
            headers=headers,
            json={"value": {"hostAliases": {"second": "bench"}}},
        )
        assert cleaned.status_code == 200, cleaned.text
        assert cleaned.json()["settings"]["task_board"]["hostAliases"] == {"second": "bench"}


@pytest.mark.asyncio
async def test_preferences_api_replaces_instruction_grid_lists(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "grid@example.test"}
        for value in (
            {"hosts": ["h1"], "agents": ["codex"]},
            {"hosts": [], "agents": ["codex", "claude"]},
        ):
            patched = await client.patch(
                "/v1/me/preferences/instruction_grid",
                headers=headers,
                json={"value": value},
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["settings"]["instruction_grid"] == value


@pytest.mark.asyncio
async def test_preferences_api_merges_stale_device_dismissals_and_prunes_old_ones(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dismissals merge per detection instant; entries older than 30 days age out."""
    import omnigent.server.user_preferences_store as store_module

    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.now))

    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    flag_a = "2026-10-07T06:22:16+00:00"
    flag_b = "2026-10-07T07:22:16+00:00"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "runaway@example.com"}
        # Device A dismisses one detection instant.
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag_a: int(clock.now * 1000)}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {flag_a: int(clock.now * 1000)}

        # Device B holds a stale snapshot with only its own instant; the
        # per-key merge keeps A's dismissal as well.
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag_b: int(clock.now * 1000) + 60_000}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {
            flag_a: int(clock.now * 1000),
            flag_b: int(clock.now * 1000) + 60_000,
        }

        # 31 days later the first entry is past retention: the next write
        # drops it while the fresh dismissal stays.
        clock.now += 31 * 24 * 60 * 60
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag_b: int(clock.now * 1000)}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {flag_b: int(clock.now * 1000)}


@pytest.mark.asyncio
async def test_preferences_api_never_moves_a_runaway_dismissal_touch_backwards(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale device's older dismissed-at cannot lower the stored touch."""
    import omnigent.server.user_preferences_store as store_module

    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.now))

    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    flag = "2026-10-07T06:22:16+00:00"
    stored_touch = int(clock.now * 1000)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "runaway-stale@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag: stored_touch}},
        )
        assert patched.status_code == 200, patched.text

        # A second device still holds the previous day's snapshot of the key.
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag: stored_touch - 24 * 60 * 60 * 1000}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {flag: stored_touch}


@pytest.mark.asyncio
async def test_preferences_api_keeps_a_retouched_runaway_dismissal_and_prunes_untouched_ones(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daily re-touches keep an entry past 30 days; untouched ones still drop."""
    import omnigent.server.user_preferences_store as store_module

    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.now))

    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    day_s = 24 * 60 * 60
    flag_retouched = "2026-09-01T06:22:16+00:00"
    flag_untouched = "2026-09-02T06:22:16+00:00"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "runaway-retouch@example.com"}
        # Both episodes were dismissed 40 days ago.
        clock.now -= 40 * day_s
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={
                "value": {
                    flag_retouched: int(clock.now * 1000),
                    flag_untouched: int(clock.now * 1000),
                }
            },
        )
        assert patched.status_code == 200, patched.text

        # One was re-touched yesterday while its detection stayed confirmed.
        clock.now += 39 * day_s
        retouched_at = int(clock.now * 1000)
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {flag_retouched: retouched_at}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {flag_retouched: retouched_at}

        # The next write drops the entry no client touched for over 30 days
        # while the re-touched entry survives.
        clock.now += day_s
        patched = await client.patch(
            "/v1/me/preferences/runner_log_warnings",
            headers=headers,
            json={"value": {}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["runner_log_warnings"] == {flag_retouched: retouched_at}


def test_touch_runner_log_warning_dismissals_refreshes_only_stale_dismissed_flags(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server touch refreshes every stale dismissal and never adds a flag.

    Any user holding the dismissal is refreshed, e.g. a viewer of a shared
    session who never owned it; accounts mode skips users without an account.
    """
    import omnigent.server.user_preferences_store as store_module

    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.now))
    store = SqlAlchemyUserPreferencesStore(db_uri)
    flag = "2026-10-07T06:22:16+00:00"
    other_flag = "2026-10-06T06:22:16+00:00"
    now_ms = clock.now * 1000.0
    day_ms = 24 * 60 * 60 * 1000

    accounts = SqlAlchemyAccountStore(db_uri)
    for user in ("owner@example.com", "viewer@example.com"):
        accounts.create_user_with_password(user, "test-password-hash")
    store.patch_namespace(
        "owner@example.com",
        "runner_log_warnings",
        {flag: now_ms - 2 * day_ms, other_flag: now_ms - 2 * day_ms},
    )
    store.patch_namespace("viewer@example.com", "runner_log_warnings", {flag: now_ms - 3 * day_ms})
    store.patch_namespace("fresh@example.com", "runner_log_warnings", {flag: now_ms - day_ms / 2})
    store.patch_namespace(
        "undismissed@example.com", "runner_log_warnings", {other_flag: now_ms - 2 * day_ms}
    )
    store.patch_namespace(
        "no-account@example.com", "runner_log_warnings", {flag: now_ms - 2 * day_ms}
    )
    store.patch_namespace("garbage@example.com", "runner_log_warnings", [1, 2])
    store.initialize("empty@example.com", {"version": 1, "settings": {}})
    with workspace_scope(101):
        store.patch_namespace(
            "elsewhere@example.com", "runner_log_warnings", {flag: now_ms - 2 * day_ms}
        )
    # A row that no longer decodes must not hide the other users.
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id="corrupt@example.com",
                key="settings.runner_log_warnings",
                value="{not json",
            )
        )
        session.commit()

    def dismissals(user: str) -> object:
        return store.get(user)["settings"]["runner_log_warnings"]

    # Accounts mode: only users with a live account row are written.
    assert (
        touch_runner_log_warning_dismissals(store, flag, create_if_missing=False, now_ms=now_ms)
        == 2
    )
    assert dismissals("owner@example.com") == {flag: now_ms, other_flag: now_ms - 2 * day_ms}
    assert dismissals("viewer@example.com") == {flag: now_ms}
    assert dismissals("no-account@example.com") == {flag: now_ms - 2 * day_ms}

    # Auth off: the same refresh reaches a user with no account row.
    assert (
        touch_runner_log_warning_dismissals(store, flag, create_if_missing=True, now_ms=now_ms)
        == 1
    )
    assert dismissals("no-account@example.com") == {flag: now_ms}
    assert dismissals("fresh@example.com") == {flag: now_ms - day_ms / 2}
    assert dismissals("undismissed@example.com") == {other_flag: now_ms - 2 * day_ms}
    assert dismissals("garbage@example.com") == [1, 2]
    assert store.get("empty@example.com") == {"version": 1, "settings": {}}
    with workspace_scope(101):
        assert dismissals("elsewhere@example.com") == {flag: now_ms - 2 * day_ms}


@pytest.mark.parametrize("accounts_mode", [False, True])
@pytest.mark.asyncio
async def test_app_runaway_hook_follows_the_preferences_account_policy(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accounts_mode: bool,
) -> None:
    """Outside accounts mode the app refreshes a header identity with no account row."""
    import omnigent.server.routes.host_tunnel as host_tunnel

    hooks: list[Any] = []
    real_router = host_tunnel.create_host_tunnel_router

    def _capture(*args: Any, **kwargs: Any) -> Any:
        hooks.append(kwargs["on_runner_log_runaway"])
        return real_router(*args, **kwargs)

    monkeypatch.setattr(host_tunnel, "create_host_tunnel_router", _capture)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts-runaway-hook"))
    auth_provider = _AccountsAuthProvider() if accounts_mode else _HeaderAuthProvider()
    store = SqlAlchemyUserPreferencesStore(db_uri)
    create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=auth_provider,
        user_preferences_store=store,
        host_store=HostStore(db_uri),
    )
    if isinstance(auth_provider, _AccountsAuthProvider):
        auth_provider._source = "accounts"
    flag = "2026-10-07T06:22:16+00:00"
    stale = time.time() * 1000.0 - 2 * 24 * 60 * 60 * 1000
    user = "header-user@example.com"
    store.patch_namespace(user, "runner_log_warnings", {flag: stale})

    await hooks[0](flag)

    refreshed = store.get(user)["settings"]["runner_log_warnings"][flag]
    assert (refreshed == stale) is accounts_mode


def test_server_touched_dismissal_survives_a_stale_device_patch(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device's 40-day-old snapshot cannot age a server touch back out."""
    import omnigent.server.user_preferences_store as store_module

    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.now))
    store = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "stale-device@example.com"
    flag = "2026-09-01T06:22:16+00:00"
    day_s = 24 * 60 * 60

    SqlAlchemyAccountStore(db_uri).create_user_with_password(owner, "test-password-hash")
    clock.now -= 40 * day_s
    stale_touch = int(clock.now * 1000)
    store.patch_namespace(owner, "runner_log_warnings", {flag: stale_touch})

    # The host keeps confirming the detection, so the server touches yesterday.
    clock.now += 39 * day_s
    touched_at = clock.now * 1000.0
    assert (
        touch_runner_log_warning_dismissals(
            store, flag, create_if_missing=False, now_ms=touched_at
        )
        == 1
    )

    # The stale device patches its 40-day-old touch; the per-key merge keeps
    # the newer server touch and the prune spares it.
    clock.now += day_s
    merged = store.patch_namespace(owner, "runner_log_warnings", {flag: stale_touch})
    assert merged["settings"]["runner_log_warnings"] == {flag: touched_at}


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_keep_warm_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The keep_warm namespace is allowlisted by the API and reads back resolved."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "keepwarm@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/keep_warm",
            headers=headers,
            json={
                "value": {
                    "agents": {
                        "agent-a": {
                            "main": True,
                            "child": False,
                            "intervalSeconds": 10,
                            "maxSeconds": 7200,
                        }
                    },
                    "hostOfflineArchiveSeconds": 0,
                }
            },
        )
        assert patched.status_code == 200, patched.text

    settings = read_keep_warm_settings(
        SqlAlchemyUserPreferencesStore(db_uri), "keepwarm@example.com"
    )
    assert settings.host_offline_archive_s == 0
    assert keep_warm_for_agent(settings, "agent-a", "claude") == ResolvedAgentKeepWarm(
        main=True, child=False, interval_s=300, max_s=7200
    )
    assert keep_warm_for_agent(settings, "agent-b", "codex") == ResolvedAgentKeepWarm(
        main=False, child=False, interval_s=1500, max_s=14400
    )


_ENTRY_TEMPLATE = "{entry}/.worktrees/{repo}/{branch}"


def test_store_accepts_and_clears_the_worktree_location_namespace(db_uri: str) -> None:
    """A valid template stores and reads back; ``null`` value and patch both unset."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    patched = store.patch_namespace(
        "alice@example.com", "worktree_location", {"pathTemplate": _ENTRY_TEMPLATE}
    )
    assert patched["settings"]["worktree_location"] == {"pathTemplate": _ENTRY_TEMPLATE}
    assert read_worktree_path_template(store, "alice@example.com") == _ENTRY_TEMPLATE

    # An explicit {"pathTemplate": null} keeps the namespace with no template.
    patched = store.patch_namespace(
        "alice@example.com", "worktree_location", {"pathTemplate": None}
    )
    assert patched["settings"]["worktree_location"] == {"pathTemplate": None}
    assert read_worktree_path_template(store, "alice@example.com") is None

    removed = store.patch_namespace("alice@example.com", "worktree_location", None)
    assert "worktree_location" not in removed["settings"]
    assert read_worktree_path_template(store, "alice@example.com") is None


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("a string", "worktree_location must be an object"),
        ({"template": "x"}, "unsupported worktree_location key: template"),
        ({"pathTemplate": 42}, "must be a string or null"),
        ({"pathTemplate": ""}, "must not be empty"),
        ({"pathTemplate": "wt/{branch}"}, "must contain {repo}"),
        ({"pathTemplate": "{entry}/{repo}"}, "must contain {branch}"),
        ({"pathTemplate": "{unknown}/{repo}/{branch}"}, "unknown token"),
        ({"pathTemplate": "{entry}/wt/{repo}/{branch"}, "stray"),
        ({"pathTemplate": "{entry}/../{repo}/{branch}"}, "must not contain '.' or '..'"),
        ({"pathTemplate": "{entry}/~/x/{repo}/{branch}"}, "only as the whole first segment"),
        ({"pathTemplate": "{entry}/" + "a" * 510 + "/{repo}/{branch}"}, "at most 512"),
        ({"pathTemplate": "{entry}/wt\t/{repo}/{branch}"}, "control characters"),
    ],
)
def test_store_rejects_invalid_worktree_location_values(
    db_uri: str, value: object, match: str
) -> None:
    """Write validation runs the template grammar; a refusal writes no row."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    with pytest.raises(UserPreferencesValidationError, match=match):
        store.patch_namespace("alice@example.com", "worktree_location", value)
    # The refusal happened before the write transaction: no rows at all.
    assert store.get("alice@example.com") is None


def test_stored_worktree_location_under_an_older_rule_still_reads(db_uri: str) -> None:
    """A stored value a newer rule would reject never breaks the envelope.

    Write validation lives only on the incoming value, so a template stored
    under an older rule survives ``_assemble_envelope``: sibling namespaces
    keep reading and patching, and the reader returns the string unchanged
    (the host re-validates it before rendering).
    """
    store = SqlAlchemyUserPreferencesStore(db_uri)
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=0,
                user_id="alice@example.com",
                key="settings.version",
                value="1",
            )
        )
        session.add(
            SqlPreference(
                workspace_id=0,
                user_id="alice@example.com",
                key="settings.worktree_location",
                value='{"pathTemplate":"wt/{branch}"}',
            )
        )
        session.commit()

    envelope = store.get("alice@example.com")
    assert envelope is not None
    assert envelope["settings"]["worktree_location"] == {"pathTemplate": "wt/{branch}"}
    assert read_worktree_path_template(store, "alice@example.com") == "wt/{branch}"

    merged = store.patch_namespace("alice@example.com", "usage_context", {"visible": True})
    assert merged["settings"]["worktree_location"] == {"pathTemplate": "wt/{branch}"}
    assert merged["settings"]["usage_context"] == {"visible": True}


def test_read_worktree_path_template_defaults_on_missing_store_owner_or_namespace(
    db_uri: str,
) -> None:
    """Every gap resolves to ``None`` — the upstream sibling layout."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    assert read_worktree_path_template(None, "alice@example.com") is None
    assert read_worktree_path_template(store, None) is None
    assert read_worktree_path_template(store, "alice@example.com") is None


def test_read_worktree_path_template_tolerates_bad_rows_and_shapes() -> None:
    """A corrupt row or malformed value never fails a worktree create."""

    class _RaisingStore:
        def get(self, user_id: str) -> None:
            raise UserPreferencesValidationError("stored preferences are invalid JSON")

    class _ValueErrorStore:
        def get(self, user_id: str) -> None:
            raise ValueError("oversized integer in stored preferences")

    class _DatabaseErrorStore:
        def get(self, user_id: str) -> None:
            raise OperationalError("select", {}, Exception("down"))

    class _ShapeStore:
        def __init__(self, value: object) -> None:
            self._value = value

        def get(self, user_id: str) -> object:
            return self._value

    assert read_worktree_path_template(_RaisingStore(), "alice@example.com") is None
    assert read_worktree_path_template(_ValueErrorStore(), "alice@example.com") is None
    assert read_worktree_path_template(_DatabaseErrorStore(), "alice@example.com") is None
    assert read_worktree_path_template(_ShapeStore([]), "alice@example.com") is None
    assert (
        read_worktree_path_template(
            _ShapeStore({"settings": {"worktree_location": "compact"}}),
            "alice@example.com",
        )
        is None
    )
    assert (
        read_worktree_path_template(
            _ShapeStore({"settings": {"worktree_location": {"pathTemplate": None}}}),
            "alice@example.com",
        )
        is None
    )
    assert (
        read_worktree_path_template(
            _ShapeStore({"settings": {"worktree_location": {"pathTemplate": ""}}}),
            "alice@example.com",
        )
        is None
    )
    assert (
        read_worktree_path_template(
            _ShapeStore({"settings": {"worktree_location": {"pathTemplate": 42}}}),
            "alice@example.com",
        )
        is None
    )
    assert (
        read_worktree_path_template(
            _ShapeStore({"settings": {"worktree_location": {"pathTemplate": _ENTRY_TEMPLATE}}}),
            "alice@example.com",
        )
        == _ENTRY_TEMPLATE
    )


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_worktree_location_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The worktree_location namespace is allowlisted by the API and reads back."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "worktree@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/worktree_location",
            headers=headers,
            json={"value": {"pathTemplate": _ENTRY_TEMPLATE}},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["worktree_location"] == {"pathTemplate": _ENTRY_TEMPLATE}

    assert (
        read_worktree_path_template(SqlAlchemyUserPreferencesStore(db_uri), "worktree@example.com")
        == _ENTRY_TEMPLATE
    )


@pytest.mark.asyncio
async def test_preferences_api_rejects_an_invalid_worktree_location_template(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """A 422 detail carries the template rule verbatim; nothing is stored."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "worktree@example.com"}
        refused = await client.patch(
            "/v1/me/preferences/worktree_location",
            headers=headers,
            json={"value": {"pathTemplate": "wt/{branch}"}},
        )
        assert refused.status_code == 422, refused.text
        assert "must contain {repo}" in refused.json()["detail"]

        refused = await client.patch(
            "/v1/me/preferences/worktree_location",
            headers=headers,
            json={"value": {"other": "{entry}/{repo}/{branch}"}},
        )
        assert refused.status_code == 422, refused.text
        assert "unsupported worktree_location key: other" in refused.json()["detail"]

    assert (
        read_worktree_path_template(SqlAlchemyUserPreferencesStore(db_uri), "worktree@example.com")
        is None
    )


@pytest.mark.asyncio
async def test_preferences_api_clears_the_worktree_location_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """PATCH ``null`` removes the namespace; the reader defaults to ``None``."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "worktree@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/worktree_location",
            headers=headers,
            json={"value": {"pathTemplate": _ENTRY_TEMPLATE}},
        )
        assert patched.status_code == 200, patched.text

        cleared = await client.patch(
            "/v1/me/preferences/worktree_location",
            headers=headers,
            json={"value": None},
        )
        assert cleared.status_code == 200, cleared.text
        assert "worktree_location" not in cleared.json()["settings"]

    assert (
        read_worktree_path_template(SqlAlchemyUserPreferencesStore(db_uri), "worktree@example.com")
        is None
    )


@pytest.mark.asyncio
async def test_preferences_api_initialize_validates_worktree_location(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """PUT applies the same rule: an invalid template 422s and stores nothing."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "worktree@example.com"}
        refused = await client.put(
            "/v1/me/preferences",
            headers=headers,
            json={
                "version": 1,
                "settings": {"worktree_location": {"pathTemplate": "wt/{branch}"}},
            },
        )
        assert refused.status_code == 422, refused.text
        assert "must contain {repo}" in refused.json()["detail"]

        accepted = await client.put(
            "/v1/me/preferences",
            headers=headers,
            json={
                "version": 1,
                "settings": {"worktree_location": {"pathTemplate": _ENTRY_TEMPLATE}},
            },
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["settings"]["worktree_location"] == {
            "pathTemplate": _ENTRY_TEMPLATE
        }


@pytest.mark.asyncio
async def test_preferences_api_accepts_the_sidebar_layout_namespace(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """The sidebar layout namespace is allowlisted and round-trips whole values."""
    app = _preferences_app(db_uri, tmp_path)
    transport = httpx.ASGITransport(app=app)
    layout = {
        "version": 1,
        "sections": [
            {
                "id": "s1",
                "kind": "projects",
                "name": "Work",
                "maxRows": 10,
                "projectIds": ["p1", "p2"],
            },
            {"id": "s2", "kind": "other_projects", "name": "Projects", "maxRows": None},
            {"id": "s3", "kind": "other_sessions", "name": "Sessions", "maxRows": None},
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"x-test-user": "sidebar@example.com"}
        patched = await client.patch(
            "/v1/me/preferences/sidebar_layout",
            headers=headers,
            json={"value": layout},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["settings"]["sidebar_layout"] == layout

        synced_me = await client.get("/v1/me", headers=headers)
        assert synced_me.status_code == 200
        assert synced_me.json()["preferences"]["settings"]["sidebar_layout"] == layout


def test_keep_warm_cells_parse_host_and_identity_precedence(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "default": {"main": True, "coldAfterSeconds": 0},
            "agents": {"direct": {"main": True}},
            "cells": {
                "h1": {
                    "harness:codex": {"main": True, "intervalSeconds": 9999},
                    "direct": {"child": True, "maxSeconds": 1},
                    "ca_custom": {"coldAfterSeconds": 1},
                    "invalid": "ignored",
                },
                "": {"harness:codex": {"child": True}},
                "malformed": False,
            },
            "migratedToCellsAt": 123,
        },
    )
    settings = read_keep_warm_settings(store, "alice")
    assert settings.migrated_to_cells_at == 123
    assert keep_warm_for_agent(settings, "new", "codex", harness="codex", host_id="h1") == (
        ResolvedAgentKeepWarm(True, False, 1740, 14400)
    )
    assert keep_warm_for_agent(settings, "direct", "codex", harness="codex", host_id="h1") == (
        ResolvedAgentKeepWarm(False, True, 1500, 3600)
    )
    assert keep_warm_row(
        settings, host_id="h1", template_id="ca_custom", agent_id="direct", harness="codex"
    ) == AgentKeepWarm(False, False, None, 14400, 60)
    assert keep_warm_row(settings, host_id="new", agent_id="direct", harness="codex") == (
        AgentKeepWarm(False, False, None, 14400)
    )
    assert keep_warm_row(settings, harness="codex").child is True
    store.patch_namespace("alice", "keep_warm", {"cells": {}})
    assert read_keep_warm_settings(store, "alice").cells == {}
    assert keep_warm_row(read_keep_warm_settings(store, "alice"), agent_id="direct").main is False


def test_keep_warm_convert_live_shape_preserves_every_route(db_uri: str) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import product_agent_harnesses

    store = SqlAlchemyUserPreferencesStore(db_uri)
    products = product_agent_harnesses()
    names = {harness: name for name, harness in products.items()}
    direct = {
        harness: builtin_agent_id(names[harness])
        for harness in ("claude-native", "codex-native", "claude-sdk", "codex")
    }
    namespace = {
        "default": {"main": True, "child": True, "maxSeconds": 14400},
        "agents": {
            direct["claude-native"]: {"main": True, "child": True, "intervalSeconds": 3300},
            direct["codex-native"]: {"intervalSeconds": 1680},
            direct["claude-sdk"]: {"intervalSeconds": 3300},
            direct["codex"]: {"intervalSeconds": 1500},
        },
    }
    before = store.patch_namespace("alice", "keep_warm", namespace)
    identities = [
        KeepWarmIdentity(builtin_agent_id(name), harness) for name, harness in products.items()
    ] + [
        KeepWarmIdentity("polly", "claude-sdk"),
        KeepWarmIdentity("debby", "claude-sdk"),
        KeepWarmIdentity("session-only", "pi"),
        KeepWarmIdentity("copy", "claude-sdk", "ca_library"),
        KeepWarmIdentity("open-code", "opencode-native"),
    ]
    old = read_keep_warm_settings(store, "alice")
    preview = store.convert_keep_warm("alice", identities, ["h1", "h2"], dry_run=True)
    assert store.get("alice") == before
    expected = {
        "harness:ag-acp": {"main": True, "child": True},
        "harness:claude-native": {"main": True, "child": True},
        "harness:codex-native": {"intervalSeconds": 1680},
        "harness:pi-native": {"main": True, "child": True},
        "harness:pi": {"main": True, "child": True},
        "polly": {"main": True, "child": True},
        "debby": {"main": True, "child": True},
        "copy": {"main": True, "child": True},
    }
    assert preview["cells"] == {"": expected, "h1": expected, "h2": expected}
    expected_columns = sorted({*expected, "harness:claude-sdk", "harness:codex"})
    assert preview["columns"] == expected_columns
    result = store.convert_keep_warm("alice", identities, ["h1", "h2"], dry_run=False)
    assert result["already"] is False
    assert result["columns"] == expected_columns
    persisted = store.get("alice")
    assert persisted is not None
    assert persisted["settings"]["keep_warm"]["agents"] == namespace["agents"]
    assert result["bytes"] == len(
        json.dumps(
            persisted["settings"]["keep_warm"],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    )
    converted = read_keep_warm_settings(store, "alice")
    for host in ("", "h1", "h2"):
        for identity in identities:
            kwargs = {
                "template_id": identity.template_id,
                "harness": identity.harness,
                "host_id": host,
            }
            old_row = keep_warm_row(old, agent_id=identity.agent_id, **kwargs)
            new_row = keep_warm_row(converted, agent_id=identity.agent_id, **kwargs)
            assert old_row.cold_after_s == new_row.cold_after_s
            if identity.harness in (
                "claude-native",
                "claude-sdk",
                "codex-native",
                "codex",
                "pi",
                "pi-native",
            ):
                family = "claude" if identity.harness.startswith("claude") else "codex"
                assert keep_warm_for_agent(old, identity.agent_id, family, **kwargs) == (
                    keep_warm_for_agent(converted, identity.agent_id, family, **kwargs)
                )
    assert store.convert_keep_warm("alice", [], [], dry_run=False)["already"] is True
    assert store.get("alice") == persisted


def test_keep_warm_conversion_preserves_product_and_template_off_masks(db_uri: str) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import product_agent_harnesses

    product = next(
        builtin_agent_id(name)
        for name, harness in product_agent_harnesses().items()
        if harness == "codex"
    )
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "agents": {
                "harness:codex": {"main": True},
                product: {},
                "direct": {"main": True},
                "ca_off": {},
            },
        },
    )
    result = store.convert_keep_warm(
        "alice",
        [
            KeepWarmIdentity(product, "codex"),
            KeepWarmIdentity("direct", "codex"),
            KeepWarmIdentity("direct", "codex", "ca_off"),
        ],
        [],
        dry_run=False,
    )
    assert result["cells"][""] == {
        "harness:codex": {"main": True},
        product: {"main": False, "child": False},
        "ca_off": {"main": False, "child": False},
    }
    settings = read_keep_warm_settings(store, "alice")
    assert keep_warm_row(settings, agent_id=product, harness="codex").main is False
    assert (
        keep_warm_row(settings, template_id="ca_off", agent_id="direct", harness="codex").main
        is False
    )
    store.patch_namespace(
        "bob",
        "keep_warm",
        {
            "agents": {"harness:codex": {}, product: {"main": True}},
        },
    )
    coexist = store.convert_keep_warm(
        "bob", [KeepWarmIdentity(product, "codex")], [], dry_run=False
    )
    assert coexist["cells"] == {"": {product: {"main": True}}}


def test_keep_warm_conversion_keeps_direct_exceptions_below_shared_template(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "agents": {"direct_on": {"main": True}},
        },
    )
    identities = [
        KeepWarmIdentity("ca_library", "codex"),
        KeepWarmIdentity("direct_on", "codex", "ca_library"),
        KeepWarmIdentity("direct_off", "codex", "ca_library"),
    ]
    expected = {"": {"direct_on": {"main": True}}}
    preview = store.convert_keep_warm("alice", identities, [], dry_run=True)
    assert preview["cells"] == expected
    assert store.get("alice") == before
    saved = store.convert_keep_warm("alice", identities, [], dry_run=False)
    assert saved["cells"] == expected
    settings = read_keep_warm_settings(store, "alice")
    assert (
        keep_warm_row(
            settings, template_id="ca_library", agent_id="direct_on", harness="codex"
        ).main
        is True
    )
    assert (
        keep_warm_row(
            settings, template_id="ca_library", agent_id="direct_off", harness="codex"
        ).main
        is False
    )


def test_keep_warm_conversion_ignores_stale_pi_interval_and_run_cap(db_uri: str) -> None:
    from omnigent.server.child_keep_warm import pi_cache_warming_allowed

    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "agents": {
                "harness:pi": {"main": True, "intervalSeconds": 99999, "maxSeconds": 172800},
                "1" * 32: {"main": True, "intervalSeconds": 1, "maxSeconds": 1},
            },
        },
    )
    legacy = read_keep_warm_settings(store, "alice")
    result = store.convert_keep_warm(
        "alice", [KeepWarmIdentity("1" * 32, "pi")], [], dry_run=False
    )
    assert result["cells"] == {"": {"harness:pi": {"main": True}}}
    converted = read_keep_warm_settings(store, "alice")
    conv = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id="1" * 32,
        harness_override="pi",
        labels={"omnigent.running_since": "1900000000"},
    )
    for settings in (legacy, converted):
        assert pi_cache_warming_allowed(conv, settings, 1900001799) is True
        assert pi_cache_warming_allowed(conv, settings, 1900001800) is False


def test_keep_warm_conversion_preserves_sessions_with_deleted_template(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import harness_capabilities, product_agent_harnesses

    codex = harness_capabilities()["codex"]
    monkeypatch.setattr("omnigent.harness_plugins.harness_capabilities", lambda: {"codex": codex})

    product = next(
        builtin_agent_id(name)
        for name, harness in product_agent_harnesses().items()
        if harness == "codex"
    )
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "default": {"main": True},
            "agents": {product: {}, "direct_off": {}},
        },
    )
    identities = [
        KeepWarmIdentity(product, "codex"),
        KeepWarmIdentity("direct_off", "codex", "ca_deleted"),
        KeepWarmIdentity("default_on", "codex", "ca_deleted"),
    ]
    expected = {"": {"default_on": {"main": True}}}
    preview = store.convert_keep_warm("alice", identities, [], dry_run=True)
    assert preview["cells"] == expected
    assert store.get("alice") == before
    saved = store.convert_keep_warm("alice", identities, [], dry_run=False)
    assert saved["cells"] == expected
    settings = read_keep_warm_settings(store, "alice")
    assert (
        keep_warm_row(
            settings, agent_id="direct_off", template_id="ca_deleted", harness="codex"
        ).main
        is False
    )
    assert (
        keep_warm_row(
            settings, agent_id="default_on", template_id="ca_deleted", harness="codex"
        ).main
        is True
    )


def test_keep_warm_conversion_refuses_unrepresentable_template_routes(db_uri: str) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import product_agent_harnesses

    product = next(
        builtin_agent_id(name)
        for name, harness in product_agent_harnesses().items()
        if harness == "codex"
    )
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "default": {"main": True},
            "agents": {product: {}, "direct_off": {}},
        },
    )
    identities = [
        KeepWarmIdentity("ca_library", "codex"),
        KeepWarmIdentity("direct_off", "codex", "ca_library"),
        KeepWarmIdentity("default_on", "codex", "ca_library"),
    ]
    for dry_run in (True, False):
        with pytest.raises(
            UserPreferencesValidationError,
            match="conflicting routes for 'ca_library': 1 hosts, 3 identities",
        ):
            store.convert_keep_warm("alice", identities, [], dry_run=dry_run)
        assert store.get("alice") == before


def test_keep_warm_convert_legacy_first_cold_only_and_null_guard(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(
        "alice",
        "session_collab",
        {
            "childKeepWarmEnabled": True,
            "childKeepWarmClaudeIntervalSeconds": 3200,
        },
    )
    preview = store.convert_keep_warm(
        "alice",
        [KeepWarmIdentity("native", "claude-native")],
        ["h1"],
        dry_run=True,
        legacy_native_agents=[("native", "claude")],
    )
    assert preview["cells"]["h1"]["native"] == {"child": True, "intervalSeconds": 3200}
    assert store.get("alice") == before
    store.convert_keep_warm(
        "alice",
        [KeepWarmIdentity("native", "claude-native")],
        ["h1"],
        dry_run=False,
        legacy_native_agents=[("native", "claude")],
    )
    migrated = read_keep_warm_settings(store, "alice")
    assert migrated.migrated_from_legacy_at is not None
    assert migrated.migrated_to_cells_at is not None
    store.patch_namespace(
        "bob",
        "keep_warm",
        {
            "default": {"coldAfterSeconds": 0},
            "hostOfflineArchiveSeconds": 7200,
        },
    )
    result = store.convert_keep_warm(
        "bob", [KeepWarmIdentity("opencode", "opencode-native")], ["h1"], dry_run=False
    )
    assert result["cells"]["h1"]["opencode"] == {"coldAfterSeconds": 0}
    old = store.get("bob")["settings"]["keep_warm"]
    patched = store.patch_namespace("bob", "keep_warm", None)["settings"]["keep_warm"]
    assert patched == {
        key: value for key, value in old.items() if key not in ("default", "agents")
    }
    assert patched["hostOfflineArchiveSeconds"] == 7200
    assert (
        store.patch_namespace("bob", "keep_warm", {"default": {"main": True}})["settings"][
            "keep_warm"
        ]["cells"]
        == result["cells"]
    )


def test_keep_warm_convert_size_refusal_is_atomic(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace("alice", "usage_context", {"blob": "u" * (192 * 1024)})
    before = store.patch_namespace("alice", "keep_warm", {"default": {"coldAfterSeconds": 0}})
    identities = [
        KeepWarmIdentity(f"agent_{number:04d}", "opencode-native") for number in range(200)
    ]
    for dry_run in (True, False):
        with pytest.raises(
            UserPreferencesValidationError, match="31 hosts, 207 columns, 6417 cells"
        ):
            store.convert_keep_warm(
                "alice", identities, [f"host_{number}" for number in range(30)], dry_run=dry_run
            )
        assert store.get("alice") == before


def _keep_warm_fixture_cases() -> list[dict[str, Any]]:
    path = (
        Path(__file__).resolve().parents[2] / "web/src/lib/__fixtures__/keepWarmLayersCases.json"
    )
    return json.loads(path.read_text())["cases"]


@pytest.mark.parametrize(
    "case", _keep_warm_fixture_cases(), ids=lambda case: str(case["scenario"])
)
def test_keep_warm_layers_shared_cases(case: dict[str, Any]) -> None:
    layers = _parse_keep_warm_layers(case["layers"])
    assert layers is not None
    settings = KeepWarmSettings({}, 0, None, True, layers=layers)
    row = resolve_keep_warm_layers(
        layers,
        host_id=case["host"],
        template_id=case.get("templateId"),
        agent_id=case.get("agentId"),
        harness=case["harness"],
    )
    family = case["family"]
    if family in ("claude", "codex"):
        resolved = keep_warm_for_agent(
            settings,
            case.get("agentId"),
            family,
            template_id=case.get("templateId"),
            harness=case["harness"],
            host_id=case["host"],
        )
        actual = {
            "main": row.main,
            "child": row.child,
            "intervalSeconds": resolved.interval_s,
            "maxSeconds": resolved.max_s,
            "coldAfterSeconds": row.cold_after_s,
        }
        assert actual == case["expected"]
        return

    from omnigent.entities import Conversation
    from omnigent.server.child_keep_warm import pi_cache_warming_allowed

    started_at = 1_900_000_000
    labels = {"omnigent.running_since": str(started_at)}
    if case.get("templateId"):
        labels["omnigent:agent-template-id"] = case["templateId"]
    conv = Conversation(
        id="pi-shared-case",
        root_conversation_id="pi-shared-case",
        created_at=started_at,
        updated_at=started_at,
        agent_id=case.get("agentId") or case["row"],
        host_id=case["host"] or None,
        harness_override=case["harness"],
        labels=labels,
    )
    assert pi_cache_warming_allowed(conv, settings, started_at) is case["expected"]["main"]
    actual = {
        "main": row.main,
        "child": row.child,
        "intervalSeconds": 1800,
        "coldAfterSeconds": None,
    }
    expected = {key: value for key, value in case["expected"].items() if key != "maxSeconds"}
    assert actual == expected


def test_keep_warm_layers_pi_cap_uses_the_real_decision() -> None:
    from omnigent.entities import Conversation
    from omnigent.server.child_keep_warm import pi_cache_warming_allowed

    layers = _parse_keep_warm_layers(
        {
            "corner": {"main": True},
            "hosts": {},
            "agents": {"harness:pi": {"maxSeconds": 7200}},
            "cells": {},
            "hostWins": {},
        }
    )
    assert layers is not None
    settings = KeepWarmSettings({}, 0, None, True, layers=layers)
    started_at = 1_900_000_000
    conv = Conversation(
        id="pi-cap",
        root_conversation_id="pi-cap",
        created_at=started_at,
        updated_at=started_at,
        agent_id="pi-agent",
        host_id="desktop",
        harness_override="pi",
        labels={"omnigent.running_since": str(started_at)},
    )
    assert pi_cache_warming_allowed(conv, settings, started_at + 1799) is True
    assert pi_cache_warming_allowed(conv, settings, started_at + 1800) is False


def _identity_route(settings: KeepWarmSettings, identity: KeepWarmIdentity, host: str):
    return (
        keep_warm_row(
            settings,
            host_id=host,
            template_id=identity.template_id,
            agent_id=identity.agent_id,
            harness=identity.harness,
        ),
        keep_warm_for_agent(
            settings,
            identity.agent_id,
            "claude" if (identity.harness or "").startswith("claude") else "codex",
            template_id=identity.template_id,
            harness=identity.harness,
            host_id=host,
        ),
    )


def test_keep_warm_layers_conversion_preserves_legacy_routes(db_uri: str) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import product_agent_harnesses

    products = product_agent_harnesses()
    direct = {harness: builtin_agent_id(name) for name, harness in products.items()}
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "default": {"main": True, "child": True, "maxSeconds": 14400},
            "agents": {
                direct["claude-native"]: {
                    "main": True,
                    "child": True,
                    "intervalSeconds": 3300,
                },
                direct["codex-native"]: {"intervalSeconds": 1680},
                direct["claude-sdk"]: {"intervalSeconds": 3300},
                direct["codex"]: {"intervalSeconds": 1500},
            },
        },
    )
    identities = [
        KeepWarmIdentity(builtin_agent_id(name), harness) for name, harness in products.items()
    ] + [
        KeepWarmIdentity("polly", "claude-sdk"),
        KeepWarmIdentity("debby", "claude-sdk"),
        KeepWarmIdentity("session-only", "pi"),
        KeepWarmIdentity("copy", "claude-sdk", "ca_library"),
        KeepWarmIdentity("open-code", "opencode-native"),
    ]
    old = read_keep_warm_settings(store, "alice")
    preview = store.convert_keep_warm(
        "alice", identities, ["h1", "h2"], dry_run=True, target="layers"
    )
    assert preview["already"] is False
    assert preview["layers"]["corner"] == {
        "main": True,
        "child": True,
        "maxSeconds": 14400,
        "coldAfterSeconds": None,
    }
    assert store.get("alice") == before
    saved = store.convert_keep_warm(
        "alice", identities, ["h1", "h2"], dry_run=False, target="layers"
    )
    assert saved["already"] is False
    persisted = store.get("alice")["settings"]["keep_warm"]
    assert persisted["agents"] == before["settings"]["keep_warm"]["agents"]
    assert persisted["default"] == before["settings"]["keep_warm"]["default"]
    converted = read_keep_warm_settings(store, "alice")
    assert converted.layers is not None
    for host in ("", "h1", "h2"):
        for identity in identities:
            family = next(
                (
                    family
                    for harness, family in (
                        ("claude-native", "claude"),
                        ("claude-sdk", "claude"),
                        ("codex-native", "codex"),
                        ("codex", "codex"),
                    )
                    if identity.harness == harness
                ),
                None,
            )
            if family is None:
                continue
            assert _identity_route(old, identity, host) == _identity_route(
                converted, identity, host
            )
    assert (
        store.convert_keep_warm("alice", [], [], dry_run=False, target="layers")["already"] is True
    )


@pytest.mark.parametrize("default_on", [True, False])
@pytest.mark.parametrize("bound_harness", ["codex", "claude-sdk"])
def test_keep_warm_layers_conversion_declines_a_masking_fold(
    db_uri: str, default_on: bool, bound_harness: str
) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import product_agent_harnesses

    product = next(
        builtin_agent_id(name)
        for name, harness in product_agent_harnesses().items()
        if harness == "codex"
    )
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "default": {"main": default_on, "child": default_on},
            "agents": {
                product: {"main": not default_on, "child": not default_on},
                "direct_exception": {
                    "main": not default_on,
                    "child": not default_on,
                },
            },
        },
    )
    identities = [
        KeepWarmIdentity("ca_library", "codex"),
        KeepWarmIdentity("direct_exception", bound_harness, "ca_library"),
        KeepWarmIdentity("default_copy", "codex", "ca_library"),
    ]
    old = read_keep_warm_settings(store, "alice")
    saved = store.convert_keep_warm("alice", identities, ["h1"], dry_run=False, target="layers")
    converted = read_keep_warm_settings(store, "alice")
    for host in ("", "h1"):
        for identity in identities:
            assert _identity_route(old, identity, host) == _identity_route(
                converted, identity, host
            )
    assert "harness:codex" not in saved["layers"]["agents"]
    repeated = store.convert_keep_warm("alice", identities, ["h1"], dry_run=False, target="layers")
    assert repeated["already"] is True
    assert repeated["layers"] == saved["layers"]


def test_keep_warm_layers_conversion_preserves_cells_and_off_rows(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "cells": {
                "h1": {
                    "harness:codex": {"main": True, "intervalSeconds": 900},
                    "direct": {"child": True, "maxSeconds": 1, "coldAfterSeconds": 0},
                },
                "": {"harness:codex": {"main": False, "child": False}},
            },
            "migratedToCellsAt": 123,
            "hostOfflineArchiveSeconds": 7200,
        },
    )
    old = read_keep_warm_settings(store, "alice")
    identities = [
        KeepWarmIdentity("direct", "codex"),
        KeepWarmIdentity("other", "codex"),
    ]
    preview = store.convert_keep_warm("alice", identities, ["h1"], dry_run=True, target="layers")
    assert preview["layers"]["corner"] == {
        "main": False,
        "child": False,
        "maxSeconds": KEEP_WARM_DEFAULT_MAX_S,
        "coldAfterSeconds": None,
    }
    assert preview["layers"]["cells"]["h1"]["direct"] == {
        "main": False,
        "child": True,
        "maxSeconds": 1,
        "coldAfterSeconds": 0,
    }
    assert preview["layers"]["cells"]["h1"]["harness:codex"] == {
        "main": True,
        "child": False,
        "maxSeconds": KEEP_WARM_DEFAULT_MAX_S,
        "coldAfterSeconds": None,
        "intervalSeconds": 900,
    }
    store.convert_keep_warm("alice", identities, ["h1"], dry_run=False, target="layers")
    converted = read_keep_warm_settings(store, "alice")
    for host in ("", "h1", "h2"):
        for identity in identities:
            assert _identity_route(old, identity, host) == _identity_route(
                converted, identity, host
            )


def test_keep_warm_layers_patch_refuses_stale_shapes(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    layers = {
        "corner": {"main": True, "maxSeconds": 14400, "coldAfterSeconds": None},
        "hosts": {"h1": {"main": False}},
        "agents": {"codex": {"maxSeconds": 7200}},
        "cells": {},
        "hostWins": {"h2": True},
    }
    before = store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "layers": layers,
            "default": {"main": True},
            "agents": {"codex": {"main": True}},
            "hostOfflineArchiveSeconds": 7200,
        },
    )
    for stale in (
        None,
        {"default": {"main": False}},
        {"agents": {"codex": {"main": False}}},
        {"cells": {"h1": {"codex": {"main": False}}}},
        {"hostOfflineArchiveSeconds": 3600, "cells": {}},
        "compact",
    ):
        with pytest.raises(
            UserPreferencesValidationError,
            match=(
                r"This page is out of date\. "
                r"Reload it to change keep-warm settings\."
            ),
        ):
            store.patch_namespace("alice", "keep_warm", stale)
        assert store.get("alice") == before
    merged = store.patch_namespace("alice", "keep_warm", {"hostOfflineArchiveSeconds": 7200})
    assert merged["settings"]["keep_warm"]["layers"] == layers
    assert read_keep_warm_settings(store, "alice").host_offline_archive_s == 7200


def test_keep_warm_layers_fail_safe_uses_the_earlier_shape(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice",
        "keep_warm",
        {
            "layers": "compact",
            "cells": {"": {"harness:codex": {"main": True}}},
            "migratedToCellsAt": 123,
        },
    )
    settings = read_keep_warm_settings(store, "alice")
    assert settings.layers is None
    assert keep_warm_row(settings, harness="codex").main is True


@pytest.mark.asyncio
async def test_agents_with_sessions_route_lists_conversation_agents(
    db_uri: str, tmp_path: Path
) -> None:
    owner = "alice@example.com"
    sessions = SqlAlchemyConversationStore(db_uri)
    for agent_id, labels in (
        ("a" * 32, {}),
        ("b" * 32, {"omnigent:agent-template-id": "ca_library"}),
    ):
        sessions.create_conversation(
            agent_id=agent_id,
            harness_override="codex",
            labels=labels,
            host_id="1" * 32,
            workspace="/opt/work/project",
        )
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/agents/with-sessions", headers={"x-test-user": owner})
    assert response.status_code == 200, response.text
    assert set(response.json()["agent_ids"]) == {"a" * 32, "b" * 32, "ca_library"}
    assert response.json()["template_by_agent_id"] == {"b" * 32: "ca_library"}


@pytest.mark.asyncio
async def test_agents_with_sessions_route_returns_template_identity_map(
    db_uri: str, tmp_path: Path
) -> None:
    owner = "alice@example.com"
    agents = SqlAlchemyAgentStore(db_uri)
    agents.create("a" * 32, "server-a", "unused")
    agents.create("c" * 32, "server-c", "unused")
    agents.create_user_agent("b" * 32, "owned", f"{'c' * 32}/bundle", owner)
    sessions = SqlAlchemyConversationStore(db_uri)
    for agent_id in ("a" * 32, "b" * 32):
        sessions.create_conversation(
            agent_id=agent_id,
            harness_override="codex",
            labels={"omnigent:agent-template-id": "c" * 32},
            host_id="1" * 32,
            workspace="/opt/work/project",
        )
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/agents/with-sessions", headers={"x-test-user": owner})
    assert response.status_code == 200, response.text
    assert response.json()["template_by_agent_id"] == {
        "a" * 32: "a" * 32,
        "b" * 32: "c" * 32,
        "c" * 32: "c" * 32,
    }


@pytest.mark.asyncio
async def test_keep_warm_conversion_api_snapshots_owned_catalog_library_sessions_and_hosts(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.db_models import SqlHost
    from omnigent.server.custom_agents_store import CustomAgentsStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    owner = "alice@example.com"
    hosts = HostStore(db_uri)
    for host_id, name, user in (
        ("1" * 32, "online", owner),
        ("2" * 32, "offline", owner),
        ("3" * 32, "other", "bob@example.com"),
        ("4" * 32, "sandbox", owner),
        ("6" * 32, "unreferenced", "bob@example.com"),
    ):
        hosts.upsert_on_connect(host_id, name, user)
    hosts.set_offline("2" * 32)
    with Session(get_or_create_engine(db_uri)) as session:
        sandbox = session.scalar(select(SqlHost).where(SqlHost.host_id == "4" * 32))
        assert sandbox is not None
        sandbox.sandbox_provider = "test"
        session.commit()
    library = CustomAgentsStore(db_uri)
    for agent_id, user in (("ca_library", owner), ("ca_other", "bob@example.com")):
        library.create(
            user,
            {
                "id": agent_id,
                "name": "library",
                "harness": "opencode-native",
                "bundle_location": "unused",
            },
        )
    agents = SqlAlchemyAgentStore(db_uri)
    agents.create("a" * 32, "server", "unused")
    agents.create_user_agent("b" * 32, "owned", f"{'b' * 32}/bundle", owner)
    agents.create_user_agent("c" * 32, "foreign", f"{'c' * 32}/bundle", "bob@example.com")
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for agent_id, user, level, host_id in (
        ("d" * 32, owner, LEVEL_OWNER, "1" * 32),
        ("e" * 32, owner, LEVEL_EDIT, "1" * 32),
        ("f" * 32, "bob@example.com", LEVEL_OWNER, "1" * 32),
        ("0" * 32, owner, LEVEL_OWNER, "7" * 32),
        ("4" * 32, owner, LEVEL_OWNER, "3" * 32),
        ("5" * 32, owner, LEVEL_OWNER, "4" * 32),
        ("6" * 32, owner, LEVEL_OWNER, "5" * 32),
    ):
        conv = sessions.create_conversation(
            agent_id=agent_id,
            harness_override="opencode-native",
            labels={"omnigent:agent-template-id": f"ca_{agent_id}"},
            host_id=host_id,
            workspace="/opt/work/project",
        )
        permissions.grant(user, conv.id, level)
        if agent_id == "0" * 32:
            sessions.update_conversation(conv.id, archived=True)
        elif agent_id == "d" * 32:
            sessions.create_conversation(
                parent_conversation_id=conv.id,
                agent_id="9" * 32,
                harness_override="opencode-native",
                labels={"omnigent:agent-template-id": "ca_child"},
            )
    app = _preferences_app(
        db_uri,
        tmp_path,
        host_store=hosts,
        custom_agents_store=library,
        permission_store=permissions,
    )
    monkeypatch.setattr(
        app.state.agent_cache,
        "load",
        lambda *args, **kwargs: SimpleNamespace(
            spec=SimpleNamespace(
                executor=SimpleNamespace(config={"harness": "opencode-native"}, type="omnigent")
            )
        ),
    )
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before = store.patch_namespace(owner, "keep_warm", {"default": {"coldAfterSeconds": 0}})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/v1/me/preferences/keep_warm/convert"
        headers = {"x-test-user": owner}
        assert (await client.post(url, json={"dry_run": True})).status_code == 401
        for payload in ({}, {"dry_run": 1}, {"dry_run": True, "extra": True}):
            assert (await client.post(url, headers=headers, json=payload)).status_code == 422
        preview = await client.post(url, headers=headers, json={"dry_run": True})
        assert preview.status_code == 200, preview.text
        cells = preview.json()["cells"]
        assert set(cells) == {"", "1" * 32, "2" * 32, "3" * 32, "4" * 32, "5" * 32}
        for rows in cells.values():
            assert rows["a" * 32] == {"coldAfterSeconds": 0}
            assert rows["b" * 32] == {"coldAfterSeconds": 0}
            assert rows["ca_library"] == {"coldAfterSeconds": 0}
            assert rows["d" * 32] == {"coldAfterSeconds": 0}
            assert rows["9" * 32] == {"coldAfterSeconds": 0}
            for live_id in ("4" * 32, "5" * 32, "6" * 32):
                assert rows[live_id] == {"coldAfterSeconds": 0}
            assert "c" * 32 not in rows
            assert "ca_other" not in rows
            assert "e" * 32 not in rows
            assert "f" * 32 not in rows
            assert "0" * 32 not in rows
        assert store.get(owner) == before
        saved = await client.post(url, headers=headers, json={"dry_run": False})
        assert saved.status_code == 200
        assert saved.json()["cells"] == cells
        # An already converted namespace needs no catalog/bundle reads.
        monkeypatch.setattr(
            agents.__class__, "list", lambda *args, **kwargs: pytest.fail("catalog read")
        )
        repeated = await client.post(url, headers=headers, json={"dry_run": False})
        assert repeated.status_code == 200 and repeated.json()["already"] is True


@pytest.mark.asyncio
async def test_keep_warm_conversion_api_preserves_acp_slug_for_all_identity_sources(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server.custom_agents_store import CustomAgentsStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests._helpers.session import bundle_files

    owner = "alice@example.com"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts-preferences"))
    archive = bundle_files(
        {
            "config.yaml": b"""spec_version: 1
name: sample
executor:
  type: omnigent
  config:
    harness: acp:sample
instructions: Test agent.
"""
        }
    )
    agents = SqlAlchemyAgentStore(db_uri)
    for agent_id in ("a" * 32, "b" * 32, "c" * 32):
        artifacts.put(f"{agent_id}/bundle", archive)
    agents.create("a" * 32, "server", f"{'a' * 32}/bundle")
    agents.create_user_agent("b" * 32, "owned", f"{'b' * 32}/bundle", owner)
    agents.create_user_agent("c" * 32, "session-agent", f"{'c' * 32}/bundle", "bob@example.com")
    permissions = SqlAlchemyPermissionStore(db_uri)
    sessions = SqlAlchemyConversationStore(db_uri)
    conv = sessions.create_conversation(
        agent_id="c" * 32, labels={"omnigent:agent-template-id": "ca_live"}
    )
    permissions.grant(owner, conv.id, LEVEL_OWNER)
    library = CustomAgentsStore(db_uri)
    library.create(
        owner,
        {
            "id": "ca_library",
            "name": "library",
            "harness": "acp:sample",
            "bundle_location": "unused",
        },
    )
    app = _preferences_app(
        db_uri, tmp_path, permission_store=permissions, custom_agents_store=library
    )
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    before = prefs.patch_namespace(
        owner, "keep_warm", {"agents": {"harness:acp:sample": {"coldAfterSeconds": 0}}}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/me/preferences/keep_warm/convert",
            headers={"x-test-user": owner},
            json={"dry_run": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["cells"] == {
            "": {
                "a" * 32: {"coldAfterSeconds": 0},
                "b" * 32: {"coldAfterSeconds": 0},
                "ca_library": {"coldAfterSeconds": 0},
                "c" * 32: {"coldAfterSeconds": 0},
            }
        }
        assert response.json()["columns"] == [
            "a" * 32,
            "b" * 32,
            "ca_library",
            "c" * 32,
            "harness:acp:sample",
        ]
        assert prefs.get(owner) == before
        saved = await client.post(
            "/v1/me/preferences/keep_warm/convert",
            headers={"x-test-user": owner},
            json={"dry_run": False},
        )
        assert saved.status_code == 200 and saved.json()["cells"] == response.json()["cells"]


@pytest.mark.asyncio
async def test_keep_warm_conversion_api_reports_size_counts_without_writing(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server.custom_agents_store import CustomAgentsStore

    owner = "alice@example.com"
    library = CustomAgentsStore(db_uri)
    for number in range(300):
        library.create(
            owner,
            {
                "id": f"ca_{number:04d}",
                "name": f"agent-{number}",
                "harness": "opencode-native",
                "bundle_location": "unused",
            },
        )
    hosts = HostStore(db_uri)
    for number in range(10):
        hosts.upsert_on_connect(f"{number:032x}", f"host-{number}", owner)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts, custom_agents_store=library)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(owner, "usage_context", {"blob": "u" * (192 * 1024)})
    before = store.patch_namespace(owner, "keep_warm", {"default": {"coldAfterSeconds": 0}})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for dry_run in (True, False):
            response = await client.post(
                "/v1/me/preferences/keep_warm/convert",
                headers={"x-test-user": owner},
                json={"dry_run": dry_run},
            )
            assert response.status_code == 422
            assert "11 hosts" in response.json()["detail"]
            assert "columns" in response.json()["detail"] and "cells" in response.json()["detail"]
            assert store.get(owner) == before


def test_usage_context_round_trips_every_saved_level(db_uri: str) -> None:
    """Context keys for model, model-everywhere, cell, agent, computer and all survive."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    source = ["host-a", "claude", "claude-native", "claude-opus-5-5"]
    value = {
        "version": 6,
        "showProviderUsageLimits": True,
        "overrides": {
            json.dumps(source): {"contextWindowTokens": 100_000, "autoCompactBufferTokens": None},
            json.dumps(["", "claude", "claude-native", "claude-opus-5-5", "agent-model"]): {
                "contextWindowTokens": 200_000,
                "autoCompactBufferTokens": 20_000,
            },
            json.dumps(["host-a", "claude", "claude-native", "", "cell"]): {
                "contextWindowTokens": 300_000,
                "autoCompactBufferTokens": None,
            },
            json.dumps(["", "claude", "claude-native", "", "column"]): {
                "contextWindowTokens": 400_000,
                "autoCompactBufferTokens": None,
            },
            json.dumps(["host-a", "", "", "", "host"]): {
                "contextWindowTokens": 500_000,
                "autoCompactBufferTokens": None,
            },
            json.dumps(["", "", "", "", "all"]): {
                "contextWindowTokens": 600_000,
                "autoCompactBufferTokens": None,
                "compactBufferMode": "percent",
                "autoCompactBufferPercent": 10,
            },
        },
        "lastProviderUsageLimits": {},
    }

    store.patch_namespace("alice@example.com", "usage_context", value)

    assert store.get("alice@example.com")["settings"]["usage_context"] == value


async def test_voice_namespace_persistence_validation_and_isolation(db_uri, tmp_path):
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        alice = {"X-Test-User": "alice@example.test"}
        bob = {"X-Test-User": "bob@example.test"}
        path = "/v1/me/preferences/voice_input"
        assert (await client.patch(path, json={"value": {"words": "private"}})).status_code == 401
        saved = await client.patch(
            path,
            headers=alice,
            json={
                "value": {
                    "words": "ExampleApp",
                    "model": "openai/test-cleanup",
                    "reasoning_effort": "low",
                }
            },
        )
        assert saved.status_code == 200
        assert (await client.get("/v1/me", headers=alice)).json()["preferences"]["settings"][
            "voice_input"
        ]["words"] == "ExampleApp"
        assert "voice_input" not in (
            (await client.get("/v1/me", headers=bob)).json().get("preferences") or {}
        ).get("settings", {})
        for value in [
            {"words": "x" * 8001},
            {"timeout": 0},
            {"reasoning": {"effort": "none"}, "reasoning_effort": "low"},
        ]:
            assert (
                await client.patch(path, headers=alice, json={"value": value})
            ).status_code == 422
        # A key written by a newer build must not brick this user's writes.
        tolerated = await client.patch(
            path,
            headers=alice,
            json={"value": {"words": "ExampleApp", "recognition_source": "hosted"}},
        )
        assert tolerated.status_code == 200
        assert (await client.get("/v1/me", headers=alice)).json()["preferences"]["settings"][
            "voice_input"
        ]["words"] == "ExampleApp"


def test_test_notices_row_lives_outside_settings_envelope(db_uri: str) -> None:
    """The notice policy row is absent by default and stays invisible to older builds."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    user = "alice@example.com"
    assert store.read_test_notices(user) == (None, False)

    envelope = {"version": 1, "settings": {}}
    store.initialize(user, envelope)
    saved = store.write_test_notices(user, {"v": 1, "environments": {"fn": "all"}})
    assert saved == {"v": 1, "environments": {"fn": "all"}}
    assert store.read_test_notices(user) == (saved, False)
    with pytest.raises(UserPreferencesValidationError):
        store.write_test_notices(user, {"v": 1, "environments": {"fn": "sometimes"}})
    assert store.read_test_notices(user) == (saved, False)

    # An older build reads and patches its settings envelope without seeing
    # the test_notices row, and its write keeps the row intact.
    assert store.get(user) == envelope
    store.patch_namespace(user, "usage_context", {"visible": True})
    current = store.get(user)
    assert current is not None
    assert set(current) == {"version", "settings"}
    assert current["settings"]["usage_context"] == {"visible": True}
    assert store.read_test_notices(user) == (saved, False)

    with pytest.raises(UserPreferencesUserNotFoundError):
        store.write_test_notices(
            "ghost@example.com", {"v": 1, "environments": {}}, create_if_missing=False
        )
    created = store.write_test_notices("new@example.com", {"v": 1, "environments": {}})
    assert created == {"v": 1, "environments": {}}
    assert store.read_test_notices("new@example.com") == (created, False)
