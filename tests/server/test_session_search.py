"""HTTP route, ACL, split-DB, timeout, and runner MCP tests for unified session search."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, update
from sqlalchemy.exc import DBAPIError

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlProject,
    SqlUser,
    workspace_scope,
)
from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.entities import NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._acp_omnigent_mcp import _AGY_TOOL_PRIORITY_TIERS
from omnigent.permission_tiers import _READ_NO_PATH
from omnigent.runner.tool_dispatch import _execute_session_query_tool
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes.session_archive import create_session_archive_router
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.server.session_archive import ColdArchive, normalize_root_id
from omnigent.server.session_retention import SessionRetention
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.tools.builtins.spawn import SysSessionSearchTool
from omnigent.tools.manager import ToolManager


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp())


class _FakeAuth:
    def __init__(self, user_id: str | None) -> None:
        self._user_id = user_id

    def get_user_id(self, _request: object) -> str | None:
        return self._user_id


def _build_test_app(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str | None = "alice@example.com",
    conversation_db_uri: str | None = None,
) -> SimpleNamespace:
    archive_dir = tmp_path / "cold-archive"
    archive_dir.mkdir(exist_ok=True)
    config: dict[str, object] = {
        "session_retention_days": 60,
        "session_archive_dir": str(archive_dir),
    }
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: config)
    monkeypatch.setattr("omnigent.server.session_retention.DELETE_DELAY_S", 0)

    store = SqlAlchemyConversationStore(
        db_uri,
        conversation_storage_location=conversation_db_uri,
    )
    agents = SqlAlchemyAgentStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    engine = get_or_create_engine(db_uri)

    # Seed standard users so FK constraints on session_permissions hold in authenticated tests.
    with engine.begin() as conn:
        for uid, is_admin in (
            ("alice@example.com", True),
            ("bob@example.com", False),
            ("carol@example.com", False),
        ):
            if conn.execute(SqlUser.__table__.select().where(SqlUser.id == uid)).first() is None:
                conn.execute(insert(SqlUser).values(workspace_id=0, id=uid, is_admin=is_admin))

    async def delete_authorized(session_id: str, **kwargs: object) -> bool:
        return await store.delete_conversation(session_id, **kwargs)  # type: ignore[arg-type]

    async def _always_idle(_ids: object) -> bool:
        return True

    archive = None
    job = None
    if conversation_db_uri is None:
        archive = ColdArchive(archive_dir, store, artifact_store=artifacts, min_free_bytes=0)
        archive.initialize()
        job = SessionRetention(
            store,
            delete_authorized,
            session_tree_idle=_always_idle,
            data_dir=tmp_path,
            artifact_store=artifacts,
            archive_factory=lambda root: ColdArchive(
                root, store, artifact_store=artifacts, min_free_bytes=0
            ),
        )

    def _app_for_user(caller: str | None) -> FastAPI:
        sub = FastAPI()

        @sub.exception_handler(OmnigentError)
        async def _handle(_req: object, exc: OmnigentError) -> object:
            from fastapi.responses import JSONResponse

            status_map = {
                ErrorCode.UNAUTHORIZED: 401,
                ErrorCode.FORBIDDEN: 403,
                ErrorCode.NOT_FOUND: 404,
                ErrorCode.INVALID_INPUT: 400,
                ErrorCode.CONFLICT: 409,
            }
            return JSONResponse(
                status_code=status_map.get(exc.code, 400),
                content={"error": {"message": exc.message, "code": str(exc.code)}},
            )

        auth = _FakeAuth(caller)
        sub.include_router(
            create_sessions_router(
                store,
                agents,
                auth_provider=auth,  # type: ignore[arg-type]
                permission_store=perms,
            ),
            prefix="/v1",
        )
        if job is not None:
            sub.include_router(
                create_session_archive_router(
                    job,
                    auth_provider=auth,  # type: ignore[arg-type]
                    permission_store=perms,
                ),
                prefix="/v1",
            )
        return sub

    return SimpleNamespace(
        store=store,
        perms=perms,
        archive=archive,
        job=job,
        engine=engine,
        app_for_user=_app_for_user,
    )


async def test_search_route_cold_url_visibility_pagination_and_cold_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_uri = f"sqlite:///{tmp_path / 'main.db'}"
    try:
        ctx = _build_test_app(db_uri, tmp_path, monkeypatch)
        hot = ctx.store.create_conversation(title="Zeolite hot tuning")
        cold = ctx.store.create_conversation(title="Zeolite cold postmortem")
        shared = ctx.store.create_conversation(title="Zeolite shared live")
        other = ctx.store.create_conversation(title="Zeolite other private")

        for sid in (hot.id, cold.id, shared.id):
            ctx.perms.grant("alice@example.com", sid, LEVEL_OWNER)
        ctx.perms.grant("bob@example.com", shared.id, LEVEL_READ)
        ctx.perms.grant("bob@example.com", cold.id, LEVEL_READ)
        ctx.perms.grant("carol@example.com", other.id, LEVEL_OWNER)

        ctx.store.append(
            cold.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r_cold",
                    data={
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Cold postmortem zeolite notes"}
                        ],
                    },
                )
            ],
        )
        ctx.store.search_index.refresh_dirty_batch(limit=50)

        # Pack & move cold session into 2026-09 cold archive.
        with ctx.engine.begin() as conn:
            conn.execute(
                insert(SqlProject).values(
                    workspace_id=0,
                    id="22" * 16,
                    user_id="alice@example.com",
                    name="infra-core",
                    created_at=_utc(2026, 9, 1),
                    updated_at=_utc(2026, 9, 10),
                )
            )
            conn.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == 0,
                    SqlConversationMetadata.id == cold.id,
                )
                .values(
                    project_id="22" * 16,
                    git_branch="fix/zeolite",
                    liveness_root_id=cold.id,
                )
            )
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == cold.id)
                .values(
                    created_at=_utc(2026, 9, 1),
                    updated_at=_utc(2026, 9, 10),
                    archived=True,
                    archived_at=_utc(2026, 9, 11),
                )
            )
        ctx.store.search_index.upsert_metadata(0, cold.id)
        sweep = await ctx.job.sweep_once(now=_utc(2026, 12, 7, 12, 0))
        assert sweep.trees_deleted == 1

        # Alice searches mine: gets hot + cold with tier-specific URLs and Cold detail link.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("alice@example.com")),
            base_url="http://test",
        ) as alice:
            resp = await alice.get("/v1/sessions/search", params={"query": "zeolite"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["search_mode"] == "native_fts"
            assert body["cold_included"] is True
            by_id = {r["session_id"]: r for r in body["results"]}
            assert set(by_id) == {hot.id, cold.id, shared.id}
            assert by_id[hot.id]["storage_tier"] == "hot"
            assert by_id[hot.id]["url"] == f"http://test/c/{hot.id}"
            assert by_id[hot.id]["next_action"] == "open_or_history"
            assert by_id[cold.id]["storage_tier"] == "cold"
            assert by_id[cold.id]["archive_month"] == "2026-09"
            assert by_id[cold.id]["next_action"] == "read_digest_or_restore_cold"
            assert (
                by_id[cold.id]["url"]
                == f"http://test/settings/cold-archive?month=2026-09&root={normalize_root_id(cold.id)}"
            )

            # Cursor pagination limit=2
            p1 = (
                await alice.get(
                    "/v1/sessions/search",
                    params={"query": "zeolite", "limit": 2},
                )
            ).json()
            assert p1["total_returned"] == 2 and p1["has_more"] is True and p1["next_cursor"]
            p2 = (
                await alice.get(
                    "/v1/sessions/search",
                    params={"query": "zeolite", "limit": 2, "cursor": p1["next_cursor"]},
                )
            ).json()
            assert p2["total_returned"] == 1 and p2["has_more"] is False
            bad_cur = await alice.get(
                "/v1/sessions/search",
                params={"query": "other", "cursor": p1["next_cursor"]},
            )
            assert bad_cur.status_code == 400

            # Cold detail endpoint accessible to owner/admin
            detail = await alice.get(f"/v1/sessions/cold/{normalize_root_id(cold.id)}")
            assert detail.status_code == 200
            assert "Cold postmortem zeolite notes" in detail.json()["digest_text"]

        # Bob searches shared: sees hot shared session ONLY, NEVER cold shared session!
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("bob@example.com")),
            base_url="http://test",
        ) as bob:
            bob_shared = (
                await bob.get(
                    "/v1/sessions/search",
                    params={"query": "zeolite", "visibility": "shared"},
                )
            ).json()
            assert [r["session_id"] for r in bob_shared["results"]] == [shared.id]
            # Bob cannot view alice's cold detail directly (non-admin non-owner -> 404).
            assert (
                await bob.get(f"/v1/sessions/cold/{normalize_root_id(cold.id)}")
            ).status_code == 404

        # Carol (unshared) gets 0 hits for alice's sessions; cross-workspace gets 0 hits.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("carol@example.com")),
            base_url="http://test",
        ) as carol:
            carol_mine = (
                await carol.get("/v1/sessions/search", params={"query": "zeolite"})
            ).json()
            assert [r["session_id"] for r in carol_mine["results"]] == [other.id]

        with workspace_scope(7):
            ws7_hits = ctx.store.search_index.search(
                7, query="zeolite", caller="alice@example.com"
            )
            assert ws7_hits.hits == []

        # Unauthenticated -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user(None)),
            base_url="http://test",
        ) as unauth:
            assert (
                await unauth.get("/v1/sessions/search", params={"query": "zeolite"})
            ).status_code == 401
    finally:
        clear_engine_cache()


async def test_hot_content_bound_timeout_and_split_db_501(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_uri = f"sqlite:///{tmp_path / 'hc.db'}"
    split_conv = f"sqlite:///{tmp_path / 'split_conv.db'}"
    try:
        ctx = _build_test_app(db_uri, tmp_path, monkeypatch)
        conv = ctx.store.create_conversation(title="Hot content session")
        ctx.perms.grant("alice@example.com", conv.id, LEVEL_OWNER)
        ctx.store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r1",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "needle-in-mid-turn"}],
                    },
                )
            ],
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("alice@example.com")),
            base_url="http://test",
        ) as client:
            hc = await client.get(
                "/v1/sessions/search",
                params={"query": "needle-in-mid-turn", "scope": "hot_content"},
            )
            assert hc.status_code == 200
            hc_body = hc.json()
            assert hc_body["search_mode"] == "hot_content"
            assert hc_body["cold_included"] is False
            assert isinstance(hc_body["hot_content_bounded_after"], int)
            assert [r["session_id"] for r in hc_body["results"]] == [conv.id]

            # Explicit after=0 widens past default window (hot_content_bounded_after=None).
            widened = (
                await client.get(
                    "/v1/sessions/search",
                    params={"query": "needle-in-mid-turn", "scope": "hot_content", "after": "0"},
                )
            ).json()
            assert widened["hot_content_bounded_after"] is None

            # Simulated Postgres 57014 timeout -> HTTP 200 timed_out=True, never HTTP 500.
            class _PgTimeoutOrig(Exception):
                sqlstate = "57014"

            with patch(
                "omnigent.stores.conversation_store.search_index._is_statement_timeout_error",
                return_value=True,
            ):
                with patch(
                    "sqlalchemy.orm.session.Session.scalars",
                    side_effect=DBAPIError("SELECT", {}, _PgTimeoutOrig("statement timeout")),
                ):
                    timed = await client.get(
                        "/v1/sessions/search",
                        params={"query": "needle", "scope": "hot_content"},
                    )
            assert timed.status_code == 200
            assert timed.json()["timed_out"] is True
            assert timed.json()["results"] == []
            assert "index" in (timed.json()["hint"] or "").lower()

        # Split-DB deployment returns explicit 501 search_index_unavailable_split_db.
        split_ctx = _build_test_app(
            f"sqlite:///{tmp_path / 'split_meta.db'}",
            tmp_path,
            monkeypatch,
            conversation_db_uri=split_conv,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=split_ctx.app_for_user("alice@example.com")),
            base_url="http://test",
        ) as split_client:
            r501 = await split_client.get("/v1/sessions/search", params={"query": "hello"})
            assert r501.status_code == 501
            assert r501.json()["error"]["code"] == "search_index_unavailable_split_db"
    finally:
        clear_engine_cache()


async def test_sys_session_search_registration_dispatch_and_30kb_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Product schema carries zero .collab / ledger references; registered across read-only sets.
    schema = SysSessionSearchTool().get_schema()
    schema_text = json.dumps(schema).lower()
    for forbidden in (".collab", "token-ledger", "handoff.md", "state.md"):
        assert forbidden not in schema_text

    spec = AgentSpec(spec_version=1, name="test", description="test")
    mgr = ToolManager(spec)
    assert "sys_session_search" in mgr._tools
    assert "sys_session_search" in _READ_NO_PATH
    core_tier_names = {
        pat for tier in _AGY_TOOL_PRIORITY_TIERS if tier.core for pat in tier.patterns
    }
    assert "sys_session_search" in core_tier_names

    # 2. Runner REST dispatch & 30,000 UTF-8 byte ceiling over live ASGI client.
    db_uri = f"sqlite:///{tmp_path / 'mcp.db'}"
    try:
        ctx = _build_test_app(db_uri, tmp_path, monkeypatch)
        for i in range(25):
            c = ctx.store.create_conversation(title=f"Mega digest topic {i}")
            ctx.perms.grant("alice@example.com", c.id, LEVEL_OWNER)
            ctx.store.append(
                c.id,
                [
                    NewConversationItem(
                        type="message",
                        status="completed",
                        response_id=f"r_{i}",
                        data={
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": f"megatoken {'中文内容' * 400}"}
                            ],
                        },
                    )
                ],
            )
        ctx.store.search_index.refresh_dirty_batch(limit=50)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("alice@example.com")),
            base_url="http://127.0.0.1:6767",
        ) as runner_client:
            raw_out = await _execute_session_query_tool(
                "sys_session_search",
                json.dumps({"query": "megatoken", "limit": 25}),
                conversation_id="conv-caller",
                server_client=runner_client,
            )
            assert len(raw_out.encode("utf-8")) <= 30_000
            parsed = json.loads(raw_out)
            assert parsed["total_returned"] >= 1
            assert parsed["results"][0]["url"].startswith("http://127.0.0.1:6767/c/")
    finally:
        clear_engine_cache()


async def test_mcp_cursor_refetch_invoke_and_route_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for Findings 1, 2, 12, 13 (MCP cursor, invoke, epoch, archived_only)."""
    from omnigent.tools.base import ToolContext

    db_uri = f"sqlite:///{tmp_path / 'mcp_cursor.db'}"
    try:
        ctx = _build_test_app(db_uri, tmp_path, monkeypatch)

        # Finding 1: In-process invoke() must never bypass caller ACLs with caller=None.
        secret_conv = ctx.store.create_conversation(title="Secret private alpha")
        ctx.perms.grant("bob@example.com", secret_conv.id, LEVEL_OWNER)
        direct_out = json.loads(
            SysSessionSearchTool().invoke(
                json.dumps({"query": "Secret", "visibility": "mine"}),
                ToolContext(task_id="t-1", agent_id="ag-1", conversation_id="conv-x"),
            )
        )
        assert "error" in direct_out and not direct_out.get("results")

        # Seed 28 sessions whose digests force 30 KB trimming inside _session_search_via_rest.
        first_conv_id: str | None = None
        for i in range(28):
            c = ctx.store.create_conversation(title=f"Pageprobe topic {i:02d}")
            if first_conv_id is None:
                first_conv_id = c.id
            ctx.perms.grant("alice@example.com", c.id, LEVEL_OWNER)
            ctx.store.append(
                c.id,
                [
                    NewConversationItem(
                        type="message",
                        status="completed",
                        response_id=f"r_pg_{i}",
                        data={
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": f"pageprobe {'数据内容' * 450}"}
                            ],
                        },
                    )
                ],
            )
        assert first_conv_id is not None
        with ctx.engine.begin() as conn:
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == first_conv_id)
                .values(archived=True, archived_at=_utc(2026, 12, 1))
            )
        ctx.store.search_index.upsert_metadata(0, first_conv_id)
        ctx.store.search_index.refresh_dirty_batch(limit=100)

        alice_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("alice@example.com")),
            base_url="http://127.0.0.1:6767",
        )
        async with alice_client as runner_client:
            # Finding 2: Paging page 1 -> page 2 via next_cursor must NOT skip trimmed hits.
            seen_ids: list[str] = []
            cursor: str | None = None
            for _ in range(8):
                payload_args: dict[str, object] = {"query": "pageprobe", "limit": 28}
                if cursor is not None:
                    payload_args["cursor"] = cursor
                raw = await _execute_session_query_tool(
                    "sys_session_search",
                    json.dumps(payload_args),
                    conversation_id="conv-caller",
                    server_client=runner_client,
                )
                assert len(raw.encode("utf-8")) <= 30_000
                page = json.loads(raw)
                assert not page.get("error")
                seen_ids.extend(hit["session_id"] for hit in page["results"])
                cursor = page.get("next_cursor")
                if not page["has_more"]:
                    break
            assert len(seen_ids) == 28 and len(set(seen_ids)) == 28

            # Finding 12: archived_only=true excludes unarchived active sessions.
            arch_resp = await runner_client.get(
                "/v1/sessions/search",
                params={"query": "pageprobe", "archived_only": "true", "limit": 50},
            )
            assert arch_resp.status_code == 200
            assert arch_resp.json()["total_returned"] == 1
            assert all(hit["archived"] is True for hit in arch_resp.json()["results"])

            # Finding 13: Out-of-range / malformed epochs & huge offset cursor return 400.
            bad_epoch = await runner_client.get(
                "/v1/sessions/search",
                params={"query": "pageprobe", "after": "999999999999999"},
            )
            assert bad_epoch.status_code == 400
            malformed_epoch = await runner_client.get(
                "/v1/sessions/search",
                params={"query": "pageprobe", "after": "--1"},
            )
            assert malformed_epoch.status_code == 400

            # Finding 12: Server sort_field=title&sort_order=asc orders across pages.
            title_p1 = await runner_client.get(
                "/v1/sessions/search",
                params={
                    "query": "pageprobe",
                    "sort_field": "title",
                    "sort_order": "asc",
                    "limit": 5,
                },
            )
            assert title_p1.status_code == 200
            titles_1 = [h["title"] for h in title_p1.json()["results"]]
            assert titles_1 == sorted(titles_1)

            # Finding 13: Emitted cursor never exceeds _MAX_SEARCH_OFFSET (500).
            import base64

            from omnigent.stores.conversation_store.search_index import _cursor_fingerprint

            fp = _cursor_fingerprint(
                query="pageprobe",
                scope="index",
                tier="all",
                include_archived=True,
                visibility="mine",
                project=None,
                agent_name=None,
                host_id=None,
                after=None,
                before=None,
                sort="relevance",
            )
            edge_cursor = (
                base64.urlsafe_b64encode(json.dumps({"v": 1, "fp": fp, "o": 500}).encode())
                .decode()
                .rstrip("=")
            )
            edge_resp = await runner_client.get(
                "/v1/sessions/search",
                params={"query": "pageprobe", "cursor": edge_cursor, "limit": 50},
            )
            assert edge_resp.status_code == 200
            assert edge_resp.json()["next_cursor"] is None

            huge_cursor = (
                base64.urlsafe_b64encode(json.dumps({"v": 1, "fp": fp, "o": 5000}).encode())
                .decode()
                .rstrip("=")
            )
            bad_cursor = await runner_client.get(
                "/v1/sessions/search",
                params={"query": "pageprobe", "cursor": huge_cursor},
            )
            assert bad_cursor.status_code == 400

            # Spec-5 (legacy pack restore): omit accounts-mode grants if registration missing.
            manifest_09 = tmp_path / "cold-archive" / "w0"
            # Covered by direct manifest-stripped restore verification below.
            _ = manifest_09

            # Std-2: Exhausting 4 refetches inside _session_search_via_rest fails closed.
            huge_single_hit = {
                "results": [
                    {
                        "session_id": f"{idx:032x}",
                        "root_id": f"{idx:032x}",
                        "title": f"Oversized {idx}",
                        "storage_tier": "hot",
                        "archived": False,
                        "snippet": "x" * 2000,
                        "digest_text": "d" * 2000,
                        "created_at": 100,
                        "updated_at": 100,
                        "score": 1.0,
                        "next_action": "open_or_history",
                    }
                    for idx in range(50)
                ],
                "has_more": True,
                "next_cursor": "cursor-end",
                "search_mode": "native_fts",
                "cold_included": False,
            }

            class _AlwaysHugeClient:
                base_url = "http://127.0.0.1:6767"

                async def get(self, *_a: object, **_kw: object) -> httpx.Response:
                    return httpx.Response(200, json=huge_single_hit)

            from omnigent.runner.tool_dispatch import _session_search_via_rest

            budget_err = json.loads(
                await _session_search_via_rest(
                    {"query": "oversized", "limit": 50},
                    _AlwaysHugeClient(),  # type: ignore[arg-type]
                )
            )
            assert "error" in budget_err and "results" not in budget_err
    finally:
        clear_engine_cache()


