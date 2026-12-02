"""Agent discovery distinguishes catalog membership from host readiness."""

import json

import httpx
import pytest

from omnigent.runner.tool_dispatch import execute_tool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "report", [None, {}, {"codex-native": True, "jcode": False}, {"codex-native": True}]
)
async def test_agent_list_inherits_host_and_reports_availability(report: dict | None) -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/agents":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "ag_jcode", "name": "jcode", "harness": "jcode"},
                        {"id": "ag_codex", "name": "codex", "harness": "codex-native"},
                    ]
                },
            )
        if path == "/v1/sessions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/sessions/child":
            return httpx.Response(200, json={"parent_session_id": "parent", "host_id": None})
        if path == "/v1/sessions/parent":
            return httpx.Response(200, json={"host_id": "host_test"})
        if path == "/v1/hosts/host_test":
            return httpx.Response(200, json={"configured_harnesses": report})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="child",
            )
        )
    jcode, codex = result["builtins"]
    assert jcode["available_on_host"] is (False if report else None)
    assert jcode["unavailable_reason"] == ("unconfigured" if report else None)
    assert codex["available_on_host"] is (True if report else None)


@pytest.fixture(autouse=True)
def isolate_runner_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

    monkeypatch.delenv(RUNNER_SLICE_KEY_ENV_VAR, raising=False)


@pytest.mark.asyncio
async def test_runner_identity_skips_session_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR
    from omnigent.runner.tool_dispatch import _agent_list_host_readiness

    monkeypatch.setenv(RUNNER_SLICE_KEY_ENV_VAR, "host_test")
    paths = []

    async def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"configured_harnesses": {"jcode": False}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        assert await _agent_list_host_readiness(client, "nested-child") == {"jcode": False}
    assert paths == ["/v1/hosts/host_test"]


@pytest.mark.asyncio
async def test_legacy_walk_has_depth_limit() -> None:
    from omnigent.runner.tool_dispatch import (
        _AGENT_READINESS_MAX_DEPTH,
        _agent_list_host_readiness,
    )

    paths = []

    async def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"parent_session_id": str(len(paths))})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        assert await _agent_list_host_readiness(client, "0") is None
    assert len(paths) == _AGENT_READINESS_MAX_DEPTH


@pytest.mark.asyncio
async def test_readiness_has_total_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from omnigent.runner import tool_dispatch

    monkeypatch.setattr(tool_dispatch, "_AGENT_READINESS_TIMEOUT_S", 0.01)
    cancelled = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        assert await tool_dispatch._agent_list_host_readiness(client, "child") is None
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_discovery_reads_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

    monkeypatch.setenv(RUNNER_SLICE_KEY_ENV_VAR, "host_test")
    arrived: set[str] = set()
    all_arrived = asyncio.Event()
    timeouts: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        arrived.add(request.url.path)
        if len(arrived) == 3:
            all_arrived.set()
        try:
            await asyncio.wait_for(all_arrived.wait(), timeout=1.0)
        except TimeoutError:
            timeouts.append(request.url.path)
            raise
        if request.url.path == "/v1/hosts/host_test":
            return httpx.Response(200, json={"configured_harnesses": {"jcode": False}})
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        await execute_tool(
            tool_name="sys_agent_list",
            arguments="{}",
            server_client=client,
            conversation_id="child",
        )
    assert not timeouts
    assert arrived == {
        "/v1/agents",
        "/v1/sessions",
        "/v1/hosts/host_test",
        "/v1/sessions/child/agent-quota",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_status", [200, 500])
async def test_discovery_quota_failure_is_advisory(quota_status):
    def handle(request):
        path = request.url.path
        if path == "/v1/agents":
            return httpx.Response(
                200, json={"data": [{"id": "agent", "name": "Codex", "harness": "codex-native"}]}
            )
        if path.endswith("/agent-quota"):
            return httpx.Response(
                quota_status,
                json={
                    "session_choice": {"enabled": True, "work_types": ["work"]},
                    "usage_issues": [
                        {
                            "account": "gateway",
                            "level": "notice",
                            "what": "unpriced",
                            "last_at": 100,
                        }
                    ],
                    "agents": {
                        "codex": {
                            "state": "low",
                            "pace_pct": 10,
                            "deciding_window": "7d",
                            "windows": [],
                        }
                    },
                },
            )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="child",
            )
        )
    quota = result["builtins"][0]["quota"]
    assert (quota["state"] if quota else None) == ("low" if quota_status == 200 else None)
    if quota_status == 200:
        assert result["session_choice"] == {"enabled": True, "work_types": ["work"]}
        assert result["usage_issues"] == [
            {"account": "gateway", "level": "notice", "what": "unpriced", "last_at": 100}
        ]
    else:
        assert "usage_issues" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_report", "stale_report", "empty_report"])
async def test_agent_list_preserves_unknown_quota_reason(reason):
    quota = {
        "state": "unknown",
        "reason": reason,
        "pace_pct": None,
        "deciding_window": None,
        "windows": [],
    }

    def handle(request):
        if request.url.path == "/v1/agents":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "agent",
                            "name": "Antigravity",
                            "harness": "antigravity-native",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/agent-quota"):
            return httpx.Response(200, json={"agents": {"antigravity": quota}})
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="child",
            )
        )
    assert result["builtins"][0]["quota"] == quota


