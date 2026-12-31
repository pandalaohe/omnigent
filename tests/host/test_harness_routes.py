import hashlib
import json
import sys
from pathlib import Path

import pytest


def test_route_discovery_keeps_no_credential_bearing_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.usage.routes import read_harness_routes

    (tmp_path / "config.toml").write_text(
        'model_provider = "relay"\n'
        'openai_base_url = "https://test-login@private-sentinel.example.test/a"\n'
        "[model_providers.relay]\n"
        'base_url = "https://relay.example.test/path-sentinel/v1?key=query-sentinel"\n'
        'experimental_bearer_token = "bearer-sentinel"\n'
    )
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "http://user-sentinel@localhost:8080/v1",
                    "ANTHROPIC_AUTH_TOKEN": "env-sentinel",
                },
            }
        )
    )
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    codex = read_harness_routes("codex", tmp_path)
    claude = read_harness_routes("claude", tmp_path)
    assert codex.default_provider == "relay"
    assert not codex.official
    assert codex.providers == {
        "relay": "ep-"
        + hashlib.sha256(b"https://relay.example.test/path-sentinel/v1").hexdigest()[:12],
        "openai": "ep-"
        + hashlib.sha256(b"https://private-sentinel.example.test/a").hexdigest()[:12],
    }
    assert claude.providers == {
        "default": "ep-" + hashlib.sha256(b"http://localhost:8080/v1").hexdigest()[:12],
    }
    assert claude.hints == {claude.providers["default"]: "本机:8080"}
    assert codex.hints == {}
    assert "sentinel" not in repr((codex, claude))


