"""Read native skill installations, including entries the invocation menu skips."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Literal

import yaml
from pydantic import BaseModel

from omnigent.config import load_global_config
from omnigent.skill_settings import host_skill_settings
from omnigent.spec.repo_scope import repo_scope_dirs
from omnigent.spec.skill_files import read_scoped_skill_bytes, windows_directory_names
from omnigent.spec.skill_sources import _pi_recorded_trust

_PROJECT_ROOTS = {
    ".agents/skills": ("codex", "antigravity", "pi", "opencode"),
    ".claude/skills": ("claude", "opencode"),
    ".codex/skills": ("codex",),
    ".agent/skills": ("antigravity",),
    ".pi/skills": ("pi",),
    ".opencode/skills": ("opencode",),
    ".cursor/skills": ("cursor",),
}
_MAX_ENTRIES = 4096
_MAX_INSTALLATIONS = 1500
_MAX_DEPTH = 6
_MAX_RECORD_BYTES = 1024 * 1024
_MAX_HEADER_BYTES = 16 * 1024
_MAX_RECORDS = 48
_SCAN_SECONDS = 8


class SkillInstallation(BaseModel):
    """Observed metadata only. A reader is associated with the native search path."""

    name: str
    path: str
    target: str | None = None
    readers: list[str]
    scope: Literal["user", "project"]
    project_ids: list[str]
    source: str = "Native"
    version: str | None = None
    generation: str | None = None
    status: Literal["ready", "dangling", "unreadable"]


@dataclass
class _Scope:
    readers: set[str] = field(default_factory=set)
    project_ids: set[str] = field(default_factory=set)
    roots: set[Path] = field(default_factory=set)
    pi_roots: set[Path] = field(default_factory=set)


@dataclass
class _ScanBudget:
    deadline: float = field(default_factory=lambda: monotonic() + _SCAN_SECONDS)
    entries: int = _MAX_ENTRIES
    records: int = _MAX_RECORDS

    def exhausted(self) -> bool:
        return self.entries <= 0 or monotonic() >= self.deadline


@dataclass(frozen=True)
class PublicationSource:
    """Optional reader for a publisher's versioned JSON mount records."""

    label: str
    publication_file: str
    generation_directory: str
    generation_file: str

    @classmethod
    def from_config(cls, value: object) -> PublicationSource | None:
        if not isinstance(value, dict):
            return None
        parts = [
            value.get(key)
            for key in ("publication_file", "generation_directory", "generation_file")
        ]
        label = _text(value.get("label"))
        if label is None or not all(
            isinstance(part, str)
            and part not in ("", ".", "..")
            and not any(char in part for char in "/\\:\x00")
            for part in parts
        ):
            return None
        return cls(label, str(parts[0]), str(parts[1]), str(parts[2]))

    def read_mount(
        self, mount: Path, scanned: set[str], roots: tuple[Path, ...], budget: _ScanBudget
    ) -> dict[str, tuple[Path, str | None, str, str]]:
        """Join a committed mount's ownership record with its referenced generations."""
        record = _read_json(mount / self.publication_file, roots, budget) or {}
        owned = record.get("owned")
        if not isinstance(owned, dict):
            return {}
        generations: dict[int, dict] = {}
        result: dict[str, tuple[Path, str | None, str, str]] = {}
        for name in sorted(scanned):
            if monotonic() >= budget.deadline:
                break
            entry = owned.get(name)
            if not isinstance(entry, dict):
                continue
            number = entry.get("gen")
            if type(number) is not int or number < 0:
                continue
            generation = mount.parent / self.generation_directory / mount.name / str(number)
            if number not in generations:
                generations[number] = (
                    _read_json(generation / self.generation_file, roots, budget) or {}
                )
            manifest = generations[number]
            names = manifest.get("names")
            item = (
                names.get(name)
                if isinstance(names, dict) and manifest.get("n") == number
                else None
            )
            if not isinstance(item, dict):
                continue
            content = manifest.get("content")
            version = _text(item.get("version"))
            if version is None and isinstance(content, dict):
                version = _text(content.get("commit"))
            result[name] = (generation, version, str(number), str(entry.get("form") or ""))
        return result


def configured_sources() -> list[PublicationSource]:
    """Load optional host-side provenance readers without consulting project config."""
    try:
        inventory = load_global_config().get("skill_inventory")
    except (OSError, ValueError, yaml.YAMLError):
        return []
    values = inventory.get("publication_sources") if isinstance(inventory, dict) else None
    if not isinstance(values, list):
        return []
    return [source for value in values if (source := PublicationSource.from_config(value))]


