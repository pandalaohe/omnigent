"""Server tests for S2 Organizer settings, Library Agent borrowing, capability, and worker."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from omnigent.db.db_models import SqlTaskBoardOrganizerQueue
from omnigent.runtime import get_caps
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.custom_agents_store import CustomAgentsStore
from omnigent.server.task_board.organizer import OrganizerBatchOutput, TaskBoardDigestWorker
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "alice@example.test"


def _make_agent_bundle(*, harness: str, model: str, instructions: str) -> bytes:
    cfg = f"""spec_version: 1
name: digest-agent
description: Saved digest helper
instructions: {json.dumps(instructions)}
executor:
  type: omnigent
  model: {model}
  config:
    harness: {harness}
"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = cfg.encode("utf-8")
        info = tarfile.TarInfo("config.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@dataclass
class _RecordedCall:
    model: str
    instructions: str
    input_payload: Any
    tools: list[Any]
    connection_params: dict[str, str] | None


class _FakeResponses:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[_RecordedCall] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(
            _RecordedCall(
                model=kwargs["model"],
                instructions=kwargs["instructions"],
                input_payload=kwargs["input"],
                tools=list(kwargs.get("tools") or []),
                connection_params=kwargs.get("connection_params"),
            )
        )
        return self._handler(kwargs, len(self.calls))


class _FakeLLMClient:
    def __init__(self, handler: Any) -> None:
        self.responses = _FakeResponses(handler)


def _build_full_app(
    tmp_path: Path,
    *,
    server_config: dict[str, Any] | None = None,
) -> Any:
    uri = f"sqlite:///{tmp_path / 'digest_org.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(uri),
        conversation_store=SqlAlchemyConversationStore(uri),
        file_store=SqlAlchemyFileStore(uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        server_config=server_config,
    )


def test_capability_flag_and_digest_worker_run_without_attention_hub(
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. task_board enabled + attention_hub disabled -> capability == 1 & worker attached.
    app = _build_full_app(
        tmp_path,
        server_config={"task_board": {"enabled": True}, "attention_hub": False},
    )
    with TestClient(app) as client:
        info = client.get("/v1/info")
        assert info.status_code == 200
        assert info.json()["attention_hub_enabled"] is False
        assert info.json()["task_board_digest_contract"] == 1
        assert isinstance(
            getattr(app.state, "task_board_digest_worker", None), TaskBoardDigestWorker
        )

    # 2. task_board disabled -> capability 0
    gated_app = _build_full_app(
        tmp_path / "gated",
        server_config={"task_board": {"enabled": False}},
    )
    with TestClient(gated_app) as gated_client:
        info_off = gated_client.get("/v1/info")
        assert info_off.status_code == 200
        assert info_off.json()["task_board_digest_contract"] == 0


@pytest.mark.asyncio
async def test_organizer_settings_library_agent_validation_and_toolless_calls(
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _build_full_app(
        tmp_path,
        server_config={"task_board": {"enabled": True}, "attention_hub": False},
    )
    monkeypatch.setattr(
        get_caps(),
        "llm",
        SimpleNamespace(model="openai/test-digest-model"),
        raising=False,
    )
    monkeypatch.setattr(
        get_caps(),
        "policy_llm_connection_factory",
        lambda: {"base_url": "https://llm.example.test/v1", "api_key": "test-key"},
        raising=False,
    )

    def _llm_reply(kwargs: dict[str, Any], _idx: int) -> Any:
        payload = json.loads(kwargs["input"][0]["content"])
        dirty = payload.get("dirty_asks", [])
        unlinked = payload.get("unlinked_items", [])
        summaries = [
            {"ask_id": a["ask_id"], "summary": f"Concise summary: {a['title']}"} for a in dirty
        ]
        suggestions = []
        if not dirty and not payload.get("existing_asks") and len(unlinked) >= 2:
            suggestions.append(
                {
                    "target_ask_id": None,
                    "candidate_title": "Grouped legacy cluster",
                    "item_refs": [
                        {"source_id": item["source_id"], "uid": item["uid"]}
                        for item in unlinked[:2]
                    ],
                    "reason": "Related legacy tasks",
                    "confidence": 0.85,
                }
            )
        content = json.dumps(
            {
                "ask_summaries": summaries,
                "suggestions": suggestions,
                "project_summary": "All caught up",
            }
        )
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text=content)])],
            output_text=content,
        )

    fake_llm = _FakeLLMClient(_llm_reply)
    app.state.organizer_llm_client = fake_llm

    with TestClient(app) as client:
        # Seed saved Library Agents: one API-backed agent and one native CLI-only agent.
        custom_store: CustomAgentsStore = app.state.custom_agents_store
        artifacts: LocalArtifactStore = app.state.artifact_store
        local_owner = "local"

        api_bundle = _make_agent_bundle(
            harness="open-responses",
            model="openai/test-custom-agent-model",
            instructions="Stay terse and factual.",
        )
        api_key = "bundles/ca_api.tar.gz"
        artifacts.put(api_key, api_bundle)
        custom_store.create(
            local_owner,
            {
                "id": "ca_api1",
                "name": "API Organizer",
                "description": "API agent",
                "harness": "open-responses",
                "model": "openai/test-custom-agent-model",
                "bundle_location": api_key,
            },
        )

        cli_bundle = _make_agent_bundle(
            harness="codex",
            model="test-cli-model",
            instructions="CLI worker",
        )
        cli_key = "bundles/ca_cli.tar.gz"
        artifacts.put(cli_key, cli_bundle)
        custom_store.create(
            local_owner,
            {
                "id": "ca_cli1",
                "name": "CLI Agent",
                "description": "Local CLI",
                "harness": "codex",
                "model": "test-cli-model",
                "bundle_location": cli_key,
            },
        )

        got = client.get("/v1/me/tasks/organizer/settings")
        assert got.status_code == 200
        opts = {o["agent_id"]: o for o in got.json()["agent_options"]}
        assert opts["ca_api1"]["supported"] is True
        assert opts["ca_cli1"]["supported"] is False

        # Reject saving CLI-only Library Agent with 422 model_unavailable.
        bad_patch = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"mode": "custom", "agent_id": "ca_cli1"},
        )
        assert bad_patch.status_code == 422
        assert bad_patch.json()["code"] == "model_unavailable"

        # Save valid custom Library Agent + cadence.
        good_patch = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"mode": "custom", "agent_id": "ca_api1", "cadence": "6h"},
        )
        assert good_patch.status_code == 200
        assert good_patch.json()["settings"]["agent_id"] == "ca_api1"
        assert good_patch.json()["settings"]["cadence"] == "6h"

        # Verify namespace persisted inside user_preferences_store.
        persisted = app.state.user_preferences_store.get(local_owner)
        assert persisted["settings"]["task_board_organizer"]["agent_id"] == "ca_api1"

        # Legacy project with 0 Asks and 2 unlinked tasks -> preview proposes without DB write.
        tb_store: TaskBoardStore = app.state.task_board_store
        tb_store.native_create(
            local_owner, "user:local", {"title": "Legacy alpha", "project": "p-leg"}
        )
        tb_store.native_create(
            local_owner, "user:local", {"title": "Legacy beta", "project": "p-leg"}
        )

        preview = client.post("/v1/me/tasks/organizer/preview", json={"project": "p-leg"})
        assert preview.status_code == 200
        assert preview.json()["dry_run"] is True
        assert preview.json()["llm_calls"] == 1
        assert len(preview.json()["proposed"]["candidate_groups"]) == 1
        assert fake_llm.responses.calls[-1].tools == []
        assert "Stay terse and factual." in fake_llm.responses.calls[-1].instructions
        assert fake_llm.responses.calls[-1].model == "openai/test-custom-agent-model"

        # Preview wrote 0 cand_* rows.
        digest_before = client.get("/v1/me/tasks/progress/project", params={"project": "p-leg"})
        assert digest_before.json()["possible_related"]["total"] == 0

        # Real /organizer/run commits candidate group into possible_related.
        ran = client.post("/v1/me/tasks/organizer/run", json={"project": "p-leg"})
        assert ran.status_code == 200
        assert ran.json()["committed"] is True
        digest_after = client.get("/v1/me/tasks/progress/project", params={"project": "p-leg"})
        assert digest_after.json()["possible_related"]["total"] == 1

        # /run marked processed_rev == dirty_rev; next worker sweep skips with 0 LLM calls.
        worker = TaskBoardDigestWorker(tb_store, llm_client=fake_llm)
        worker._app = app
        sweep_clean = await worker.sweep_once(wait_for_dispatched=True)
        assert sweep_clean["dispatched"] == 0

        # T5: Seed 25 dirty Asks + expired offer -> sweep_once drains in 2 batches.
        t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
        expired_ask = tb_store.create_ask(
            local_owner, project_key="p-t5", title="Expire check", now=t0 - timedelta(days=4)
        )["ask"]
        tb_store.create_acceptance_offer(
            local_owner,
            source_id="native",
            ask_id=expired_ask["ask_id"],
            project_key="p-t5",
            auto_accept_days=3,
            now=t0 - timedelta(days=4),
        )
        for idx in range(25):
            tb_store.create_ask(
                local_owner,
                project_key="p-t5",
                title=f"Worker ask {idx}",
                now=t0 + timedelta(seconds=idx),
            )
        # Ensure queue next_due_at is due at t0 + 30s
        with tb_store._writes("due_queue") as s:
            q = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, "p-t5"))
            assert q is not None
            q.next_due_at = (t0 + timedelta(seconds=25)).timestamp()

        calls_before = len(fake_llm.responses.calls)
        sw1 = await worker.sweep_once(
            now=(t0 + timedelta(seconds=30)).timestamp(), wait_for_dispatched=True
        )
        assert sw1["expired_settled"] == 1
        assert sw1["dispatched"] == 1
        assert len(fake_llm.responses.calls) == calls_before + 1

        sw2 = await worker.sweep_once(
            now=(t0 + timedelta(seconds=36)).timestamp(), wait_for_dispatched=True
        )
        assert sw2["dispatched"] == 1
        assert len(fake_llm.responses.calls) == calls_before + 2

        # Queue is now clean -> 3rd sweep makes 0 LLM calls.
        sw3 = await worker.sweep_once(
            now=(t0 + timedelta(seconds=60)).timestamp(), wait_for_dispatched=True
        )
        assert sw3["dispatched"] == 0