def test_codex_host_route_uses_configured_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.usage.routes import endpoint_id, read_host_routes

    configured_home = tmp_path / "configured"
    configured_home.mkdir()
    (configured_home / "config.toml").write_text(
        'model_provider = "relay"\n'
        "[model_providers.relay]\n"
        'base_url = "https://configured.example.test/v1"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ambient"))
    monkeypatch.setattr(
        "omnigent.host.agent_settings.resolved_root",
        lambda family: str(configured_home) if family == "codex" else None,
    )

    routes = read_host_routes({"codex": True})

    assert routes["codex"].providers == {
        "relay": endpoint_id("https://configured.example.test/v1")
    }


@pytest.mark.parametrize("result_host", ["fixture-host", "different-host"])
def test_codex_host_advertises_only_the_verified_default_model_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result_host: str
) -> None:
    from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
    from omnigent.server.session_choice import provider_route
    from omnigent.usage.routes import endpoint_id, read_host_routes

    source_home = tmp_path / "source"
    source_home.mkdir()
    model = "cxrouter/demo"
    url = "http://127.0.0.1:15731/codex/omnigent"
    endpoint = endpoint_id(url)
    assert endpoint is not None
    (source_home / "config.toml").write_text(
        f'model = "{model}"\nopenai_base_url = "{url}"\n', encoding="utf-8"
    )
    route_home = tmp_path / ".cxrouter"
    route_home.mkdir()
    (route_home / "routes.toml").write_text("port = 15731\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env", lambda: source_home
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    executable = tmp_path / "collab"
    executable.write_text(
        f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
if args[:3] == ["router", "cx", "catalog"]:
    assert "--refresh" not in args
    result = {{
        "schema": "collab.cx-model-catalog/1",
        "launch_scope": {{"host": "fixture-host", "zone": "omnigent", "harness": "codex-native"}},
        "models": [],
    }}
else:
    assert args == ["router", "cx", "transport", "--host", "fixture-host",
                    "--zone", "omnigent", "--model", {model!r}, "--json"]
    result = {{
        "schema": "collab.cx-transport/1",
        "host": {result_host!r},
        "zone": "omnigent",
        "harness": "codex-native",
        "model": {model!r},
        "endpoint_id": {endpoint!r},
    }}
print(json.dumps({{"ok": True, "result": result}}))
""",
        encoding="utf-8",
    )
    executable.chmod(0o700)

    hello = decode_host_frame(
        encode_host_frame(
            HostHelloFrame(
                "0.1.0", 1, "fixture-host", routes=read_host_routes({"codex-native": True})
            )
        )
    )
    assert isinstance(hello, HostHelloFrame)
    expected = endpoint if result_host == "fixture-host" else "cxrouter"
    for harness, selection, route in (
        ("codex-native", model, expected),
        ("codex-native", "cxrouter/other", "cxrouter"),
        ("codex", model, "cxrouter"),
    ):
        key = provider_route(
            "host", "agent", selection, product="codex", harness=harness, host_routes=hello.routes
        )
        assert json.loads(key) == ["host", "agent", route]
        from omnigent.server.session_choice_runtime import _quota_route_query_params

        params = _quota_route_query_params(
            host="host",
            agent_id="agent",
            product="codex",
            model=selection,
            harness=harness,
            pool="fixture-pool",
            raw_pool=None,
            route=key,
            groups={},
            host_routes=hello.routes,
        )
        assert params["endpoint"] == (endpoint if route == endpoint else None)
        assert params["require_exact_endpoint_for_clear"] is (route == endpoint)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "0.0.0.0", "[::1]", "[::]"])
def test_loopback_and_bind_addresses_share_the_route(host: str) -> None:
    from omnigent.usage.routes import endpoint_hint, endpoint_id

    url = f"http://{host}:8080/v1/"
    assert endpoint_id(url) == "ep-" + hashlib.sha256(b"http://localhost:8080/v1").hexdigest()[:12]
    assert endpoint_hint(url) == "本机:8080"


@pytest.mark.parametrize("harness,covered", [("codex-native", True), ("codex", False)])
def test_passive_recovery_checks_the_session_harness(harness, covered, monkeypatch):
    from types import SimpleNamespace

    from omnigent.server.session_choice_runtime import (
        _recovery_clear_evidence,
        _session_route_scope,
    )
    from omnigent.usage.routes import HarnessRoutes

    endpoint = "ep-0123456789ab"
    model = "openai/demo"
    routes = HarnessRoutes(
        "openai",
        {"openai": endpoint},
        hints={endpoint: "本机:15731"},
        model_endpoints={model: endpoint},
    )
    connection = SimpleNamespace(hello=SimpleNamespace(routes={"codex": routes}))
    session = SimpleNamespace(agent_id="agent", harness_override=harness)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda session, **_: session.harness_override,
    )
    scope = _session_route_scope(
        SimpleNamespace(state=SimpleNamespace()),
        "owner",
        session,
        SimpleNamespace(host="host", model=model, product="codex"),
        {},
        connection,
    )
    assert scope.harnesses["agent"] == harness
    for current in (model, "openai/peer"):
        ok, _ = _recovery_clear_evidence(
            SimpleNamespace(hosts={}, presets=[]),
            scope,
            json.dumps(["host", "agent", endpoint]),
            agent_id="agent",
            model=current,
            pool="pool",
            recoverable=None,
            product="codex",
            harness=scope.harnesses["agent"],
        )
        assert ok is (covered and current == model)


def test_provider_route_resolves_model_prefix_and_config_default() -> None:
    from omnigent.server.session_choice import provider_route
    from omnigent.usage.routes import HarnessRoutes

    routes = {
        "codex": HarnessRoutes(default_provider="relay", providers={"relay": "ep-0123456789ab"})
    }
    for model in ("relay/gpt-5", "gpt-5", None):
        assert json.loads(
            provider_route("host", "agent", model, product="codex", host_routes=routes)
        ) == [
            "host",
            "agent",
            "ep-0123456789ab",
        ]


def test_custom_antigravity_acp_capability_resolves_launcher_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.host.frames import CAP_AGY_ACP_PERMISSIONS_PREFIX
    from omnigent.server.session_choice import provider_route
    from omnigent.usage.routes import HarnessRoutes, read_host_routes

    monkeypatch.setattr("omnigent.usage.ag_router.host_members", lambda: (0, {}))
    host_routes = read_host_routes({"ag-acp": True})
    assert host_routes == {"antigravity": HarnessRoutes(launcher=True)}
    caps = (f"{CAP_AGY_ACP_PERMISSIONS_PREFIX}acp:custom-ag",)
    assert json.loads(
        provider_route(
            "host",
            "agent",
            None,
            product="custom-ag",
            host_routes=host_routes,
            harness="acp:custom-ag",
            host_capabilities=caps,
        )
    ) == ["host", "agent", "launcher"]