@pytest.mark.asyncio
async def test_agent_list_attaches_ag_acp_and_codex_route_pool_quotas():
    ag_quota = {
        "state": "ok",
        "reason": None,
        "pace_pct": 110.0,
        "deciding_window": "5h",
        "windows": [],
    }
    five_windows = [{"label": f"w{i}", "state": "ok", "pace_pct": 100.0 + i} for i in range(5)]
    pool_a = {
        "state": "low",
        "reason": None,
        "pace_pct": 8.0,
        "deciding_window": "7d",
        "windows": five_windows,
        "routes": ["official"],
    }
    pool_b = {
        "state": "ok",
        "reason": None,
        "pace_pct": 120.0,
        "deciding_window": "7d",
        "windows": [],
        "routes": ["route-b"],
    }

    def handle(request):
        if request.url.path == "/v1/agents":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "ag-native", "name": "AG", "harness": "antigravity-native"},
                        {"id": "ag-acp", "name": "AG ACP", "harness": "ag-acp"},
                        {"id": "acp-ag", "name": "ACP AG", "harness": "acp:ag"},
                        {"id": "acp-custom", "name": "Custom AG", "harness": "acp:custom-ag"},
                        {"id": "acp-other", "name": "Other ACP", "harness": "acp:other"},
                        {"id": "cx-native", "name": "Codex Native", "harness": "codex-native"},
                        {"id": "cx-sdk", "name": "Codex SDK", "harness": "codex"},
                    ]
                },
            )
        if request.url.path.endswith("/agent-quota"):
            return httpx.Response(
                200,
                json={
                    "agents": {"antigravity": ag_quota, "codex": pool_a},
                    "harness_products": {"acp:custom-ag": "antigravity"},
                    "harnesses": {
                        "codex-native": {
                            "state": "ok",
                            "reason": None,
                            "pace_pct": 120.0,
                            "deciding_window": "7d",
                            "windows": five_windows,
                            "pool": "pool-b",
                            "pools": {"pool-a": pool_a, "pool-b": pool_b},
                        },
                        "codex": {
                            "state": "low",
                            "reason": None,
                            "pace_pct": 8.0,
                            "deciding_window": "7d",
                            "windows": [],
                            "pool": "pool-a",
                            "pools": {"pool-a": pool_a, "pool-b": pool_b},
                        },
                    },
                },
            )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="child",
            )
        )
    by_id = {row["agent_id"]: row["quota"] for row in result["builtins"]}
    assert by_id["ag-native"] == ag_quota
    assert by_id["ag-acp"] == ag_quota
    assert by_id["acp-ag"] == ag_quota
    assert by_id["acp-custom"] == ag_quota
    assert by_id["acp-other"] is None
    assert by_id["cx-native"]["pool"] == "pool-b"
    assert by_id["cx-native"]["state"] == "ok"
    assert len(by_id["cx-native"]["windows"]) == 4
    assert by_id["cx-native"]["total_windows"] == 5
    assert len(by_id["cx-native"]["pools"]["pool-a"]["windows"]) == 4
    assert by_id["cx-native"]["pools"]["pool-a"]["total_windows"] == 5
    assert by_id["cx-sdk"]["pool"] == "pool-a"
    assert by_id["cx-sdk"]["state"] == "low"


@pytest.mark.asyncio
async def test_agent_list_projects_paused_status_from_session_choice():
    def handle(request):
        if request.url.path == "/v1/agents":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "ag-paused", "name": "AG Paused", "harness": "antigravity-native"},
                        {"id": "ag-partial", "name": "AG Partial", "harness": "codex-native"},
                        {"id": "ag-open", "name": "AG Open", "harness": "pi"},
                    ]
                },
            )
        if request.url.path.endswith("/agent-quota"):
            return httpx.Response(
                200,
                json={
                    "agents": {},
                    "session_choice": {
                        "enabled": True,
                        "work_types": ["work"],
                        "paused": [{"scope": "rule", "ruleId": "r1"}],
                        "paused_agents": {
                            "ag-paused": {
                                "paused": True,
                                "paused_reason": "Paused (maxRunning is 0)",
                            },
                            "ag-partial": {
                                "paused_models": ["m-bad"],
                                "paused_reason": "Paused (maxRunning is 0)",
                            },
                        },
                    },
                },
            )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="child",
            )
        )
    by_id = {row["agent_id"]: row for row in result["builtins"]}
    assert by_id["ag-paused"]["paused"] is True
    assert by_id["ag-paused"]["paused_reason"] == "Paused (maxRunning is 0)"
    assert "paused" not in by_id["ag-partial"]
    assert by_id["ag-partial"]["paused_models"] == ["m-bad"]
    assert "paused" not in by_id["ag-open"]
    assert result["session_choice"]["paused"] == [{"scope": "rule", "ruleId": "r1"}]