async def test_organizer_batch_output_strict_and_filtering_on_preview_and_commit(
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        get_caps(),
        "llm",
        SimpleNamespace(model="openai/test-digest-model"),
        raising=False,
    )
    monkeypatch.setattr(
        get_caps(),
        "policy_llm_connection_factory",
        lambda: {"base_url": "https://llm.example.test/v1", "api_key": "test-key"},
        raising=False,
    )

    with pytest.raises(ValidationError):
        OrganizerBatchOutput.model_validate({})
    with pytest.raises(ValidationError):
        OrganizerBatchOutput.model_validate(
            {"ask_summaries": [], "suggestions": [], "unexpected_extra": True}
        )

    app = _build_full_app(tmp_path)
    local_owner = "local"

    with TestClient(app) as client:
        lifespan_worker = getattr(app.state, "task_board_digest_worker", None)
        if lifespan_worker is not None and client.portal is not None:
            client.portal.call(lifespan_worker.shutdown)
        tb_store: TaskBoardStore = app.state.task_board_store
        ask_ok = tb_store.create_ask(local_owner, project_key="p-filt", title="Valid Ask")["ask"]
        item_ok = tb_store.native_create(
            local_owner, "user:local", {"title": "In-project item", "project": "p-filt"}
        )
        item_other = tb_store.native_create(
            local_owner, "user:local", {"title": "Cross-project item", "project": "p-other"}
        )

        # Fake LLM returns one valid suggestion plus hallucinated/cross-project entries.
        def _noisy_reply(_kwargs: dict[str, Any], _idx: int) -> Any:
            content = json.dumps(
                {
                    "ask_summaries": [{"ask_id": ask_ok["ask_id"], "summary": "Scoped summary"}],
                    "suggestions": [
                        {
                            "target_ask_id": ask_ok["ask_id"],
                            "item_refs": [
                                {"source_id": "native", "uid": item_ok["uid"]},
                                {"source_id": "native", "uid": "uid_hallucinated"},
                                {"source_id": "native", "uid": item_other["uid"]},
                            ],
                            "reason": "mixed refs",
                            "confidence": 0.9,
                        },
                        {
                            "target_ask_id": "ask_hallucinated",
                            "item_refs": [{"source_id": "native", "uid": item_ok["uid"]}],
                            "reason": "invented ask",
                            "confidence": 0.8,
                        },
                        {
                            "target_ask_id": None,
                            "candidate_title": "Ghost cluster",
                            "item_refs": [
                                {"source_id": "native", "uid": "uid_hallucinated"},
                                {"source_id": "native", "uid": item_other["uid"]},
                            ],
                            "reason": "all invalid items",
                            "confidence": 0.7,
                        },
                    ],
                    "project_summary": "Filtered cleanly",
                }
            )
            return SimpleNamespace(
                status="completed",
                output=[SimpleNamespace(content=[SimpleNamespace(text=content)])],
                output_text=content,
            )

        app.state.organizer_llm_client = _FakeLLMClient(_noisy_reply)

        preview = client.post("/v1/me/tasks/organizer/preview", json={"project": "p-filt"})
        assert preview.status_code == 200
        proposed = preview.json()["proposed"]
        assert proposed["candidate_links"] == [
            {
                "ask_id": ask_ok["ask_id"],
                "source_id": "native",
                "uid": item_ok["uid"],
                "reason": "mixed refs",
                "confidence": 0.9,
            }
        ]
        assert proposed["candidate_groups"] == []

        ran = client.post("/v1/me/tasks/organizer/run", json={"project": "p-filt"})
        assert ran.status_code == 200
        assert ran.json()["committed"] is True
        assert ran.json()["applied_links"] == 1
        assert ran.json()["applied_groups"] == 0

        fetched = client.get(f"/v1/me/tasks/asks/{ask_ok['ask_id']}")
        assert fetched.status_code == 200
        assert [
            (link["source_id"], link["uid"], link["link_state"])
            for link in fetched.json()["links"]
        ] == [("native", item_ok["uid"], "suggested")]


