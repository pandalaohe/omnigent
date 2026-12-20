"""Host catalogs preserve session scope without depending on a runner."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from omnigent.host.frames import HostSkillsFrame
from omnigent.host.skills import (
    INCOMPLETE_CATALOG_TTL_SECONDS,
    SKILLS_CACHE_TTL_SECONDS,
    HostSkillDiscovery,
)
from omnigent.memory_availability import MEMORY_HEADER, without_memory_tools
from omnigent.spec import load
from omnigent.spec.skill_sources import resolve_session_skill_registry, resolve_session_skills


def _skill(name: str, *, hidden: bool = False) -> str:
    return (
        f"---\nname: {name}\ndescription: {name} description\n"
        f"user-invocable: {str(not hidden).lower()}\n---\nPrivate instructions\n"
    )


def _bundle(files: dict[str, str], **config: object) -> bytes:
    """A gzipped agent bundle; it leaves out the framework ``workflow`` skill unless asked."""
    config = {
        "spec_version": 1,
        "name": "test-agent",
        "llm": {"model": "test", "connection": {"api_key": "test-key"}},
        "executor": {"config": {"harness": "claude-sdk"}},
        "tool_groups": {"journal": False},
        **config,
    }
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, text in {"config.yaml": yaml.safe_dump(config), **files}.items():
            content = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return output.getvalue()


def _response(bundle: bytes, version: str = "1") -> httpx.Response:
    return httpx.Response(
        200,
        content=bundle,
        headers={
            "X-Agent-Id": "agent",
            "X-Agent-Version": version,
            "X-Agent-Session-Scoped": "true",
        },
        request=httpx.Request("GET", "http://server/bundle"),
    )


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.mark.parametrize(
    "skill_filter,expected",
    [("all", ["bundled", "local"]), ("none", ["bundled"]), (["local"], ["bundled", "local"])],
)
def test_session_catalog_matches_invocation_scope(
    tmp_path: Path, skill_filter: object, expected: list[str]
) -> None:
    for name in ("bundled", "hidden", "local"):
        directory = tmp_path / ".claude" / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(_skill(name))
    bundle = _bundle(
        {
            "skills/bundled/SKILL.md": _skill("bundled"),
            "skills/hidden/SKILL.md": _skill("hidden", hidden=True),
        },
        skills=skill_filter,
    )
    fetch = Mock(return_value=_response(bundle))
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    catalog = discovery.discover(frame, tmp_path)
    assert [s["name"] for s in catalog] == expected
    assert all(set(s) == {"name", "description"} for s in catalog)

    runner_bundle = tmp_path / "runner-bundle"
    spec = load(bundle, dest=runner_bundle, expand_env=False)
    # The response carries no memory header, so the host has memory off; so does the runner.
    resolved = resolve_session_skills(
        without_memory_tools(spec), (tmp_path, runner_bundle), runner_bundle
    )
    assert catalog == [{"name": s.name, "description": s.description} for s in resolved]
    assert resolved[0].skill_dir == runner_bundle / "skills" / "bundled"


@pytest.mark.parametrize(("harness", "prefix"), [("pi-native", "skill:"), ("pi", "")])
def test_pi_slash_menu_catalog_lists_project_and_user_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, prefix: str
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    workspace = tmp_path / "workspace"
    agent_dir = home / ".pi" / "agent"
    for root, name in (
        (workspace / ".pi" / "skills", "project"),
        (agent_dir / "skills", "personal"),
        (workspace / ".claude" / "skills", "claude-only"),
    ):
        skill_dir = root / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(_skill(name))
    (agent_dir / "trust.json").write_text(json.dumps({str(workspace): True}))
    (workspace / ".pi" / "skills" / "project" / "SKILL.md").write_text(_skill("project-label"))
    bundle = _bundle({}, executor={"config": {"harness": harness}})
    discovery = HostSkillDiscovery(lambda _: _response(bundle))
    frame = HostSkillsFrame("request", "session", str(workspace), "session", "agent", "1")

    expected = [
        {"name": f"{prefix}project-label", "description": "project-label description"},
        {"name": f"{prefix}personal", "description": "personal description"},
    ]
    assert discovery.discover(frame, workspace) == expected
    assert (
        discovery.discover(replace(frame, harness=harness, session_id=None), workspace) == expected
    )


def test_session_catalog_ends_with_the_framework_workflow_skills(tmp_path: Path) -> None:
    """Agents with the journal tools get ``/workflow`` and ``/save-workflow``; their own wins."""
    plain = _bundle({"skills/bundled/SKILL.md": _skill("bundled")}, tool_groups={})
    own = _bundle({"skills/workflow/SKILL.md": _skill("workflow")}, tool_groups={})
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    discovery = HostSkillDiscovery(lambda _: _response(plain))
    spec = load(plain, dest=tmp_path / "runner-bundle", expand_env=False)
    custom = HostSkillDiscovery(lambda _: _response(own))
    for enabled in (False, True, False):
        current = replace(frame, workflows_enabled=enabled)
        catalog = discovery.discover(current, tmp_path)
        expected = ["bundled", "save-workflow", "workflow"] if enabled else ["bundled"]
        assert [skill["name"] for skill in catalog] == expected
        if enabled:
            assert catalog[1]["description"].startswith(
                "Design, revise, or save a reusable workflow"
            )
            assert catalog[2]["description"].startswith("Run a multi-step workflow")
        resolved = resolve_session_skills(
            without_memory_tools(spec),
            (tmp_path,),
            tmp_path / "runner-bundle",
            workflows_enabled=enabled,
        )
        assert catalog == [{"name": s.name, "description": s.description} for s in resolved]
        overridden = custom.discover(current, tmp_path)
        assert {"name": "workflow", "description": "workflow description"} in overridden
        assert [skill["name"] for skill in overridden].count("workflow") == 1


@pytest.mark.parametrize("memory_header", [None, "0", "1"])
def test_session_catalog_offers_the_memory_skill_only_when_the_server_has_memory(
    tmp_path: Path, memory_header: str | None
) -> None:
    """The session's memory group follows the bundle response's memory header, as in the runner."""
    bundle = _bundle(
        {"skills/bundled/SKILL.md": _skill("bundled")}, tool_groups={"journal": False}
    )
    response = _response(bundle)
    if memory_header is not None:
        response.headers[MEMORY_HEADER] = memory_header
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")

    catalog = HostSkillDiscovery(lambda _: response).discover(frame, tmp_path)

    expected = ["bundled", "import-memory"] if memory_header == "1" else ["bundled"]
    assert [skill["name"] for skill in catalog] == expected


@pytest.mark.parametrize("remove_link", [True, False], ids=["removed", "permission-denied"])
def test_session_catalog_handles_host_skill_symlink_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    remove_link: bool,
) -> None:
    skills_dir = Path.home() / ".codex" / "skills"
    local = skills_dir / "local"
    local.mkdir(parents=True)
    (local / "SKILL.md").write_text(_skill("local"))
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "SKILL.md").write_text(_skill("changing"))
    changing = skills_dir / "changing"
    changing.symlink_to(installed, target_is_directory=True)
    readlink = os.readlink

    def readlink_during_update(path: str, *, dir_fd: int | None = None) -> str:
        if path == str(changing):
            if not remove_link:
                raise PermissionError("synthetic access denial")
            # The provider already read SKILL.md; resolve has just seen a symlink.
            changing.unlink()
        return readlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "readlink", readlink_during_update)
    bundle = _bundle(
        {"skills/bundled/SKILL.md": _skill("bundled")},
        executor={"config": {"harness": "codex-native"}},
    )
    discovery = HostSkillDiscovery(lambda _: _response(bundle))
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    if not remove_link:
        with pytest.raises(PermissionError, match="synthetic access denial"):
            discovery.discover(frame, tmp_path)
        return

    assert discovery.discover(frame, tmp_path) == [
        {"name": "bundled", "description": "bundled description"},
        {"name": "local", "description": "local description"},
    ]
    assert "Skipping host skill whose directory disappeared during discovery" in caplog.text
    assert str(changing) not in caplog.text


def test_codex_session_catalog_and_registry_deduplicate_skill_directory_aliases(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    skills_dir = Path.home() / ".codex" / "skills"
    project = workspace / ".agents" / "skills" / "project"
    for directory in (project, skills_dir / "local"):
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(_skill(directory.name))
    (skills_dir / "alias").symlink_to(project, target_is_directory=True)
    (skills_dir / "broken").symlink_to(skills_dir / "missing", target_is_directory=True)
    loop = skills_dir / "loop"
    loop.symlink_to(loop, target_is_directory=True)

    bundle = _bundle(
        {"skills/bundled/SKILL.md": _skill("bundled")},
        executor={"config": {"harness": "codex-native"}},
        # The framework space skill appears only in the registry.
        tool_groups={"journal": False, "spaces": False},
    )
    frame = HostSkillsFrame("request", "session", str(workspace), "session", "agent", "1")
    catalog = HostSkillDiscovery(lambda _: _response(bundle)).discover(frame, workspace)
    assert catalog == [
        {"name": "bundled", "description": "bundled description"},
        {"name": "project", "description": "project description"},
        {"name": "local", "description": "local description"},
    ]

    bundle_dir = tmp_path / "runner-bundle"
    spec = without_memory_tools(load(bundle, dest=bundle_dir, expand_env=False))
    registry = resolve_session_skill_registry(spec, (workspace, bundle_dir), bundle_dir)
    assert catalog == [
        {"name": skill.name, "description": skill.description} for skill in registry
    ]


def test_nested_subagent_uses_directory_name_and_own_filter(tmp_path: Path) -> None:
    child_config = yaml.safe_dump(
        {
            "spec_version": 1,
            "name": "display-name",
            "llm": {"model": "test", "connection": {"api_key": "test"}},
            "skills": "none",
            "executor": {"config": {"harness": "claude-sdk"}},
            "tool_groups": {"journal": False},
        }
    )
    bundle = _bundle(
        {
            "skills/parent/SKILL.md": _skill("parent"),
            "agents/level/config.yaml": child_config.replace("display-name", "middle"),
            "agents/level/agents/child-dir/config.yaml": child_config,
            "agents/level/agents/child-dir/skills/child/SKILL.md": _skill("child"),
        }
    )
    discovery = HostSkillDiscovery(lambda _: _response(bundle))
    frame = HostSkillsFrame(
        "request", "session", str(tmp_path), "session", "agent", "1", "display-name"
    )
    assert discovery.discover(frame, tmp_path) == [
        {"name": "child", "description": "child description"}
    ]


@pytest.mark.parametrize(
    "harness,variable,subdir",
    [
        ("claude-native", "CLAUDE_CONFIG_DIR", "skills"),
        ("codex-native", "CODEX_HOME", "skills"),
    ],
)
def test_host_and_runner_discover_the_same_custom_config_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    variable: str,
    subdir: str,
) -> None:
    from omnigent.host.connect import _build_runner_env

    config_dir = tmp_path / "custom-config"
    directory = config_dir / subdir / "custom"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("custom"))
    monkeypatch.setenv(variable, str(config_dir))
    expected_names = {"custom"}
    tiers = [(".agents", "portable")]
    if harness == "claude-native":
        tiers.append((".claude", "native"))
    for tier, name in tiers:
        skill = tmp_path / tier / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(_skill(name))
        expected_names.add(name)
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", harness, str(tmp_path))
    host_catalog = discovery.discover(frame, tmp_path)
    env = _build_runner_env(
        {variable: str(config_dir)},
        server_url="http://server",
        runner_id="runner",
        binding_token="token",
        workspace=str(tmp_path),
        parent_pid=1,
    )
    assert env[variable] == str(config_dir)
    monkeypatch.setenv(variable, env[variable])
    bundle = _bundle({}, executor={"config": {"harness": harness}})
    spec = load(bundle, dest=tmp_path / "runner-bundle", expand_env=False)
    resolved = resolve_session_skills(without_memory_tools(spec), (tmp_path,), None)
    assert host_catalog == [{"name": s.name, "description": s.description} for s in resolved]
    assert {s["name"] for s in host_catalog} == expected_names


def test_directory_cache_separates_agent_filters(tmp_path: Path) -> None:
    directory = tmp_path / ".claude" / "skills" / "local"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("local"))
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "claude-sdk", str(tmp_path))
    assert discovery.discover(frame, tmp_path)
    assert discovery.discover(replace(frame, skills_filter="none"), tmp_path) == []
    assert discovery.discover(replace(frame, skills_filter=["local"]), tmp_path)


def test_host_cache_expires_and_keys_by_directory_and_agent_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr("omnigent.host.skills.time", SimpleNamespace(monotonic=lambda: now[0]))
    fetch = Mock(side_effect=lambda frame: _response(_bundle({}), frame.agent_version))
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    assert discovery.discover(frame, tmp_path) == []
    discovery.discover(frame, tmp_path)
    assert fetch.call_count == 1
    directory = tmp_path / ".claude/skills/new"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("new"))
    assert discovery.discover(frame, tmp_path) == []
    now[0] = 61
    assert discovery.discover(frame, tmp_path)[0]["name"] == "new"
    discovery.discover(replace(frame, agent_version="2"), tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    discovery.discover(frame, other)
    assert fetch.call_count == 4


def test_failed_or_changed_bundle_is_not_cached(tmp_path: Path) -> None:
    fetch = Mock(
        side_effect=[
            httpx.ReadTimeout("unavailable"),
            _response(_bundle({}), "2"),
            _response(_bundle({})),
        ]
    )
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    with pytest.raises(httpx.ReadTimeout):
        discovery.discover(frame, tmp_path)
    with pytest.raises(ValueError, match="agent changed"):
        discovery.discover(frame, tmp_path)
    assert discovery.discover(frame, tmp_path) == []
    assert fetch.call_count == 3


def test_directory_catalog_never_downloads_a_session_bundle(tmp_path: Path) -> None:
    directory = tmp_path / ".claude/skills/local"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("local"))
    fetch = Mock()
    discovery = HostSkillDiscovery(fetch)
    assert discovery.discover(
        HostSkillsFrame("request", "claude-native", str(tmp_path)), tmp_path
    ) == [{"name": "local", "description": "local description"}]
    fetch.assert_not_called()


async def test_slow_skill_scan_serves_cache_and_refreshes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from omnigent.host import skills as module

    monkeypatch.setattr(module, "SKILLS_DISCOVERY_WAIT_SECONDS", 0.01)
    release = threading.Event()
    entered = threading.Event()
    calls = 0

    def scan(*_: object) -> list[object]:
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(module, "resolve_harness_skills", scan)
    discovery = HostSkillDiscovery(lambda _: pytest.fail("no bundle"))
    frame = HostSkillsFrame("r", "codex", str(tmp_path), allow_pending=True)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(discovery.discover_cached(frame, tmp_path), 0.5)
        assert await asyncio.to_thread(entered.wait, 1)
        with pytest.raises(TimeoutError):
            await discovery.discover_cached(frame, tmp_path)
        assert calls == 1
        tasks = list(discovery._inflight.values())
        release.set()
        await asyncio.gather(*tasks)
        assert await discovery.discover_cached(frame, tmp_path) == []
        assert calls == 1
    finally:
        release.set()
        await discovery.shutdown()


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("allow_pending", [False, True])
async def test_expired_skills_respect_pending_mode_during_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool, allow_pending: bool
) -> None:
    import asyncio
    import threading

    from omnigent.host import skills as module

    now = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(module, "SKILLS_DISCOVERY_WAIT_SECONDS", 0.01)
    release = threading.Event()
    entered = threading.Event()
    calls = 0
    old = _response(_bundle({"skills/old/SKILL.md": _skill("old")}, skills="none"))
    new = _response(_bundle({"skills/new/SKILL.md": _skill("new")}, skills="none"))

    def fetch(_: HostSkillsFrame) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return old
        entered.set()
        assert release.wait(5)
        if failed:
            raise httpx.ReadTimeout("slow bundle")
        return new

    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame(
        "r", "session", str(tmp_path), "session", "agent", "1", allow_pending=allow_pending
    )
    try:
        expected = [{"name": "old", "description": "old description"}]
        assert discovery.discover(frame, tmp_path) == expected
        now[0] = 61
        if not allow_pending:
            waiter = asyncio.create_task(discovery.discover_cached(frame, tmp_path))
            assert await asyncio.to_thread(entered.wait, 1)
            assert not waiter.done()
            assert (
                await discovery.discover_cached(replace(frame, allow_pending=True), tmp_path)
                == expected
            )
            assert calls == 2
            release.set()
            if failed:
                with pytest.raises(httpx.ReadTimeout, match="slow bundle"):
                    await waiter
            else:
                assert await waiter == [{"name": "new", "description": "new description"}]
            return
        assert await asyncio.wait_for(discovery.discover_cached(frame, tmp_path), 0.5) == expected
        assert await discovery.discover_cached(frame, tmp_path) == expected
        assert await asyncio.to_thread(entered.wait, 1)
        assert calls == 2
        # A changed agent version must never inherit the old bundle's skills.
        with pytest.raises(TimeoutError):
            await discovery.discover_cached(replace(frame, agent_version="2"), tmp_path)
        tasks = list(discovery._inflight.values())
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        result = await discovery.discover_cached(frame, tmp_path)
        assert result == (
            expected if failed else [{"name": "new", "description": "new description"}]
        )
    finally:
        release.set()
        await discovery.shutdown()


def test_incomplete_codex_catalog_reports_warnings_and_is_cached_only_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr("omnigent.host.skills.time", SimpleNamespace(monotonic=lambda: now[0]))
    codex_home = tmp_path / "home" / ".codex"
    for directory in (codex_home / "skills" / "local", codex_home / "skills" / "later"):
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(_skill(directory.name))
    plugin = codex_home / "plugins" / "cache" / "market" / "toolkit" / "1.0.0"
    (plugin / ".codex-plugin").mkdir(parents=True)
    (plugin / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "toolkit"}))
    (plugin / "skills" / "review").mkdir(parents=True)
    (plugin / "skills" / "review" / "SKILL.md").write_text(_skill("review"))
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: "/test/codex")
    cli = Mock(side_effect=subprocess.CalledProcessError(1, "codex", stderr="Error: broken"))
    monkeypatch.setattr("omnigent.spec.codex_plugin_skills.subprocess.run", cli)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.skill_discovery.loaded_codex_skills",
        Mock(side_effect=RuntimeError("Codex skills/list connection failed")),
    )
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(tmp_path))

    def names(warnings: list[str]) -> list[str]:
        return [skill["name"] for skill in discovery.discover(frame, tmp_path, warnings=warnings)]

    # Standalone skills survive both failed plugin sources, and the catalog says why.
    warning = (
        "Codex plugin skills unavailable: `codex plugin list` exited 1 and "
        "`codex app-server` could not list skills; see the host log for details."
    )
    assert names(warnings := []) == ["later", "local"]
    assert warnings == [warning]

    # Within its short TTL the incomplete catalog is served from the cache, warning included.
    cli.side_effect = None
    cli.return_value = subprocess.CompletedProcess(
        [],
        0,
        stdout=json.dumps(
            {
                "installed": [
                    {
                        "marketplaceName": "market",
                        "name": "toolkit",
                        "version": "1.0.0",
                        "enabled": True,
                    }
                ]
            }
        ),
    )
    assert names(warnings := []) == ["later", "local"]
    assert warnings == [warning]
    assert cli.call_count == 1

    # Once that expires a retry rescans, and the complete catalog is cached for the full TTL.
    now[0] = INCOMPLETE_CATALOG_TTL_SECONDS + 1
    assert names(warnings := []) == ["later", "local", "toolkit:review"]
    assert warnings == []
    cli.side_effect = OSError("gone")
    now[0] += SKILLS_CACHE_TTL_SECONDS - 1
    assert names(warnings := []) == ["later", "local", "toolkit:review"]
    assert warnings == []
    assert cli.call_count == 2
