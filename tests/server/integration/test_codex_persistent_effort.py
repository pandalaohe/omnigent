"""Server and runner integration tests for Codex ``persistent`` reasoning effort."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.inner.executor import ExecutorConfig
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent

_CODEX_CATALOG = [
    {
        "id": "gpt-6.3-astra",
        "isDefault": True,
        "supportedReasoningEfforts": [
            {"reasoningEffort": "high"},
            {"reasoningEffort": "ultra"},
            {"reasoningEffort": "persistent"},
        ],
    },
    {
        "id": "gpt-6.2-astra",
        "supportedReasoningEfforts": [
            {"reasoningEffort": "low"},
            {"reasoningEffort": "medium"},
            {"reasoningEffort": "high"},
            {"reasoningEffort": "xhigh"},
        ],
    },
]


def _seed_host_codex_catalog(
    app: FastAPI,
    db_uri: str,
    host_id: str,
    models: list[dict[str, Any]],
) -> None:
    hosts = getattr(app.state, "host_store", None) or HostStore(db_uri)
    hosts.upsert_on_connect(host_id, f"host-{host_id[-4:]}", RESERVED_USER_LOCAL)
    app.state.host_store = hosts
    app.state.host_registry = None
    store = HostModelCatalogCacheStore(db_uri)
    app.state.host_model_catalog_cache_store = store
    store.upsert(host_id, "codex-native", models, 1700000000)


@pytest.fixture()
def _echo_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.server.routes._sessions import orchestration

    async def _validate(**kwargs: object) -> str:
        return str(kwargs["workspace"])

    monkeypatch.setattr(orchestration, "_validate_session_workspace", _validate)


@pytest.mark.asyncio
async def test_session_create_patch_and_fork_codex_persistent_effort(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    _echo_workspace: None,
) -> None:
    """Create/update/fork accept ``persistent`` only on codex-native + cataloged model."""
    host_id = "000000000000000000000000000000a1"
    hosts = getattr(app.state, "host_store", None) or HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host-a1", RESERVED_USER_LOCAL)
    app.state.host_store = hosts
    app.state.host_registry = None
    agent = await create_test_agent(
        client,
        name="codex-native-ui",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    # Without catalog cached yet -> fail closed.
    no_cat = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "model_override": "gpt-6.3-astra",
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert no_cat.status_code == 400, no_cat.text
    assert "catalog" in no_cat.json()["error"]["message"].lower()

    _seed_host_codex_catalog(app, db_uri, host_id, _CODEX_CATALOG)

    # Unsupported model on codex-native -> rejected.
    bad_model = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "model_override": "gpt-6.2-astra",
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert bad_model.status_code == 400, bad_model.text
    assert "persistent" in bad_model.json()["error"]["message"].lower()

    # Non-codex-native harness (codex SDK and claude-native) -> rejected even with catalog.
    sdk_agent = await create_test_agent(
        client,
        name="codex-sdk-agent",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex"}},
    )
    sdk_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": sdk_agent["id"],
            "model_override": "gpt-6.3-astra",
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert sdk_resp.status_code == 400, sdk_resp.text

    claude_agent = await create_test_agent(
        client,
        name="claude-agent",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    claude_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": claude_agent["id"],
            "model_override": "claude-opus-4-7",
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert claude_resp.status_code == 400, claude_resp.text

    # Allowed on codex-native + gpt-6.3-astra.
    created = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "model_override": "gpt-6.3-astra",
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert created.json()["reasoning_effort"] == "persistent"

    # Also allowed when model_override is omitted and catalog default is gpt-6.3-astra.
    created_default = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "reasoning_effort": "persistent",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "initial_items": [],
        },
    )
    assert created_default.status_code == 201, created_default.text
    assert created_default.json()["reasoning_effort"] == "persistent"

    # PATCH: switching model away from gpt-6.3-astra clamps persisted effort off "persistent".
    patched_model = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "gpt-6.2-astra", "silent": True},
    )
    assert patched_model.status_code == 200, patched_model.text
    assert patched_model.json()["reasoning_effort"] == "xhigh"

    # PATCH: requesting "persistent" while on gpt-6.2-astra is rejected.
    rejected_patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"reasoning_effort": "persistent", "silent": True},
    )
    assert rejected_patch.status_code == 400, rejected_patch.text

    # PATCH: switching back to gpt-6.3-astra + persistent succeeds.
    allowed_patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "gpt-6.3-astra", "reasoning_effort": "persistent", "silent": True},
    )
    assert allowed_patch.status_code == 200, allowed_patch.text
    assert allowed_patch.json()["reasoning_effort"] == "persistent"

    # Fork onto unsupported model -> rejected.
    bad_fork = await client.post(
        f"/v1/sessions/{sid}/fork",
        json={"model_override": "gpt-6.2-astra", "reasoning_effort": "persistent"},
    )
    assert bad_fork.status_code == 400, bad_fork.text

    # Fork onto supported model -> allowed; managed fork -> rejected.
    ok_fork = await client.post(
        f"/v1/sessions/{sid}/fork",
        json={"model_override": "gpt-6.3-astra", "reasoning_effort": "persistent"},
    )
    assert ok_fork.status_code == 201, ok_fork.text
    assert ok_fork.json()["reasoning_effort"] == "persistent"

    managed_fork = await client.post(
        f"/v1/sessions/{sid}/fork",
        json={"host_type": "managed", "reasoning_effort": "persistent"},
    )
    assert managed_fork.status_code == 400, managed_fork.text


@pytest.mark.asyncio
async def test_external_reasoning_effort_change_validates_persistent(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    _echo_workspace: None,
) -> None:
    """Terminal ``persistent`` effort works only on compatible codex-native sessions."""
    from omnigent.server.routes._sessions.common import _model_options_cache

    host_id = "000000000000000000000000000000b2"
    _seed_host_codex_catalog(app, db_uri, host_id, _CODEX_CATALOG)

    codex_agent = await create_test_agent(
        client,
        name="codex-native-ui",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    s_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": codex_agent["id"],
            "model_override": "gpt-6.3-astra",
            "host_id": host_id,
            "workspace": "/opt/work/omnigent/fork/wt",
            "labels": {"omnigent.wrapper": "codex-native-ui"},
            "initial_items": [],
        },
    )
    assert s_resp.status_code == 201, s_resp.text
    codex_sid = s_resp.json()["id"]

    _model_options_cache[codex_sid] = _CODEX_CATALOG
    ok_evt = await client.post(
        f"/v1/sessions/{codex_sid}/events",
        json={
            "type": "external_reasoning_effort_change",
            "data": {"reasoning_effort": "persistent"},
        },
    )
    assert ok_evt.status_code in (200, 202), ok_evt.text
    snap = (await client.get(f"/v1/sessions/{codex_sid}")).json()
    assert snap["reasoning_effort"] == "persistent"

    # Switching cached/model to gpt-6.2-astra blocks external persistent.
    switched = await client.patch(
        f"/v1/sessions/{codex_sid}",
        json={"model_override": "gpt-6.2-astra", "silent": True},
    )
    assert switched.status_code == 200, switched.text
    bad_evt = await client.post(
        f"/v1/sessions/{codex_sid}/events",
        json={
            "type": "external_reasoning_effort_change",
            "data": {"reasoning_effort": "persistent"},
        },
    )
    assert bad_evt.status_code == 400, bad_evt.text

    # Cache miss (no live cache, no host catalog) must fail closed for external persistent.
    _model_options_cache.pop(codex_sid, None)
    app.state.conversation_store.update_conversation(codex_sid, reported_model="gpt-6.3-astra")
    app.state.host_model_catalog_cache_store = None
    miss_evt = await client.post(
        f"/v1/sessions/{codex_sid}/events",
        json={
            "type": "external_reasoning_effort_change",
            "data": {"reasoning_effort": "persistent"},
        },
    )
    assert miss_evt.status_code == 400, miss_evt.text


def test_codex_native_executor_and_runner_preserve_persistent(tmp_path: Path) -> None:
    """Executor overrides keep ``persistent`` on codex-native while SDK stays closed."""
    from omnigent.inner.codex_native_executor import _model_effort_overrides
    from omnigent.util.reasoning_effort import CODEX_NATIVE_EFFORTS, validate_effort

    cfg = ExecutorConfig(
        model="gpt-6.3-astra",
        extra={"reasoning_effort": "persistent"},
    )
    assert _model_effort_overrides(cfg) == {"model": "gpt-6.3-astra", "effort": "persistent"}

    # SDK executor ladder does not admit persistent.
    with pytest.raises(ValueError):
        validate_effort("persistent", "codex", CODEX_NATIVE_EFFORTS)