async def test_worker_sweep_once_disabled_rows_do_not_starve_and_live_claim_uses_fresh_time(
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        get_caps(),
        "llm",
        SimpleNamespace(model="openai/test-digest-model"),
        raising=False,
    )
    monkeypatch.setattr(
        get_caps(),
        "policy_llm_connection_factory",
        lambda: {"base_url": "https://llm.example.test/v1", "api_key": "test-key"},
        raising=False,
    )

    def _ok_reply(kwargs: dict[str, Any], _idx: int) -> Any:
        payload = json.loads(kwargs["input"][0]["content"])
        summaries = [
            {"ask_id": a["ask_id"], "summary": f"Summary {a['ask_id']}"}
            for a in payload.get("dirty_asks", [])
        ]
        content = json.dumps(
            {"ask_summaries": summaries, "suggestions": [], "project_summary": "OK"}
        )
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text=content)])],
            output_text=content,
        )

    app = _build_full_app(tmp_path)
    fake_llm = _FakeLLMClient(_ok_reply)
    app.state.organizer_llm_client = fake_llm
    local_owner = "local"

    with TestClient(app) as client:
        lifespan_worker = getattr(app.state, "task_board_digest_worker", None)
        if lifespan_worker is not None and client.portal is not None:
            client.portal.call(lifespan_worker.shutdown)
        tb_store: TaskBoardStore = app.state.task_board_store
        t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

        # Seed 25 disabled queues ahead of "enabled-p" + an active continuation overflow queue.
        project_cadences: dict[str, str] = {}
        for idx in range(25):
            pk = f"disabled-{idx:02d}"
            project_cadences[pk] = "off" if idx < 15 else "manual"
            tb_store.create_ask(local_owner, project_key=pk, title=f"Disabled {idx}", now=t0)
        tb_store.create_ask(
            local_owner,
            project_key="enabled-p",
            title="Enabled Ask",
            now=t0 + timedelta(seconds=10),
        )
        tb_store.create_ask(
            local_owner,
            project_key="enabled-overflow",
            title="Overflow Ask",
            now=t0 + timedelta(seconds=12),
        )
        with tb_store._writes("set_earlier_due") as s:
            for idx in range(25):
                q = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, f"disabled-{idx:02d}"))
                assert q is not None
                q.next_due_at = (t0 + timedelta(seconds=idx)).timestamp()
            q_en = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, "enabled-p"))
            assert q_en is not None
            q_en.next_due_at = (t0 + timedelta(seconds=30)).timestamp()
            q_ov = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, "enabled-overflow"))
            assert q_ov is not None
            q_ov.last_run_at = (t0 - timedelta(hours=1)).timestamp()
            q_ov.remaining_backlog = 1
            q_ov.next_due_at = (t0 + timedelta(seconds=45)).timestamp()

        patch = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"cadence": "6h", "project_cadences": project_cadences},
        )
        assert patch.status_code == 200
        # Restore disabled queues + overflow retry before worker self-heals disabled queues.
        with tb_store._writes("restore_stale_due") as s:
            for idx in range(25):
                q = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, f"disabled-{idx:02d}"))
                assert q is not None
                q.next_due_at = (t0 + timedelta(seconds=idx)).timestamp()
            q_ov2 = s.get(SqlTaskBoardOrganizerQueue, (0, local_owner, "enabled-overflow"))
            assert q_ov2 is not None
            q_ov2.next_due_at = (t0 + timedelta(seconds=45)).timestamp()

        worker = TaskBoardDigestWorker(tb_store, llm_client=fake_llm)
        worker._app = app
        sw = await worker.sweep_once(
            now=(t0 + timedelta(seconds=40)).timestamp(),
            wait_for_dispatched=True,
        )
        assert sw["dispatched"] == 1
        assert len(fake_llm.responses.calls) == 1
        statuses = {
            row["project_key"]: row for row in tb_store.read_organizer_queue_statuses(local_owner)
        }
        assert statuses["disabled-00"]["next_due_at"] is None
        assert statuses["enabled-p"]["processed_rev"] == statuses["enabled-p"]["dirty_rev"]
        assert statuses["enabled-overflow"]["next_due_at"] == "2026-12-15T12:00:45Z"
        assert (
            tb_store.claim_organizer_lease(
                local_owner, "enabled-overflow", now=t0 + timedelta(seconds=46)
            )
            is not None
        )
        assert tb_store.disable_organizer_queue(
            local_owner, "enabled-overflow", now=t0 + timedelta(seconds=47)
        )

        # Verify live sweeps (now=None) do NOT pass stale sweep time to run_organizer_batch.
        from omnigent.server.task_board import organizer as org_mod

        seen_now_args: list[float | None] = []
        real_run_batch = org_mod.run_organizer_batch

        async def _spy_run_batch(**kwargs: Any) -> dict[str, Any]:
            seen_now_args.append(kwargs.get("now"))
            return await real_run_batch(**kwargs)

        monkeypatch.setattr(org_mod, "run_organizer_batch", _spy_run_batch)
        tb_store.create_ask(local_owner, project_key="enabled-live", title="Live fresh clock")
        sw_live = await worker.sweep_once(wait_for_dispatched=True)
        assert sw_live["dispatched"] == 1
        assert seen_now_args == [None]


