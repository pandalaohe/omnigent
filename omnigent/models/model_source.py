"""Host-owned model listings; a listing never changes an agent's connection."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.models.model_catalog_store import (
    binary_identity,
    catalog_age_s,
    ensure_catalog,
    fingerprint_of,
    read_catalog,
    reprobe_catalog,
    write_catalog,
)
from omnigent.onboarding.provider_config import load_config


class AcpModelProbeError(RuntimeError):
    """A sanitized ACP model probe failure."""


@dataclass(frozen=True)
class ModelSource:
    """Exactly one listing lane from the host owner's global configuration."""

    lane: Literal["url", "command", "static", "agent"]
    url: str | None = None
    api_key_ref: str | None = None
    command: str | None = None
    static: tuple[str, ...] = ()


def model_source_for(harness: str, config: Mapping[str, Any] | None = None) -> ModelSource | None:
    """Read one entry, rejecting malformed declarations without affecting siblings."""
    config = load_config() if config is None else config
    sources = config.get("model_sources", {})
    if not isinstance(sources, Mapping):
        raise ValueError("model_sources must be a mapping")
    if harness not in sources:
        return (
            ModelSource("agent")
            if harness == "acp" or harness.startswith("acp:") or harness in ACP_CLI_HARNESSES
            else None
        )
    raw = sources[harness]
    if not isinstance(raw, Mapping):
        raise ValueError("model source must be a mapping")
    lanes = [key for key in ("url", "command", "static", "agent") if key in raw]
    if len(lanes) != 1 or set(raw) - {"url", "command", "static", "agent", "api_key_ref"}:
        raise ValueError("model source needs exactly one lane and no unknown keys")
    lane = lanes[0]
    ref = raw.get("api_key_ref")
    if ref is not None and (
        lane != "url"
        or not isinstance(ref, str)
        or not re.fullmatch(r"(?:env:[A-Za-z_][A-Za-z0-9_]*|keychain:[A-Za-z0-9_.-]+)", ref)
    ):
        raise ValueError(
            "api_key_ref needs an env:NAME or keychain:name reference on a url source"
        )
    value = raw[lane]
    if lane == "static":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError("static needs a list of model ids")
        return ModelSource("static", static=tuple(value))
    if lane == "agent":
        if value is not True:
            raise ValueError("agent must be true")
        return ModelSource("agent")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("url and command need non-empty strings")
    if lane == "url":
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise ValueError("url needs a valid HTTP endpoint") from None
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("url needs an HTTP endpoint without credentials, query or fragment")
        return ModelSource("url", url=value, api_key_ref=ref)
    return ModelSource("command", command=value)


def model_source_env_names(config: Mapping[str, Any]) -> frozenset[str]:
    """Only names, including the supported prefixed alias, for daemon forwarding."""
    sources = config.get("model_sources")
    names: set[str] = set()
    for raw in sources.values() if isinstance(sources, Mapping) else ():
        ref = raw.get("api_key_ref") if isinstance(raw, Mapping) else None
        if isinstance(ref, str) and re.fullmatch(r"env:[A-Za-z_][A-Za-z0-9_]*", ref):
            name = ref[4:]
            names.update((name, name if name.startswith("OMNIGENT_") else f"OMNIGENT_{name}"))
    return frozenset(names)


def command_models(output: str) -> list[dict[str, Any]]:
    """Parse a JSON array of ids/rows or id<TAB>label lines."""
    if output.lstrip().startswith("["):
        values = json.loads(output)
        if not isinstance(values, list):
            raise ValueError("command must return a model array")
        rows = [{"id": value} if isinstance(value, str) else value for value in values]
        if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows):
            raise ValueError("command rows need string ids")
        return [
            {
                "id": row["id"],
                **(
                    {"displayName": row["displayName"]}
                    if isinstance(row.get("displayName"), str)
                    else {}
                ),
            }
            for row in rows
        ]
    rows = []
    for line in output.splitlines():
        if line.strip():
            model, _, label = line.partition("\t")
            rows.append({"id": model.strip(), "displayName": label.strip() or model.strip()})
    return rows


def _source_catalog(harness: str, source: ModelSource) -> tuple[str, str, Any]:
    if source.lane != "agent":
        return "model-source", fingerprint_of(harness, source), None
    from omnigent.onboarding.acp_auth import (
        DEFAULT_ACP_INIT_TIMEOUT_S,
        AcpAgentEntry,
        acp_agents,
        resolve_acp_agent,
    )

    entry = (
        resolve_acp_agent(harness[4:])
        if harness.startswith("acp:")
        else next(iter(acp_agents()), None)
        if harness == "acp"
        else None
    )
    if harness in ACP_CLI_HARNESSES:
        from omnigent._platform import resolve_cli_binary
        from omnigent._windows_launcher import join_command_argv
        from omnigent.harness_startup_config import (
            config_harness_path_override,
            resolve_harness_path,
        )

        row = ACP_CLI_HARNESSES[harness]
        executable = (
            resolve_harness_path(harness)
            or config_harness_path_override(harness, load_config())
            or resolve_cli_binary(row.binary)
            or row.binary
        )
        entry = AcpAgentEntry(
            slug=harness,
            name=row.label,
            command=join_command_argv([executable, *row.args]),
            init_timeout_s=(
                row.init_timeout_s
                if row.init_timeout_s is not None
                else DEFAULT_ACP_INIT_TIMEOUT_S
            ),
            init_timeout_explicit=row.init_timeout_s is not None,
            permission_concepts=row.permission_concepts,
        )
    if entry is None:
        raise ValueError("agent source needs a configured ACP agent")
    from omnigent._windows_launcher import split_command_argv

    argv = split_command_argv(entry.command)
    if not argv:
        raise ValueError("ACP command is empty")
    return "acp", fingerprint_of(entry.command, binary_identity(argv[0])), entry