def _user_roots(home: Path) -> list[tuple[Path, tuple[str, ...]]]:
    def path_from_env(key: str, default: Path) -> Path:
        value = os.environ.get(key)
        configured = Path(value).expanduser() if value else default
        return configured if configured.is_absolute() else default

    return [
        (home / ".agents/skills", ("codex", "antigravity", "pi", "opencode")),
        (path_from_env("CLAUDE_CONFIG_DIR", home / ".claude") / "skills", ("claude",)),
        (home / ".claude/skills", ("opencode",)),
        (path_from_env("CODEX_HOME", home / ".codex") / "skills", ("codex",)),
        (home / ".gemini/config/skills", ("antigravity",)),
        (home / ".gemini/skills", ("antigravity",)),
        (home / ".gemini/antigravity-cli/skills", ("antigravity",)),
        (path_from_env("PI_CODING_AGENT_DIR", home / ".pi/agent") / "skills", ("pi",)),
        (path_from_env("XDG_CONFIG_HOME", home / ".config") / "opencode/skills", ("opencode",)),
        (home / ".cursor/skills", ("cursor",)),
    ]


def _protected(path: Path) -> bool:
    return any(
        part in (".secrets", ".ssh", ".gnupg")
        or part.endswith((".secret", ".se", ".secret.md", ".se.md"))
        or part.startswith(".env")
        for part in (name.lower() for name in path.parts)
    )


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and value.isprintable():
        return value[:200]
    return None


def _permitted(path: Path, roots: tuple[Path, ...]) -> bool:
    return not _protected(path) and any(path.is_relative_to(root) for root in roots)


def _read_json(path: Path, roots: tuple[Path, ...], budget: _ScanBudget) -> dict | None:
    if budget.records <= 0 or monotonic() >= budget.deadline or not _permitted(path, roots):
        return None
    try:
        raw = read_scoped_skill_bytes(path, roots, _MAX_RECORD_BYTES)
    except OSError:
        return None
    budget.records -= 1
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _pi_trust(agent_dir: Path, budget: _ScanBudget) -> tuple[dict, bool]:
    """Read Pi's account trust policy through the inventory's scoped reader."""
    root = agent_dir.resolve()
    if _protected(agent_dir) or _protected(root):
        return {}, False
    trust_path = root / "trust.json"
    decisions = _read_json(trust_path, (root,), budget)
    if (decisions is None and (trust_path.exists() or trust_path.is_symlink())) or any(
        value is not None and not isinstance(value, bool) for value in (decisions or {}).values()
    ):
        return {}, False
    settings = _read_json(root / "settings.json", (root,), budget) or {}
    return decisions or {}, settings.get("defaultProjectTrust") == "always"