async def test_deleted_and_reregistered_account_loses_cold_and_restored_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for Finding 5: deleted account cold ownership is revoked on reuse and restore."""
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    db_uri = f"sqlite:///{tmp_path / 'acct_revoke.db'}"
    try:
        ctx = _build_test_app(db_uri, tmp_path, monkeypatch)
        accounts = SqlAlchemyAccountStore(db_uri)
        accounts.create_user_with_password("dana@example.com", "OldPass123!", is_admin=False)

        conv = ctx.store.create_conversation(title="Dana cold vault note")
        ctx.perms.grant("dana@example.com", conv.id, LEVEL_OWNER)
        ctx.store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r_cold_1",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "danavaultsecret"}],
                    },
                )
            ],
        )
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == conv.id)
                .values(
                    archived=True,
                    archived_at=_utc(2026, 9, 10),
                    updated_at=_utc(2026, 9, 10),
                )
            )
        ctx.store.search_index.upsert_metadata(0, conv.id)
        ctx.store.search_index.refresh_dirty_batch(limit=20)
        summary = await ctx.job.sweep_once(now=_utc(2026, 12, 7))
        assert summary.trees_deleted == 1

        # Delete dana and re-register the same username dana@example.com.
        assert accounts.delete_user("dana@example.com") is True
        accounts.create_user_with_password("dana@example.com", "NewPass123!", is_admin=False)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ctx.app_for_user("dana@example.com")),
            base_url="http://test",
        ) as new_dana:
            search_resp = await new_dana.get(
                "/v1/sessions/search",
                params={"query": "danavaultsecret", "visibility": "all"},
            )
            assert search_resp.status_code == 200
            assert search_resp.json()["results"] == []

            cold_resp = await new_dana.get(f"/v1/sessions/cold/{normalize_root_id(conv.id)}")
            assert cold_resp.status_code == 404

            # Restore pack as admin; re-registered dana must NOT regain ownership or search hits.
            ctx.archive.restore_tree(0, conv.id)
            after_restore = await new_dana.get(
                "/v1/sessions/search",
                params={"query": "danavaultsecret", "visibility": "all"},
            )
            assert after_restore.status_code == 200
            assert after_restore.json()["results"] == []

            # Simulate legacy pack without index row or grant_registrations -> omit legacy grant.
            from sqlalchemy import delete as sa_delete

            from omnigent.db.db_models import SqlSessionSearchIndex

            manifest_p = tmp_path / "cold-archive" / "w0" / "2026-09" / "manifest.jsonl"
            stripped_lines = []
            for raw in manifest_p.read_text(encoding="utf-8").splitlines():
                ev = json.loads(raw)
                ev.pop("grant_registrations", None)
                stripped_lines.append(json.dumps(ev))
            manifest_p.write_text("\n".join(stripped_lines) + "\n", encoding="utf-8")
            await ctx.store.delete_conversation(conv.id)
            with get_or_create_engine(db_uri).begin() as conn:
                conn.execute(
                    sa_delete(SqlSessionSearchIndex).where(
                        SqlSessionSearchIndex.session_id == conv.id
                    )
                )
            ctx.archive.restore_tree(0, conv.id)
            assert ctx.store.get_conversation(conv.id) is not None
            after_legacy = await new_dana.get(
                "/v1/sessions/search",
                params={"query": "danavaultsecret", "visibility": "all"},
            )
            assert after_legacy.status_code == 200
            assert after_legacy.json()["results"] == []
    finally:
        clear_engine_cache()
