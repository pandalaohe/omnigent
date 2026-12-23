"""Real relay registry, with the CLI catalog and inventory isolated."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.harnesses.codex_native import skill_discovery
from omnigent.runner.tool_dispatch import session_skill_registry
from omnigent.spec import codex_plugin_skills
from omnigent.spec.types import AgentSpec, ExecutorSpec


@pytest.mark.parametrize("answer", ["loaded", "unavailable", "empty", "partial"])
def test_relay_uses_effective_plugin_skills_before_slow_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: "codex")
    root = home / "plugins/cache/store/tools/1"
    (root / ".codex-plugin").mkdir(parents=True)
    (root / ".codex-plugin/plugin.json").write_text(json.dumps({"name": "tools"}))
    skill = root / "skills/review/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: review\ndescription: Check changes\n---\nReview them.")
    inventory = Mock(
        return_value=[
            {"marketplaceName": "store", "name": "tools", "version": "1", "enabled": True}
        ]
    )
    monkeypatch.setattr(codex_plugin_skills, "_inventory_plugins", inventory)

    def loaded(cli, source, cwd, *, errors):
        assert (cli, source, cwd) == ("codex", home, tmp_path)
        if answer == "unavailable":
            raise TimeoutError
        if answer == "empty":
            return []
        if answer == "partial":
            errors.append("incomplete")
        return [{"enabled": True, "name": "tools:review", "path": str(skill)}]

    query = Mock(side_effect=loaded)
    monkeypatch.setattr(skill_discovery, "loaded_codex_skills", query)
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )
    registry = session_skill_registry(spec, "codex-native", tmp_path, None)
    assert [s.name for s in registry if s.name.startswith("tools:")] == ["tools:review"]
    assert query.call_count == 1
    assert inventory.call_count == (0 if answer == "loaded" else 1)


async def test_skill_probe_leaves_no_stderr_pipe_for_inherited_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server

    async def spawn(*args, **kwargs):
        # Descendants can retain stderr beyond the lifetime of the query loop.
        assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
        raise OSError("test spawn")

    monkeypatch.setattr(app_server, "acquire_codex_native_process_owner_lock", lambda: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError, match="test spawn"):
        await skill_discovery._loaded_skills("codex", tmp_path, tmp_path, None)
