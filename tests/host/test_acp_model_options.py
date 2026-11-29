"""The host defaults preview reuses actual ACP advertisements."""

from unittest.mock import AsyncMock

import pytest
import yaml

from omnigent.host.frames import HostModelOptionsFrame
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.onboarding.acp_auth import AcpAgentEntry
from tests.host.test_connect import _make_host_process


@pytest.mark.parametrize("lane", ["url", "command", "static", "agent"])
async def test_declared_sources_share_the_host_frame(tmp_path, monkeypatch, lane):
    from omnigent.models import model_catalog
    from omnigent.models.model_catalog import ModelEntry, ModelListing

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    source = {
        "url": {"url": "http://example.test/v1"},
        "command": {"command": "printf 'model-a\\tModel A\\n'"},
        "static": {"static": ["model-a"]},
        "agent": {"agent": True},
    }[lane]
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "acp": {"agents": [{"name": "Neutral", "command": "neutral-acp-agent"}]},
                "model_sources": {"acp:neutral": source},
            }
        )
    )
    monkeypatch.setattr(
        model_catalog,
        "listing_for_provider",
        lambda *_args, **_kwargs: ModelListing(
            source="openai-compatible",
            verified=True,
            models=(ModelEntry(id="model-a", family="unknown"),),
            note="synthetic listing",
        ),
    )
    probe = AsyncMock(
        return_value={
            "models": [{"id": "model-a"}],
            "permission_options": [{"value": "review", "label": "Review"}],
            "error": None,
        }
    )
    monkeypatch.setattr("omnigent.inner.acp_harness.probe_acp_model_options", probe)
    host = _make_host_process()
    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="listing", harness="acp:neutral")
    )
    assert result.status == "ok", result.error
    assert result.request_id == "listing"
    assert [row["id"] for row in result.models] == ["model-a"]
    assert result.models[0]["source"]["kind"] == "model-source"
    assert result.permission_options == [{"value": "review", "label": "Review"}]
    probe.assert_awaited_once()
    probe.reset_mock()
    cached = await host._handle_model_options(
        HostModelOptionsFrame(request_id="cached", harness="acp:neutral")
    )
    assert cached.permission_options == result.permission_options
    probe.assert_not_awaited()


async def test_prewarm_skips_agent_processes(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "model_sources": {
                    "acp:neutral": {"agent": True},
                    "copilot": {"command": "printf 'model-a\\n'"},
                }
            }
        )
    )
    probe = AsyncMock(side_effect=AssertionError("prewarm started an agent"))
    monkeypatch.setattr("omnigent.inner.acp_harness.probe_acp_model_options", probe)
    assert await _make_host_process()._prewarm_model_sources()
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_host_reads_last_advertised_model_efforts(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    entry = AcpAgentEntry(slug="neutral", name="Neutral", command="neutral-acp-agent")
    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda config=None: [entry])
    executor = AcpExecutor(AcpAgentConfig(command=entry.command), cwd=str(tmp_path))
    host = _make_host_process()
    request = HostModelOptionsFrame(request_id="catalog", harness="acp:neutral")
    assert (await host._handle_model_options(request)).models == []
    executor._note_config_options(
        [
            {"id": "model", "currentValue": "model-a", "options": [{"value": "model-a"}]},
            {
                "id": "budget",
                "type": "select",
                "category": "thought_level",
                "currentValue": "deliberate",
                "options": [{"value": "deliberate"}],
            },
        ]
    )
    result = await host._handle_model_options(request)
    assert result.models[0]["efforts"] == ["deliberate"]
    executor._note_config_options(
        [
            {"id": "model", "currentValue": "model-a", "options": [{"value": "model-a"}]},
        ]
    )
    assert (await host._handle_model_options(request)).models[0]["efforts"] == []