def test_organizer_settings_delay_only_patch_succeeds_when_saved_custom_agent_unavailable(
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        get_caps(),
        "llm",
        SimpleNamespace(model="openai/test-digest-model"),
        raising=False,
    )
    monkeypatch.setattr(
        get_caps(),
        "policy_llm_connection_factory",
        lambda: {"base_url": "https://llm.example.test/v1", "api_key": "test-key"},
        raising=False,
    )
    app = _build_full_app(
        tmp_path / "b2_delay_only",
        server_config={"task_board": {"enabled": True}, "attention_hub": False},
    )
    with TestClient(app) as client:
        custom_store: CustomAgentsStore = app.state.custom_agents_store
        artifacts: LocalArtifactStore = app.state.artifact_store
        local_owner = "local"

        bundle_key = "bundles/ca_ephemeral.tar.gz"
        artifacts.put(
            bundle_key,
            _make_agent_bundle(
                harness="open-responses",
                model="openai/test-ephemeral-model",
                instructions="Keep short.",
            ),
        )
        custom_store.create(
            local_owner,
            {
                "id": "ca_ephemeral",
                "name": "Ephemeral Agent",
                "description": "API agent",
                "harness": "open-responses",
                "model": "openai/test-ephemeral-model",
                "bundle_location": bundle_key,
            },
        )

        saved = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"mode": "custom", "agent_id": "ca_ephemeral", "cadence": "2h"},
        )
        assert saved.status_code == 200

        # Saved custom agent later disappears -> delay-only edit still succeeds.
        custom_store.delete(local_owner, "ca_ephemeral")

        delay_only = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"auto_accept_days": 7},
        )
        assert delay_only.status_code == 200
        assert delay_only.json()["settings"]["auto_accept_days"] == 7
        assert delay_only.json()["settings"]["agent_id"] == "ca_ephemeral"

        # Switching model/agent still validates target availability.
        change_agent = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"agent_id": "missing-agent"},
        )
        assert change_agent.status_code == 422

        # Disabling cadence works, and re-enabling from off validates the saved custom agent.
        turned_off = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"cadence": "off"},
        )
        assert turned_off.status_code == 200
        re_enabled = client.patch(
            "/v1/me/tasks/organizer/settings",
            json={"cadence": "2h"},
        )
        assert re_enabled.status_code == 422
