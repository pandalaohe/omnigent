"""Inventory reads native mounts and optional publisher records."""

import json
from pathlib import Path
from struct import pack

from omnigent.host.skill_inventory import PublicationSource, scan_skill_inventory
from omnigent.spec.skill_files import _windows_directory_batch


def test_inventory_readers_links_and_publication(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    workspace = repo / "nested"
    workspace.mkdir(parents=True)
    (repo / ".git").touch()
    mount = repo / ".agents/skills"
    mount.mkdir(parents=True)
    generation = repo / ".agents/.generations/skills/7"
    managed = generation / "deployed"
    managed.mkdir(parents=True)
    (managed / "SKILL.md").write_text("---\nname: deployed\nversion: '2.0'\n---\n")
    (mount / "deployed").symlink_to(managed, target_is_directory=True)
    (mount / "retargeted").symlink_to(managed, target_is_directory=True)
    (mount / "missing").symlink_to(tmp_path / "retired", target_is_directory=True)
    outside = tmp_path / "unrelated"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: out-of-scope\nversion: 9\n---\n")
    (mount / "blocked").symlink_to(outside, target_is_directory=True)
    pi_agent = home / ".pi/agent"
    pi_agent.mkdir(parents=True)
    (pi_agent / "settings.json").write_text('{"defaultProjectTrust":"always"}')
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_agent))
    record = {"owned": {name: {"gen": 7, "form": "link"} for name in ("deployed", "retargeted")}}
    manifest = {
        "n": 7,
        "names": {name: {"version": "3.1"} for name in ("deployed", "retargeted")},
    }
    publication = mount / ".published"
    metadata = generation / "generation.json"
    publication.write_text(json.dumps(record))
    metadata.write_text(json.dumps(manifest))
    for root, name in (
        (home / ".claude/skills", "personal"),
        (workspace / ".pi/skills", "current-pi"),
        (repo / ".pi/skills", "other-pi"),
    ):
        skill = root / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    publisher = PublicationSource(
        "Example publisher", ".published", ".generations", "generation.json"
    )

    rows, warnings = scan_skill_inventory(
        {"demo": [str(workspace)]}, home=home, sources=[publisher], trusted_roots=()
    )
    installed = {Path(row.path).name: row for row in rows}
    assert not warnings
    assert set(installed) == {
        "personal",
        "current-pi",
        "deployed",
        "retargeted",
        "missing",
        "blocked",
    }
    deployed = installed["deployed"]
    assert (deployed.source, deployed.generation, deployed.version) == (
        "Example publisher",
        "7",
        "3.1",
    )
    assert deployed.readers == ["antigravity", "codex", "opencode", "pi"]
    assert deployed.project_ids == ["demo"]
    assert deployed.target == str(managed)
    assert installed["current-pi"].readers == ["pi"]
    assert installed["personal"].scope == "user"
    assert installed["retargeted"].source == "Native"
    assert installed["retargeted"].version == "2.0"
    assert installed["missing"].status == "dangling"
    assert installed["blocked"].status == "unreadable"
    assert installed["blocked"].name == "blocked" and installed["blocked"].version is None
    assert json.loads(publication.read_text()) == record
    assert json.loads(metadata.read_text()) == manifest

    (pi_agent / "settings.json").unlink()
    external_settings = tmp_path / "external-settings.json"
    external_settings.write_text('{"defaultProjectTrust":"always"}')
    (pi_agent / "settings.json").symlink_to(external_settings)
    rows, _ = scan_skill_inventory(
        {"demo": [str(workspace)]}, home=home, sources=[publisher], trusted_roots=()
    )
    assert all("pi" not in row.readers for row in rows if row.scope == "project")


def test_windows_directory_buffer_keeps_names_within_the_enumerated_directory() -> None:
    def entry(name: str, *, last: bool) -> bytes:
        encoded = name.encode("utf-16-le")
        size = 68 + len(encoded)
        stride = (size + 7) // 8 * 8
        header = pack("<II6qIII", 0 if last else stride, *([0] * 8), len(encoded), 0)
        return header + encoded + bytes(stride - size)

    raw = entry("..", last=False) + entry("demo", last=True)
    assert list(_windows_directory_batch(raw)) == ["demo"]