def _run_command(command: str) -> list[dict[str, Any]]:
    from omnigent._platform import default_shell_argv
    from omnigent.inner import _proc

    argv = default_shell_argv(command)
    with subprocess.Popen(
        _proc.pipe_supervised_command(*argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        **_proc.spawn_kwargs(),
    ) as process:
        _proc.remember_process_group(process)
        try:
            stdout, _ = process.communicate(timeout=15)
        except BaseException:
            _proc.kill_tree(process)
            process.communicate()
            raise
        if process.returncode:
            raise RuntimeError("model listing command failed")
    return command_models(stdout)


async def fetch_model_source(
    harness: str, source: ModelSource, *, refresh: Literal["none", "auto", "force"] = "none"
) -> list[dict[str, Any]]:
    """Store first; keep a previous nonempty answer on failure or empty refresh."""
    namespace, key, entry = _source_catalog(harness, source)
    agy_cli_namespace = "ag-acp-cli"
    use_agy_preview = harness == "ag-acp" and source.lane == "agent"

    failure: Exception | None = None

    def has_acp_models(rows: list[dict[str, Any]] | None) -> bool:
        return bool(rows and any(row["id"] != "__default__" for row in rows))

    async def resolve() -> list[dict[str, Any]] | None:
        nonlocal failure
        try:
            if source.lane == "static":
                rows = [{"id": value} for value in source.static]
            elif source.lane == "command":
                rows = await asyncio.to_thread(_run_command, source.command or "")
            elif source.lane == "url":
                from omnigent.models.model_catalog import (
                    ResolvedModelProvider,
                    listing_for_provider,
                )
                from omnigent.onboarding.provider_config import resolve_secret

                token = resolve_secret(source.api_key_ref) if source.api_key_ref else None
                listing = await asyncio.to_thread(
                    listing_for_provider,
                    ResolvedModelProvider(
                        kind="local", family="openai", base_url=source.url, api_key=token
                    ),
                    refresh=True,
                )
                if not listing.verified:
                    raise ValueError("model endpoint did not return a verified listing")
                rows = [{"id": model.id} for model in listing.models]
            else:
                from omnigent.inner.acp_harness import probe_acp_model_options

                result = await probe_acp_model_options(entry)
                if result["error"]:
                    raise AcpModelProbeError(result["error"])
                rows = result["models"]
                write_catalog("acp-modes", key, result["permission_options"])
                if use_agy_preview and not has_acp_models(rows):
                    raise AcpModelProbeError("AG ACP did not advertise models")
                if not rows and read_catalog(namespace, key):
                    raise AcpModelProbeError("ACP probe returned an empty model catalog")
            source_label = {
                "url": "URL",
                "command": "Command",
                "static": "Static list",
                "agent": "Agent",
            }[source.lane]
            metadata = {"kind": "model-source", "label": source_label}
            if source.url:
                from omnigent.models.model_catalog import _model_configuration_host

                if host := _model_configuration_host(source.url):
                    metadata["host"] = host
            return (
                [{**row, "source": metadata} for row in rows] or read_catalog(namespace, key) or []
            )
        except AcpModelProbeError as exc:
            failure = exc
            return None
        except Exception as exc:  # noqa: BLE001 — exception text can contain credentials
            # Provider and command exceptions may include headers, argv or stdout.
            failure = RuntimeError(f"model source failed ({type(exc).__name__})")
            return None

    previous = read_catalog(namespace, key) if use_agy_preview else None
    if use_agy_preview and not has_acp_models(previous) and refresh != "force":
        preview = read_catalog(agy_cli_namespace, key)
        preview_age = catalog_age_s(agy_cli_namespace, key)
        if preview and (refresh == "none" or (preview_age is not None and preview_age <= 300)):
            return preview

    age = catalog_age_s(namespace, key)
    refresh_now = refresh == "force" or (refresh == "auto" and age is not None and age > 300)
    if use_agy_preview and previous is not None and not has_acp_models(previous):
        refresh_now = True
    probe = reprobe_catalog if refresh_now else ensure_catalog
    rows = await probe(namespace, key, resolve)
    if rows is not None:
        return rows
    if use_agy_preview and not has_acp_models(previous):
        from omnigent.inner.acp_harness import probe_agy_startup_models

        async def resolve_preview() -> list[dict[str, Any]] | None:
            vendor_rows = await probe_agy_startup_models(entry)
            source = {"kind": "agy-cli-preview", "label": "AG CLI (ACP unverified)"}
            return [{**row, "source": source} for row in vendor_rows] or None

        preview = await reprobe_catalog(agy_cli_namespace, key, resolve_preview)
        latest_acp = read_catalog(namespace, key)
        if latest_acp is not None and has_acp_models(latest_acp):
            return latest_acp
        if preview:
            return preview
    raise failure or RuntimeError("model source failed")