async def test_ag_acp_keeps_last_good_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    probe = AsyncMock(
        side_effect=[
            {
                "models": [
                    {"id": "active", "efforts": ["exact"]},
                    {"id": "another", "efforts": ["low", "high"]},
                ],
                "permission_options": [{"value": "default", "label": "Default"}],
                "error": None,
            },
            {"models": [], "permission_options": [], "error": "agent unavailable"},
        ]
    )
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _: "agy")
    monkeypatch.setattr("omnigent.inner.acp_harness.probe_acp_model_options", probe)
    host = _make_host_process()
    request = HostModelOptionsFrame(request_id="listing", harness="ag-acp")
    result = await host._handle_model_options(request)
    assert result.status == "ok", result.error
    assert [(row["id"], row["efforts"]) for row in result.models] == [
        ("active", ["exact"]),
        ("another", ["low", "high"]),
    ]
    assert [row["value"] for row in result.permission_options] == ["default"]
    forced = await host._handle_model_options(
        HostModelOptionsFrame(request_id="refresh", harness="ag-acp", refresh="force")
    )
    assert forced.status == "failed"
    assert (await host._handle_model_options(request)).models == result.models


async def test_ag_acp_refreshes_cli_fallback_until_protocol_catalog_is_available(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _: "agy")
    unavailable = {"models": [], "permission_options": [], "error": "probe unavailable"}
    protocol = {"models": [{"id": "model-a"}], "permission_options": [], "error": None}
    probe = AsyncMock(side_effect=[unavailable, unavailable, protocol, unavailable])
    monkeypatch.setattr("omnigent.inner.acp_harness.probe_acp_model_options", probe)
    cli = AsyncMock(
        side_effect=[
            [{"id": "model-a", "efforts": ["low", "high"]}],
            [{"id": "model-b", "efforts": ["medium", "xhigh"]}],
        ]
    )
    monkeypatch.setattr("omnigent.inner.acp_harness.probe_agy_startup_models", cli)
    host = _make_host_process()
    request = HostModelOptionsFrame(request_id="listing", harness="ag-acp", refresh="force")
    first = await host._handle_model_options(request)
    assert first.status == "ok"
    assert [(row["id"], row["efforts"], row["source"]["kind"]) for row in first.models] == [
        ("model-a", ["low", "high"], "agy-cli-preview")
    ]
    refreshed = await host._handle_model_options(request)
    assert refreshed.status == "ok"
    assert [row["id"] for row in refreshed.models] == ["model-b"]
    advertised = await host._handle_model_options(request)
    assert advertised.status == "ok"
    assert [row["source"]["label"] for row in advertised.models] == ["Agent"]
    assert (await host._handle_model_options(request)).status == "failed"
    assert cli.await_count == 2


async def test_ag_acp_cli_preview_preserves_concurrent_protocol_catalog(tmp_path, monkeypatch):
    from omnigent.models.model_catalog_store import read_catalog, write_catalog
    from omnigent.models.model_source import ModelSource, _source_catalog

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _: "agy")
    namespace, key, _ = _source_catalog("ag-acp", ModelSource(lane="agent"))
    monkeypatch.setattr(
        "omnigent.inner.acp_harness.probe_acp_model_options",
        AsyncMock(return_value={"models": [], "permission_options": [], "error": "unavailable"}),
    )
    active = [{"id": "protocol-model", "efforts": ["low"]}]

    async def cli(_entry):
        write_catalog(namespace, key, active)
        return [{"id": "cli-model", "efforts": ["high"]}]

    monkeypatch.setattr("omnigent.inner.acp_harness.probe_agy_startup_models", cli)
    result = await _make_host_process()._handle_model_options(
        HostModelOptionsFrame(request_id="refresh", harness="ag-acp", refresh="force")
    )
    assert result.status == "ok"
    assert result.models == active
    assert read_catalog(namespace, key) == active
    preview = read_catalog("ag-acp-cli", key)
    assert preview and preview[0]["id"] == "cli-model"