def _header(path: Path, roots: tuple[Path, ...]) -> tuple[str | None, str | None]:
    try:
        lines = (
            read_scoped_skill_bytes(path, roots, _MAX_HEADER_BYTES)
            .decode("utf-8", "replace")
            .splitlines()
        )
        if not lines or lines[0].strip() != "---":
            return None, None
        end = next((index for index, line in enumerate(lines[1:], 1) if line == "---"), None)
        data = yaml.safe_load("\n".join(lines[1:end])) if end is not None else None
    except (RuntimeError, yaml.YAMLError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    metadata = data.get("metadata")
    version = data.get("version") or (
        metadata.get("version") if isinstance(metadata, dict) else None
    )
    return _text(data.get("name")), _text(version)


def _inspect_entry(
    path: Path,
) -> tuple[Path | None, Literal["ready", "dangling", "unreadable"]] | None:
    if _protected(path):
        return None
    try:
        resolved = path.resolve(strict=True)
        if _protected(resolved) or not resolved.is_dir():
            return None
        return resolved, "ready"
    except FileNotFoundError:
        if path.is_symlink():
            try:
                target = path.resolve()
                return (target if not _protected(target) else None), "dangling"
            except (OSError, RuntimeError):
                return None, "unreadable"
        return None
    except (OSError, RuntimeError):
        return None, "unreadable"


def _scan_mount(
    root: Path,
    scope: _Scope,
    sources: tuple[PublicationSource, ...],
    trusted: tuple[Path, ...],
    budget: _ScanBudget,
    warnings: list[str],
) -> list[SkillInstallation]:
    try:
        canonical = root.resolve(strict=True)
        if _protected(root) or _protected(canonical):
            return []
    except (OSError, RuntimeError):
        if root.is_symlink() or root.exists():
            warnings.append(f"Could not read skill directory: {root}")
        return []
    if scope.project_ids and not _permitted(canonical, (*scope.roots, *trusted)):
        warnings.append(f"Skill directory resolves outside its project and trusted roots: {root}")
        return []
    allowed = (
        canonical,
        *scope.roots,
        *trusted,
        *(canonical.parent / source.generation_directory / canonical.name for source in sources),
    )
    rows: list[SkillInstallation] = []
    top_level: dict[str, SkillInstallation] = {}
    queue: list[tuple[Path, Path, frozenset[Path]]] = [(root, canonical, frozenset({canonical}))]
    while queue and not budget.exhausted():
        directory, resolved_directory, ancestors = queue.pop()
        try:
            children = _directory_entries(resolved_directory, budget)
        except OSError:
            warnings.append(f"Could not read skill directory: {directory}")
            continue
        for child in children:
            if monotonic() >= budget.deadline:
                break
            checked = _inspect_entry(child)
            if checked is None:
                continue
            target, status = checked
            marker = target / "SKILL.md" if target else None
            name = version = None
            if status == "ready" and target is not None and marker is not None:
                if not _permitted(target, allowed):
                    status = "unreadable"
                else:
                    try:
                        canonical_marker = marker.resolve(strict=True)
                        if _permitted(canonical_marker, allowed) and canonical_marker.is_file():
                            name, version = _header(canonical_marker, allowed)
                        else:
                            status = "unreadable"
                    except FileNotFoundError:
                        if marker.is_symlink():
                            status = "dangling"
                        else:
                            if target not in ancestors and len(ancestors) <= _MAX_DEPTH:
                                queue.append(
                                    (directory / child.name, target, ancestors | {target})
                                )
                            continue
                    except (OSError, RuntimeError):
                        status = "unreadable"
            readers = scope.readers
            if (
                scope.project_ids
                and "pi" in readers
                and target is not None
                and not _permitted(target, (*scope.pi_roots, *trusted))
            ):
                readers = readers - {"pi"}
            row = SkillInstallation(
                name=name or child.name,
                path=str(directory / child.name),
                target=str(target) if target is not None and target != child else None,
                readers=sorted(readers),
                scope="project" if scope.project_ids else "user",
                project_ids=sorted(scope.project_ids),
                version=version,
                status=status,
            )
            rows.append(row)
            if directory == root:
                top_level[child.name] = row
    for source in sources:
        if not top_level:
            break
        for name, entry in source.read_mount(canonical, set(top_level), allowed, budget).items():
            generation, version, number, form = entry
            row = top_level[name]
            if row.target == str(generation / name) or (
                form == "copy" and row.target is None and row.status == "ready"
            ):
                row.source, row.generation, row.version = (
                    source.label,
                    number,
                    version or row.version,
                )
                del top_level[name]
    return rows


def _directory_entries(directory: Path, budget: _ScanBudget) -> list[Path]:
    def take(names: Iterable[str]) -> list[Path]:
        result: list[Path] = []
        for name in names:
            if budget.exhausted():
                break
            budget.entries -= 1
            if not name.startswith("."):
                result.append(directory / name)
        return sorted(result)

    if os.name == "nt":
        with windows_directory_names(directory) as names:
            return take(names)

    from omnigent.runner.environment_filesystem import _open_directory_beneath

    fd = _open_directory_beneath(Path(directory.anchor), directory.parts[1:], follow_root=False)
    try:
        with os.scandir(fd) as children:
            return take(child.name for child in children)
    finally:
        os.close(fd)


def scan_skill_inventory(
    projects: dict[str, list[str]],
    *,
    home: Path | None = None,
    sources: Iterable[PublicationSource] | None = None,
    trusted_roots: tuple[Path, ...] | None = None,
) -> tuple[list[SkillInstallation], list[str]]:
    """Inspect supported native roots for trusted, server-selected project directories."""
    home = home or Path.home()
    sources = tuple(configured_sources() if sources is None else sources)
    trusted = host_skill_settings().trusted_link_roots if trusted_roots is None else trusted_roots
    budget = _ScanBudget()
    scopes: dict[Path, _Scope] = defaultdict(_Scope)
    user_roots = _user_roots(home)
    for path, readers in user_roots:
        scopes[path].readers.update(readers)
    warnings: list[str] = []
    pi_agent_dir = next(path.parent for path, readers in user_roots if readers == ("pi",))
    pi_decisions, pi_default = _pi_trust(pi_agent_dir, budget)
    for project, paths in projects.items():
        for value in paths:
            if budget.exhausted():
                break
            path = Path(value)
            if not path.is_absolute() or _protected(path) or not path.is_dir():
                warnings.append("A project directory is unavailable on this host")
                continue
            if _protected(Path(os.path.realpath(path))):
                warnings.append("A project directory is unavailable on this host")
                continue
            roots = repo_scope_dirs(path, home=home, outside_repo="self")
            pi_decision = _pi_recorded_trust(roots[0], pi_decisions) if roots else None
            pi_trusted = pi_default if pi_decision is None else pi_decision
            for directory in roots:
                for suffix, readers in _PROJECT_ROOTS.items():
                    if suffix == ".pi/skills" and directory != roots[0]:
                        continue
                    scope = scopes[directory / suffix]
                    scope.readers.update(
                        reader for reader in readers if reader != "pi" or pi_trusted
                    )
                    scope.project_ids.add(project)
                    scope.roots.add(roots[-1])
                    if pi_trusted and "pi" in readers:
                        scope.pi_roots.add(directory)
    rows: list[SkillInstallation] = []
    for path, scope in scopes.items():
        if budget.exhausted():
            break
        rows.extend(_scan_mount(path, scope, sources, trusted, budget, warnings))
        if len(rows) > _MAX_INSTALLATIONS:
            warnings.append(f"Inventory reached the host limit of {_MAX_INSTALLATIONS} skills.")
            rows = rows[:_MAX_INSTALLATIONS]
            break
    if budget.exhausted():
        warnings.append("Skill inventory stopped at the host scan limit. Results are partial.")
    if budget.records <= 0:
        warnings.append("Some publisher metadata was skipped at the host scan limit.")
    rows.sort(key=lambda row: (row.name.casefold(), row.path))
    return rows, list(dict.fromkeys(warnings))
