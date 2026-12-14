"""Server-side YAML config for the non-CLI entrypoints.

The ``omnigent server`` CLI already takes ``-c/--config`` and reads a
YAML file (see ``omnigent/cli.py``). The hosted entrypoints —
``deploy/docker/entrypoint.py`` and ``deploy/databricks/src/app.py`` —
don't go through that CLI; they build the app directly from env vars.
This module gives those entrypoints the *same* config-file experience a
laptop gets from ``-c``, so a deployment can keep most of its settings
(admins, allowed domains, policy modules, artifact location, host/port,
database URI) in one file on the persistent volume instead of a pile of
env vars.

**Secrets stay in the environment, not this file.** ``DATABASE_URL``,
the session cookie secret, and the OIDC client secret are injected by
compose / ``bootstrap.sh`` / the platform — keeping them out of a
mounted YAML is deliberate (12-factor; the file is operator-editable
and often world-readable on the box). This config holds non-secret
*settings* only.

Resolution order for the config path:

1. ``OMNIGENT_CONFIG`` env var, if set (explicit path).
2. ``<data_dir>/config.yaml`` if it exists — ``<data_dir>`` is the same
   directory the admin list / credentials use (``/data`` in the Docker
   stack, ``~/.omnigent`` on a laptop; see
   :func:`omnigent.server.admin_list.resolve_data_dir`).
3. Otherwise ``None`` — no file, pure env config (back-compat: existing
   env-only deploys keep working unchanged).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import yaml
from PIL import Image, ImageSequence, UnidentifiedImageError

from omnigent.server.admin_list import resolve_data_dir

if TYPE_CHECKING:
    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy

logger = logging.getLogger(__name__)

SESSION_TITLE_INSTRUCTIONS_KEY = "session_title_instructions"
#: Agent names the New Chat picker should offer, e.g. ``["polly"]``. Empty or
#: absent offers the full roster.
RESTRICT_TO_AGENT_NAMES_KEY = "restrict_to_agent_names"
#: Agent name a fresh New Chat starts on, e.g. ``"polly"``.
DEFAULT_AGENT_NAME_KEY = "default_agent_name"
SESSION_TITLE_INSTRUCTIONS_MAX_CHARS = 4_000


def frame_ancestors_policy(config: Mapping[str, Any]) -> str | None:
    """Validate the opt-in SPA framing policy without coercing YAML values."""
    import ipaddress
    from urllib.parse import urlsplit

    entries = config.get("frame_ancestors", [])
    if not isinstance(entries, list):
        raise ValueError("frame_ancestors must be a list of strings")
    for entry in entries:
        error = f"Invalid frame_ancestors entry: {entry!r}"
        if not isinstance(entry, str):
            raise ValueError(error)
        if entry == "'self'":
            continue
        if entry == "'none'":
            if len(entries) != 1:
                raise ValueError(error + " ('none' must be alone)")
            continue
        if re.search(r"[\s\x00-\x20\x7f,;]", entry):
            raise ValueError(error)
        match = re.fullmatch(
            r"(https?)://(\*\.)?(\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::([0-9]+))?", entry
        )
        if not match or (match[2] and match[1] != "https"):
            raise ValueError(error)
        try:
            parsed = urlsplit(entry)
            if parsed.port is not None and not 1 <= parsed.port <= 65535:
                raise ValueError(error)
            host = match[3]
            try:
                address = ipaddress.ip_address(host.strip("[]"))
            except ValueError:
                if host.startswith("[") or not all(
                    re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                    for label in host.split(".")
                ):
                    raise ValueError(error) from None
            else:
                if match[2] or (address.version == 6 and not host.startswith("[")):
                    raise ValueError(error)
        except ValueError:
            raise ValueError(error) from None
    return "frame-ancestors " + " ".join(entries) if entries else None


@dataclass(frozen=True)
class ApiKey:
    name: str
    user: str
    scopes: tuple[str, ...]
    sha256: bytes
    source: str = "config"


def load_api_keys(config: Mapping[str, Any], env: Mapping[str, str]) -> tuple[ApiKey, ...]:
    """Validate digest-only keys and upgrade the deprecated usage reader input."""
    from omnigent.server.routes.accounts_auth import _USERNAME_RE

    entries = config.get("api_keys", [])
    if not isinstance(entries, list):
        raise ValueError("api_keys must be a list")
    keys: list[ApiKey] = []
    names: set[str] = set()
    digests: set[bytes] = set()
    for index, entry in enumerate(entries):
        error = (
            f"api_keys[{index}] requires name, user, distinct scopes from usage/tasks "
            "and a SHA-256 digest"
        )
        if not isinstance(entry, Mapping) or set(entry) != {"name", "user", "scopes", "sha256"}:
            raise ValueError(error)
        name, user, scopes, digest = (
            entry[field] for field in ("name", "user", "scopes", "sha256")
        )
        if (
            not isinstance(name, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name) is None
            or not isinstance(user, str)
            or user in {"local", "__public__"}
            or re.fullmatch(_USERNAME_RE, user) is None
            or not isinstance(scopes, list)
            or not scopes
            or any(
                not isinstance(scope, str) or scope not in {"usage", "tasks"} for scope in scopes
            )
            or len(set(scopes)) != len(scopes)
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None
        ):
            raise ValueError(error)
        decoded = bytes.fromhex(digest)
        if name in names or decoded in digests:
            raise ValueError(f"api_keys[{index}] repeats a name or digest")
        names.add(name)
        digests.add(decoded)
        keys.append(ApiKey(name, user, tuple(scopes), decoded))

    legacy = env.get("OMNIGENT_USAGE_READ_TOKEN", "")
    if legacy:
        user, separator, token = legacy.partition(":")
        if (
            not separator
            or re.fullmatch(_USERNAME_RE, user) is None
            or user in {"local", "__public__"}
            or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None
        ):
            raise ValueError("Invalid OMNIGENT_USAGE_READ_TOKEN")
        digest = hashlib.sha256(token.encode()).digest()
        if digest in digests:
            logger.warning(
                "OMNIGENT_USAGE_READ_TOKEN is deprecated; api_keys already contains its digest; "
                "remove the environment variable (the config entry wins)"
            )
        else:
            if "usage-read-env" in names:
                raise ValueError("api_keys name usage-read-env conflicts with the legacy input")
            keys.append(ApiKey("usage-read-env", user, ("usage",), digest, source="environment"))
            # Remove the loader one release after the deployment migrates, with release notes.
            logger.warning(
                "OMNIGENT_USAGE_READ_TOKEN is deprecated and now grants usage reads and writes; "
                "move to api_keys: [{name: usage-read-env, user: %s, "
                "scopes: [usage], sha256: '%s'}] "
                "and remove the environment variable",
                user,
                digest.hex(),
            )
    return tuple(keys)


def usage_enabled(config: Mapping[str, Any]) -> bool:
    """Deployment gate for usage routes and recording; existing quota routing stays on."""
    raw = config.get("usage")
    return not isinstance(raw, Mapping) or raw.get("enabled", True) is not False


def task_board_enabled(config: Mapping[str, Any]) -> bool:
    """Deployment gate for task reports and reads, independent of user display preferences."""
    raw = config.get("task_board")
    return not isinstance(raw, Mapping) or raw.get("enabled", True) is not False


def task_board_native_attention_enabled(config: Mapping[str, Any]) -> bool:
    raw = config.get("task_board")
    return task_board_enabled(config) and (
        not isinstance(raw, Mapping) or raw.get("native_attention", True) is not False
    )


def attention_hub_enabled(config: Mapping[str, Any]) -> bool:
    """Deployment gate for the attention schedule hub, reminders, and dispatcher."""
    if not task_board_native_attention_enabled(config):
        return False
    raw = config.get("attention_hub")
    if isinstance(raw, Mapping):
        return raw.get("enabled", True) is not False
    return raw is not False


def usage_evidence_retention_days(config: Mapping[str, Any]) -> int:
    """Keep evidence intake and the daily prune on the same configured horizon."""
    raw: Any = config
    for name in ("usage", "evidence"):
        raw = raw.get(name) or {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.evidence.retention_days requires a positive integer")
    days = raw.get("retention_days", 400)
    if type(days) is not int or not 1 <= days <= 36500:
        raise ValueError("usage.evidence.retention_days requires an integer from 1 to 36500")
    return days


def usage_evidence_body_limit(config: Mapping[str, Any]) -> int:
    raw: Any = config
    for name in ("usage", "ingest", "max_body_bytes"):
        raw = raw.get(name) or {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.ingest.max_body_bytes.evidence requires a positive integer")
    limit = raw.get("evidence", 1024 * 1024)
    if type(limit) is not int or limit <= 0:
        raise ValueError("usage.ingest.max_body_bytes.evidence requires a positive integer")
    return limit


def usage_otlp_body_limit(config: Mapping[str, Any]) -> int:
    """The OTLP door's byte cap, read once at startup; an unusable value keeps 4 MiB."""
    default = 4 * 1024 * 1024
    raw: Any = config
    for name in ("usage", "ingest", "max_body_bytes"):
        raw = raw.get(name) if isinstance(raw, Mapping) else None
    limit = raw.get("otlp", default) if isinstance(raw, Mapping) else default
    return limit if type(limit) is int and limit > 0 else default


def usage_import_body_limit(config: Mapping[str, Any]) -> int:
    """Validate the import door's byte cap at server startup."""
    raw: Any = config
    for name in ("usage", "ingest", "max_body_bytes"):
        raw = raw.get(name, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.ingest.max_body_bytes.import requires a positive integer")
    limit = raw.get("import", 5 * 1024 * 1024)
    if type(limit) is not int or limit <= 0:
        raise ValueError("usage.ingest.max_body_bytes.import requires a positive integer")
    return limit


def usage_requests_retention_days(config: Mapping[str, Any]) -> int:
    """Keep per-request intake and retention pruning on the same horizon."""
    raw: Any = config
    for name in ("usage", "requests"):
        raw = raw.get(name, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.requests.retention_days requires an integer from 1 to 400")
    days = raw.get("retention_days", 90)
    if type(days) is not int or not 1 <= days <= 400:
        raise ValueError("usage.requests.retention_days requires an integer from 1 to 400")
    return days


def usage_requests_max_rows(config: Mapping[str, Any]) -> int:
    """Validate the per-push row cap for per-request intake at startup."""
    raw: Any = config
    for name in ("usage", "requests"):
        raw = raw.get(name, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.requests.max_rows requires a positive integer")
    limit = raw.get("max_rows", 5000)
    if type(limit) is not int or limit <= 0:
        raise ValueError("usage.requests.max_rows requires a positive integer")
    return limit


def usage_requests_body_limit(config: Mapping[str, Any]) -> int:
    """Validate the per-request intake body size cap at startup."""
    raw: Any = config
    for name in ("usage", "ingest", "max_body_bytes"):
        raw = raw.get(name, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ValueError("usage.ingest.max_body_bytes.requests requires a positive integer")
    limit = raw.get("requests", 4 * 1024 * 1024)
    if type(limit) is not int or limit <= 0:
        raise ValueError("usage.ingest.max_body_bytes.requests requires a positive integer")
    return limit


@dataclass(frozen=True)
class UsageRequestSource:
    """Server-configured upstream for per-request usage reads."""

    base_url: str
    credential_env: str | None = None
    credential_file: str | None = None
    owners: frozenset[str] = frozenset()
    account_ids: Mapping[str, frozenset[str]] = field(default_factory=dict)


def usage_request_source(config: Mapping[str, Any]) -> UsageRequestSource | None:
    """Validate the server-owned per-request upstream configuration.

    Entries are keyed by username. Remove the entries when deleting the account.
    """
    from urllib.parse import urlsplit

    usage = config.get("usage")
    if usage is None:
        return None
    if not isinstance(usage, Mapping):
        raise ValueError("usage must be a mapping")
    raw = usage.get("request_source")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("usage.request_source must be a mapping")
    allowed = {"base_url", "owners", "account_ids", "credential_env", "credential_file"}
    if set(raw) - allowed:
        raise ValueError(
            "usage.request_source accepts only base_url, owners, account_ids, "
            "and an optional credential_env or credential_file"
        )
    base_url = raw.get("base_url")
    if (
        not isinstance(base_url, str)
        or not base_url
        or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in base_url)
    ):
        raise ValueError("usage.request_source.base_url must be a valid HTTP(S) URL")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        raise ValueError("usage.request_source.base_url must be a valid HTTP(S) URL") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError(
            "usage.request_source.base_url must be an HTTP(S) URL without "
            "credentials, query or fragment"
        )
    credential_env = raw.get("credential_env")
    credential_file = raw.get("credential_file")
    if credential_env is not None and credential_file is not None:
        raise ValueError("usage.request_source accepts at most one credential reference")
    if credential_env is not None and (
        not isinstance(credential_env, str)
        or re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", credential_env) is None
    ):
        raise ValueError(
            "usage.request_source.credential_env must be an environment variable name"
        )
    if credential_file is not None and (
        not isinstance(credential_file, str)
        or not credential_file
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in credential_file)
        or not PurePath(credential_file).is_absolute()
    ):
        raise ValueError("usage.request_source.credential_file must be an absolute path")
    owners = raw.get("owners", [])
    if not isinstance(owners, list) or any(
        not isinstance(owner, str)
        or not owner
        or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in owner)
        for owner in owners
    ):
        raise ValueError("usage.request_source.owners must be a list of nonempty owner IDs")
    raw_account_ids = raw.get("account_ids", {})
    if not isinstance(raw_account_ids, Mapping):
        raise ValueError("usage.request_source.account_ids must be a mapping by owner ID")
    account_ids: dict[str, frozenset[str]] = {}
    assigned_ids: set[str] = set()
    for owner, ids in raw_account_ids.items():
        if owner not in owners:
            raise ValueError("usage.request_source.account_ids must name listed owners")
        if not isinstance(ids, list) or any(
            not isinstance(account_id, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", account_id) is None
            for account_id in ids
        ):
            raise ValueError("usage.request_source.account_ids must list report account IDs")
        overlap = assigned_ids.intersection(ids)
        if overlap:
            raise ValueError(
                f"usage.request_source.account_ids lists {min(overlap)!r} under multiple owners"
            )
        assigned_ids.update(ids)
        account_ids[owner] = frozenset(ids)
    return UsageRequestSource(
        base_url=base_url.rstrip("/"),
        credential_env=credential_env,
        credential_file=credential_file,
        owners=frozenset(owners),
        account_ids=account_ids,
    )


def resolve_config_path() -> Path | None:
    """Resolve the server config file path, or ``None`` if there is none.

    :returns: ``OMNIGENT_CONFIG`` if set; else ``<data_dir>/config.yaml``
        when that file exists; else ``None``.
    """
    explicit = os.environ.get("OMNIGENT_CONFIG", "").strip()
    if explicit:
        return Path(explicit)
    default = resolve_data_dir() / "config.yaml"
    return default if default.is_file() else None


def load_server_config() -> dict[str, Any]:
    """Load the resolved server config file into a dict.

    :returns: The parsed mapping, or an empty dict when no config file is
        resolved. A present-but-unreadable / malformed file logs a
        warning and returns ``{}`` rather than crashing startup — the
        entrypoint then falls back to env + defaults.
    """
    path = resolve_config_path()
    if path is None:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("server config %s unreadable/invalid: %s — falling back to env", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("server config %s is not a mapping — ignoring", path)
        return {}
    logger.info("loaded server config from %s", path)
    return data


def config_str_list(value: Any) -> list[str]:
    """Coerce a config value into a list of non-empty strings.

    Accepts a YAML list (``["a", "b"]``) or a single scalar (``"a"``);
    anything else yields an empty list. Used for ``admins`` /
    ``allowed_domains`` so a one-entry value doesn't have to be a list.

    :param value: The raw config value, e.g. ``["alice@example.com"]``.
    :returns: A list of stripped, non-empty strings.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(item).strip() for item in items if str(item).strip()]


SHARED_FOLDERS_ENV = "OMNIGENT_SHARED_FOLDERS"


def _parse_shared_folder_entries(
    config: Mapping[str, Any] | None,
    *,
    env: Mapping[str, str],
) -> list[str]:
    """Extract raw path strings from ``shared_folders`` config or its env fallback."""
    if config is not None and "shared_folders" in config and config["shared_folders"] is not None:
        raw = config["shared_folders"]
        if isinstance(raw, str):
            return [line.strip() for line in raw.splitlines() if line.strip()]
        if isinstance(raw, (list, tuple)):
            entries: list[str] = []
            for item in raw:
                if not isinstance(item, str):
                    raise ValueError(
                        f"shared_folders entries must be strings, got {type(item).__name__}"
                    )
                stripped = item.strip()
                if stripped:
                    entries.append(stripped)
            return entries
        raise ValueError("shared_folders must be a list of paths or a newline-separated string")

    env_value = env.get(SHARED_FOLDERS_ENV)
    if not env_value:
        return []
    parsed: list[str] = []
    for line in env_value.splitlines():
        for part in line.split(os.pathsep):
            stripped = part.strip()
            if stripped:
                parsed.append(stripped)
    return parsed


def _dir_and_ancestor_ids(path: Path) -> tuple[tuple[int, int] | None, frozenset[tuple[int, int]]]:
    """Return ``((st_dev, st_ino), ancestor_ids)`` for existing path components."""
    self_id: tuple[int, int] | None = None
    try:
        st = os.stat(path)
    except OSError:
        st = None
    if st is not None and st.st_ino != 0:
        self_id = (st.st_dev, st.st_ino)

    ancestors: set[tuple[int, int]] = set()
    cur = path.parent
    while True:
        try:
            parent_st = os.stat(cur)
        except OSError:
            parent_st = None
        if parent_st is not None and parent_st.st_ino != 0:
            ancestors.add((parent_st.st_dev, parent_st.st_ino))
        if cur.parent == cur:
            break
        cur = cur.parent
    return self_id, frozenset(ancestors)


def resolve_shared_folders(
    config: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Validate and canonicalize configured ``shared_folders`` roots at startup.

    Reads ``shared_folders`` from *config* (one path per line or a YAML list),
    falling back to ``OMNIGENT_SHARED_FOLDERS`` (``os.pathsep`` or newline
    delimited) when the key is unset. Canonicalizes each path via
    ``os.path.realpath`` and refuses duplicate or overlapping (mutually
    containing) roots, comparing both canonical paths and filesystem identities.

    :param config: Resolved server configuration mapping.
    :param env: Optional environment mapping (defaults to ``os.environ``).
    :returns: Canonicalized root paths in configuration order.
    :raises ValueError: When a root is invalid, non-directory, duplicated, or
        overlaps another configured root.
    """
    raw_entries = _parse_shared_folder_entries(config, env=os.environ if env is None else env)
    accepted: list[tuple[str, Path, tuple[int, int] | None, frozenset[tuple[int, int]]]] = []
    for entry in raw_entries:
        if "\x00" in entry:
            raise ValueError("shared_folders root cannot contain NUL bytes")
        expanded = os.path.expanduser(entry)
        if not os.path.isabs(expanded):
            raise ValueError(f"shared_folders root must be an absolute path: {entry!r}")
        if os.path.lexists(expanded) and not os.path.isdir(expanded):
            raise ValueError(f"shared_folders root is not a directory: {entry!r}")
        canonical = Path(os.path.realpath(expanded))
        if canonical.exists() and not canonical.is_dir():
            raise ValueError(f"shared_folders root is not a directory: {entry!r}")
        self_id, ancestor_ids = _dir_and_ancestor_ids(canonical)
        for prev_raw, prev_canonical, prev_id, prev_ancestors in accepted:
            if canonical == prev_canonical or (self_id is not None and self_id == prev_id):
                raise ValueError(
                    f"Duplicate shared_folders root {entry!r} (resolves to {canonical})"
                )
            if (
                canonical.is_relative_to(prev_canonical)
                or prev_canonical.is_relative_to(canonical)
                or (self_id is not None and self_id in prev_ancestors)
                or (prev_id is not None and prev_id in ancestor_ids)
            ):
                raise ValueError(f"Overlapping shared_folders roots: {prev_raw!r} and {entry!r}")
        accepted.append((entry, canonical, self_id, ancestor_ids))
    return tuple(canonical for _, canonical, _, _ in accepted)


def automation_trigger_poll_minutes(config: Mapping[str, Any]) -> int:
    """Read the polling interval for new trigger templates, in whole minutes."""
    value = config.get("automation_trigger_poll_minutes", 10)
    if isinstance(value, bool) or not isinstance(value, int) or not 10 <= value <= 240:
        raise ValueError("automation_trigger_poll_minutes must be an integer from 10 to 240")
    return value


def normalize_session_title_instructions(raw: object, *, source: str) -> str | None:
    """Validate custom title guidance from the server config or a user setting.

    Invalid values fail open to the default title prompt so a typo can never
    prevent a user turn from starting.

    :param raw: Candidate guidance, e.g. ``"Prefix titles with the date."``.
    :param source: Where the value came from, used in warnings, e.g.
        ``"server config session_title_instructions"``.
    :returns: Stripped instructions, or ``None`` when unset or invalid.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        logger.warning("%s must be a string — using default title instructions", source)
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value) > SESSION_TITLE_INSTRUCTIONS_MAX_CHARS:
        logger.warning(
            "%s exceeds %d characters — using default title instructions",
            source,
            SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
        )
        return None
    return value


def session_title_instructions(config: Mapping[str, Any]) -> str | None:
    """Return validated additional guidance for automatic session titles.

    The setting is server-owned metadata rather than part of an agent spec.

    :param config: Loaded server config containing the optional
        ``session_title_instructions`` top-level key.
    :returns: Stripped custom instructions, or ``None`` when unset or invalid.
    """
    return normalize_session_title_instructions(
        config.get(SESSION_TITLE_INSTRUCTIONS_KEY),
        source=f"server config {SESSION_TITLE_INSTRUCTIONS_KEY}",
    )


@dataclass(frozen=True)
class PickerCuration:
    """Which agents the New Chat picker offers, and which one it starts on.

    Display only: see "Curating the New Chat picker" in ``deploy/README.md``.

    :param restrict_to_agent_names: Names the picker may show. Empty means no
        restriction, which is the default.
    :param default_agent_name: Name a fresh New Chat pre-selects, or ``None``.
        A user's remembered pick still wins; this only decides where someone
        with no history starts.
    """

    restrict_to_agent_names: tuple[str, ...] = ()
    default_agent_name: str | None = None

    @property
    def restricted(self) -> bool:
        """Whether the picker is limited to a named set."""
        return bool(self.restrict_to_agent_names)

    def config(self) -> dict[str, Any]:
        """Return the public picker block surfaced by ``GET /v1/info``."""
        return {
            "restrict_to_agent_names": list(self.restrict_to_agent_names),
            "default_agent_name": self.default_agent_name,
        }


def load_picker_curation(config: Mapping[str, Any]) -> PickerCuration:
    """Read the New Chat picker's display curation from the server config.

    Both keys fail open: a malformed value logs and is ignored rather than
    emptying a deployment's picker over a typo. A default outside a non-empty
    allowlist is dropped, since it could never be selected.

    :param config: Loaded server config carrying the optional
        ``restrict_to_agent_names`` and ``default_agent_name`` keys.
    :returns: The curation, empty when neither key is set.
    """
    raw_names = config.get(RESTRICT_TO_AGENT_NAMES_KEY)
    # Each element has to be a string too: ``[42]`` would otherwise become an
    # active restriction on ``"42"`` that matches nothing.
    elements = raw_names if isinstance(raw_names, list) else [raw_names]
    if raw_names is not None and not all(isinstance(item, str) for item in elements):
        logger.warning(
            "server config %s must be a name or a list of names — ignoring it",
            RESTRICT_TO_AGENT_NAMES_KEY,
        )
        raw_names = None
    # Order is the operator's: the picker shows a restricted roster in the
    # order it was configured, so a deployment can put its own agent first.
    names: tuple[str, ...] = tuple(dict.fromkeys(config_str_list(raw_names)))

    raw_default = config.get(DEFAULT_AGENT_NAME_KEY)
    default: str | None = None
    if raw_default is not None:
        if not isinstance(raw_default, str):
            logger.warning(
                "server config %s must be a string — ignoring it", DEFAULT_AGENT_NAME_KEY
            )
        else:
            default = raw_default.strip() or None
    if default is not None and names and default not in names:
        logger.warning(
            "server config %s is %r, which %s does not offer — ignoring the default",
            DEFAULT_AGENT_NAME_KEY,
            default,
            RESTRICT_TO_AGENT_NAMES_KEY,
        )
        default = None
    return PickerCuration(restrict_to_agent_names=names, default_agent_name=default)


def _config_positive_int(key: str, default: int) -> int:
    """Read a positive-int setting from the server config, else *default*.

    A missing, non-numeric, or non-positive value falls back to *default*
    rather than crashing — the config file is operator-editable and a typo
    should degrade to the safe built-in limit, not take the server down.

    :param key: Top-level config key, e.g. ``"copy_max_files"``.
    :param default: Value used when the key is absent or invalid.
    :returns: The configured positive int, or *default*.
    """
    raw = load_server_config().get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("server config %s=%r is not an int — using default %d", key, raw, default)
        return default
    if value <= 0:
        logger.warning(
            "server config %s=%d is not positive — using default %d", key, value, default
        )
        return default
    return value


def _config_limit(key: str, default: int | None) -> int | None:
    """Read a nullable size/count limit from the server config.

    An absent key yields *default*; an explicit ``0`` means unlimited
    (``None``); a negative or non-int value falls back to *default* with a
    warning. Floats and bools count as non-int: truncating ``0.9`` to ``0``
    would silently turn a mis-typed cap into "unlimited".

    :param key: Top-level config key, e.g. ``"attachment_max_upload_bytes"``.
    :param default: Value used when the key is absent or invalid.
    :returns: The configured limit, ``None`` for unlimited, or *default*.
    """
    raw = load_server_config().get(key)
    if raw is None:
        return default
    if isinstance(raw, (bool, float)):
        logger.warning("server config %s=%r is not an int — using default %r", key, raw, default)
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("server config %s=%r is not an int — using default %r", key, raw, default)
        return default
    if value == 0:
        return None
    if value < 0:
        logger.warning("server config %s=%d is negative — using default %r", key, value, default)
        return default
    return value


def copy_file_count_limit() -> int:
    """Max number of files a single copy-at-spawn request may copy.

    Config key ``copy_max_files``; defaults to
    :data:`omnigent.runtime.content_resolver.MAX_COPY_FILES`.
    """
    from omnigent.runtime.content_resolver import MAX_COPY_FILES

    return _config_positive_int("copy_max_files", MAX_COPY_FILES)


def copy_total_bytes_limit() -> int:
    """Max summed byte size a single copy-at-spawn request may copy.

    Config key ``copy_max_total_bytes``; defaults to
    :data:`omnigent.runtime.content_resolver.MAX_COPY_TOTAL_BYTES`.
    """
    from omnigent.runtime.content_resolver import MAX_COPY_TOTAL_BYTES

    return _config_positive_int("copy_max_total_bytes", MAX_COPY_TOTAL_BYTES)


def image_compression_concurrency() -> int:
    """Max concurrent image uploads that materialize + decode in memory.

    Bounds server peak upload memory (each holds up to the image cap in raw
    bytes plus a decoded bitmap). Config key ``image_compression_concurrency``;
    defaults to
    :data:`omnigent.runtime.content_resolver.MAX_IMAGE_COMPRESSION_CONCURRENCY`.
    Raise it on instances with more memory headroom.
    """
    from omnigent.runtime.content_resolver import MAX_IMAGE_COMPRESSION_CONCURRENCY

    return _config_positive_int("image_compression_concurrency", MAX_IMAGE_COMPRESSION_CONCURRENCY)


def filesystem_attachment_upload_limit() -> int | None:
    """Max byte size of a single attachment file, or ``None`` unlimited.

    Checks the persistent admin override (``<data_dir>/attachment_max_file_bytes``)
    first so runtime changes survive release cutovers, then falls back to the
    ``filesystem_attachment_max_bytes`` config key (unlimited by default; ``0``
    also means unlimited).
    """
    from omnigent.server.sharing_settings import (
        _UnsetType,
        read_attachment_max_file_bytes_override,
    )

    override = read_attachment_max_file_bytes_override()
    if not isinstance(override, _UnsetType):
        return override
    return _config_limit("filesystem_attachment_max_bytes", None)


def artifact_max_bytes() -> int:
    """Per-file artifact cap: 64 MiB by default, at most 72 MiB over the host tunnel.

    ``artifact_max_bytes`` uses the shared limit parser; zero (unlimited)
    and values above the transport ceiling are clamped with a warning.
    """
    from omnigent.util.tunnel_limits import HOST_FILESYSTEM_MAX_READ_BYTES

    limit = _config_limit("artifact_max_bytes", 64 * 1024 * 1024)
    if limit is None or limit > HOST_FILESYSTEM_MAX_READ_BYTES:
        logger.warning(
            "artifact_max_bytes is limited to %d bytes by the host tunnel's base64 frame budget",
            HOST_FILESYSTEM_MAX_READ_BYTES,
        )
        return HOST_FILESYSTEM_MAX_READ_BYTES
    return limit


def filesystem_attachment_file_limit() -> int | None:
    """Max number of filesystem attachments one session may hold.

    Config key ``filesystem_attachment_max_files``; unlimited by default,
    ``0`` also means unlimited.
    """
    return _config_limit("filesystem_attachment_max_files", None)


def filesystem_attachment_total_bytes_limit() -> int | None:
    """Max summed bytes of filesystem attachments per session.

    Config key ``filesystem_attachment_max_total_bytes``; unlimited by
    default, ``0`` also means unlimited.
    """
    return _config_limit("filesystem_attachment_max_total_bytes", None)


# One upload request carries the whole multipart body, so this bounds the
# transient spool space a single attachment can cost before the handler runs.
ATTACHMENT_UPLOAD_REQUEST_DEFAULT_BYTES = 2 * 1024**3
# Framing headroom above a file limit so an upload right at the cap fits its
# multipart boundary and headers.
_ATTACHMENT_UPLOAD_MULTIPART_HEADROOM_BYTES = 1024 * 1024
# Hard upper bound for admin-configured per-file attachment caps (100 GiB),
# shared by the PUT /v1/sharing API and Admin settings UI.
MAX_ADMIN_ATTACHMENT_FILE_BYTES = 100 * 1024**3


def attachment_upload_request_limit() -> int | None:
    """Max encoded bytes of one attachment upload request, or ``None``.

    Config key ``attachment_max_upload_bytes``; defaults to 2 GiB, ``0``
    means unlimited. When an admin override sets a finite per-file limit above
    the configured request cap, the request cap expands with multipart headroom
    so the setting takes effect without a restart. An unlimited (``0``)
    per-file override keeps the configured transport request ceiling intact.
    """
    from omnigent.server.sharing_settings import (
        _UnsetType,
        read_attachment_max_file_bytes_override,
    )

    request_limit = _config_limit(
        "attachment_max_upload_bytes", ATTACHMENT_UPLOAD_REQUEST_DEFAULT_BYTES
    )
    override = read_attachment_max_file_bytes_override()
    if isinstance(override, _UnsetType) or override is None or request_limit is None:
        return request_limit
    return max(request_limit, override + _ATTACHMENT_UPLOAD_MULTIPART_HEADROOM_BYTES)


# Default "large" threshold for the archive cleanup: originals at or above
# this size are eligible for purge.
ATTACHMENT_ARCHIVE_CLEANUP_MIN_BYTES_DEFAULT = 10 * 1024**2


# Hard upper bound for admin-configured session retention days (10 years).
MAX_SESSION_RETENTION_DAYS = 3650


def session_retention_days_config_default() -> int:
    """Rolling days kept in the live DB from ``config.yaml``; zero disables it.

    When ``session_retention_days`` is absent and legacy ``session_retention_months``
    is present, logs a warning and treats retention as off (0) rather than silently
    altering a live site's cutoff semantics.
    """
    config = load_server_config()
    if "session_retention_days" not in config:
        if "session_retention_months" in config:
            logger.warning(
                "server config key session_retention_months has been replaced by "
                "session_retention_days and is treated as off (0); configure "
                "session_retention_days with session_archive_dir instead"
            )
        return 0
    raw = config["session_retention_days"]
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        logger.warning(
            "server config session_retention_days=%r is not an integer — treating as off (0)",
            raw,
        )
        return 0
    if raw < 0:
        logger.warning(
            "server config session_retention_days=%d is negative — treating as off (0)",
            raw,
        )
        return 0
    return raw


def session_retention_days() -> int:
    """Effective rolling days kept in the live DB before cold archival.

    Checks the persistent admin override (``<data_dir>/session_retention_days``)
    first, falling back to ``session_retention_days`` in ``config.yaml``.
    Zero disables the sweep.
    """
    from omnigent.server.sharing_settings import read_session_retention_days_override

    override = read_session_retention_days_override()
    if override is not None:
        return override
    return session_retention_days_config_default()


def session_archive_dir() -> Path | None:
    """Configured cold-archive directory from ``config.yaml`` (never web-editable)."""
    config = load_server_config()
    if "session_archive_dir" not in config:
        return None
    raw = config["session_archive_dir"]
    if raw is None:
        return None
    if not isinstance(raw, str):
        logger.warning(
            "server config session_archive_dir=%r is not a string — ignoring",
            raw,
        )
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    return Path(stripped).expanduser()


def session_retention_dry_run() -> bool:
    """Log candidates only; malformed values keep deletion disabled."""
    config = load_server_config()
    if "session_retention_dry_run" not in config:
        return False
    raw = config["session_retention_dry_run"]
    return raw if isinstance(raw, bool) else True


# Hard upper bound for an admin-configured idle auto-archive window (10 years).
MAX_SESSION_AUTO_ARCHIVE_DAYS = 3650


def _auto_archive_days_key(key: str) -> int:
    """Read one idle auto-archive window from ``config.yaml``; ``0`` disables it.

    A malformed or negative value reads as off so a typo can never start
    archiving sessions with an unexpected window.
    """
    config = load_server_config()
    raw = config.get(key)
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        logger.warning("server config %s=%r is not an integer — treating as off (0)", key, raw)
        return 0
    if raw < 0:
        logger.warning("server config %s=%d is negative — treating as off (0)", key, raw)
        return 0
    return min(raw, MAX_SESSION_AUTO_ARCHIVE_DAYS)


def session_auto_archive_days_config_default() -> int:
    """Top-level idle days from ``config.yaml`` before auto-archive; ``0`` disables it."""
    return _auto_archive_days_key("session_auto_archive_days")


def session_auto_archive_child_days_config_default() -> int:
    """Child-session idle days from ``config.yaml``; ``0`` disables that tier."""
    return _auto_archive_days_key("session_auto_archive_child_days")


def session_auto_archive_days() -> int:
    """Effective top-level idle days before auto-archive (admin override, then config).

    Re-read on every sweep, so the Admin page's override or a config edit lands
    without a server restart. ``0`` disables the top-level tier.
    """
    from omnigent.server.sharing_settings import read_session_auto_archive_days_override

    override = read_session_auto_archive_days_override()
    if override is not None:
        return override
    return session_auto_archive_days_config_default()


def session_auto_archive_child_days() -> int:
    """Effective child idle days before auto-archive (admin override, then config)."""
    from omnigent.server.sharing_settings import read_session_auto_archive_child_days_override

    override = read_session_auto_archive_child_days_override()
    if override is not None:
        return override
    return session_auto_archive_child_days_config_default()


def session_auto_archive_dry_run() -> bool:
    """Whether the idle auto-archive sweep only reports what it would archive.

    Config only (``session_auto_archive_dry_run``), never web-editable: a
    malformed value reads as ``True`` so a typo can never start archiving.
    """
    config = load_server_config()
    if "session_auto_archive_dry_run" not in config:
        return False
    raw = config["session_auto_archive_dry_run"]
    if not isinstance(raw, bool):
        logger.warning(
            "server config session_auto_archive_dry_run=%r is not a boolean — treating as on",
            raw,
        )
        return True
    return raw


def attachment_archive_cleanup_days() -> int:
    """Days an archived session must stay archived before big originals go.

    Config key ``attachment_archive_cleanup_days``; ``0`` (default) disables
    the cleanup. Re-read on every sweep, so a config edit lands without a
    server restart.
    """
    return _config_limit("attachment_archive_cleanup_days", 0) or 0


def attachment_archive_cleanup_min_bytes() -> int:
    """Smallest by-path file the archive cleanup may purge.

    Config key ``attachment_archive_cleanup_min_bytes``; defaults to
    :data:`ATTACHMENT_ARCHIVE_CLEANUP_MIN_BYTES_DEFAULT`. This defines
    "large": smaller files are always kept. ``0`` and invalid values also
    use the default, never a smaller threshold.
    """
    return (
        _config_limit(
            "attachment_archive_cleanup_min_bytes",
            ATTACHMENT_ARCHIVE_CLEANUP_MIN_BYTES_DEFAULT,
        )
        or ATTACHMENT_ARCHIVE_CLEANUP_MIN_BYTES_DEFAULT
    )


def attachment_archive_cleanup_dry_run() -> bool:
    """Whether the archive cleanup only logs what it would purge.

    Config key ``attachment_archive_cleanup_dry_run``; default false. A
    present non-bool value falls back to true (dry-run) with a warning.
    """
    raw = load_server_config().get("attachment_archive_cleanup_dry_run")
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    logger.warning(
        "server config attachment_archive_cleanup_dry_run=%r is not a bool — using dry-run",
        raw,
    )
    return True


def attachment_limits() -> dict[str, int | None]:
    """Every attachment size limit the web client should enforce.

    Published verbatim by ``GET /v1/info`` as ``attachment_limits`` (``None``
    = unlimited). All limits are deployment settings read per call. The
    inline per-type defaults come from :mod:`omnigent.runtime.content_resolver`.
    """
    from omnigent.runtime.content_resolver import (
        IMAGE_UNCOMPRESSED_UPLOAD_BYTES,
        MAX_IMAGE_UPLOAD_BYTES,
        MAX_PDF_UPLOAD_BYTES,
        MAX_TEXT_UPLOAD_BYTES,
    )

    return {
        "upload_bytes": attachment_upload_request_limit(),
        "file_bytes": filesystem_attachment_upload_limit(),
        "session_files": filesystem_attachment_file_limit(),
        "session_bytes": filesystem_attachment_total_bytes_limit(),
        "image_bytes": _config_limit("attachment_max_image_bytes", MAX_IMAGE_UPLOAD_BYTES),
        "uncompressed_image_bytes": _config_limit(
            "attachment_max_uncompressed_image_bytes", IMAGE_UNCOMPRESSED_UPLOAD_BYTES
        ),
        "pdf_bytes": _config_limit("attachment_max_pdf_bytes", MAX_PDF_UPLOAD_BYTES),
        "text_bytes": _config_limit("attachment_max_text_bytes", MAX_TEXT_UPLOAD_BYTES),
    }


def filesystem_attachment_denied_extensions() -> frozenset[str]:
    """Extensions a deployment refuses to materialize, beyond the allowlist.

    Config key ``filesystem_attachment_denied_extensions``, a list of
    extensions with or without the leading dot (``[".zip", "docx"]``).
    Lets an operator narrow the built-in allowlist (e.g. deny archives
    while still accepting office documents) without a code change.
    Unparseable entries are skipped rather than failing the upload path.
    """
    raw = load_server_config().get("filesystem_attachment_denied_extensions")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        logger.warning(
            "server config filesystem_attachment_denied_extensions=%r is not a list, ignoring",
            raw,
        )
        return frozenset()
    denied: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            logger.warning(
                "server config filesystem_attachment_denied_extensions entry %r is not a "
                "non-empty string, skipping",
                entry,
            )
            continue
        value = entry.strip().lower()
        denied.add(value if value.startswith(".") else f".{value}")
    return frozenset(denied)


def parse_filesystem_attachment_policy(raw: object) -> FilesystemAttachmentPolicy:
    """Build the filesystem attachment policy from a configured value.

    ``None`` keeps the default extensions. A list replaces them, with or
    without leading dots (``[".gz", "har"]``), and ``[]`` delivers nothing as
    a file. ``"*"``, alone or as a list entry, adds the default extensions and
    every other file that can't be inlined. An unusable value keeps the
    defaults, so a typo cannot turn off attachments that worked before.

    :param raw: The configured value, e.g. ``"*"`` or ``[".zip", ".gz"]``.
    :returns: The policy the upload route applies.
    """
    from omnigent.inner.native_attachments import (
        DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS,
        DEFAULT_FILESYSTEM_ATTACHMENT_POLICY,
        FilesystemAttachmentPolicy,
    )

    if raw is None:
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    entries = [raw] if isinstance(raw, str) else raw
    if not isinstance(entries, list):
        logger.warning(
            "filesystem_attachment_allowed_extensions=%r is not a list, using the defaults",
            raw,
        )
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    extensions: set[str] = set()
    all_types = False
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            logger.warning(
                "filesystem_attachment_allowed_extensions entry %r is not a "
                "non-empty string, skipping",
                entry,
            )
            continue
        value = entry.strip().lower()
        if value == "*":
            all_types = True
            continue
        extension = value if value.startswith(".") else f".{value}"
        if PurePath(f"file{extension}").suffix != extension:
            # Files match on their last extension only, so ".tar.gz" would match nothing.
            logger.warning(
                "filesystem_attachment_allowed_extensions entry %r is not a single "
                "extension such as '.gz', skipping",
                entry,
            )
            continue
        extensions.add(extension)
    if entries and not extensions and not all_types:
        logger.warning(
            "filesystem_attachment_allowed_extensions=%r has no usable entry, using the defaults",
            raw,
        )
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    if all_types:
        extensions |= DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS
    return FilesystemAttachmentPolicy(extensions=frozenset(extensions), all_types=all_types)


def filesystem_attachment_policy() -> FilesystemAttachmentPolicy:
    """Which uploads this deployment delivers through native filesystem tools.

    Config key ``filesystem_attachment_allowed_extensions``; see
    :func:`parse_filesystem_attachment_policy` for the accepted values.
    """
    return parse_filesystem_attachment_policy(
        load_server_config().get("filesystem_attachment_allowed_extensions")
    )


def _branding_section(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``branding:`` mapping, or ``{}`` when absent/not a map."""
    section = config.get("branding")
    return section if isinstance(section, dict) else {}


def _branding_str(section: Mapping[str, Any], key: str) -> str | None:
    """Return a stripped non-empty branding string for *key*, else None."""
    raw = section.get(key)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _branding_heading(section: Mapping[str, Any]) -> str | None:
    """Return the heading, preserving an explicit ``""``; None only when unset."""
    if section.get("heading") is None:
        return None
    return str(section["heading"]).strip()


def _branding_powered_by(section: Mapping[str, Any]) -> bool:
    """Whether to show the "Powered by Omnigent" attribution (default True)."""
    value = section.get("powered_by")
    return True if value is None else bool(value)


LOGO_VARIANTS: tuple[str, ...] = ("main", "loading", "favicon")
BRANDING_ASSETS_DIRNAME = "branding-assets"
BRANDING_ASSET_MAX_BYTES = 5 * 1024 * 1024
BRANDING_ASSET_MAX_DIMENSION = 4096
BRANDING_ASSET_MAX_FRAMES = 128
BRANDING_ASSET_MAX_PIXELS = 16 * 1024 * 1024
BRANDING_ASSET_MAX_DECODED_PIXELS = 64 * 1024 * 1024


@dataclass(frozen=True)
class BrandingAsset:
    path: Path
    media_type: str
    content: bytes


@dataclass(frozen=True)
class BrandingSnapshot:
    """Immutable branding metadata and validated assets for one app instance.

    ``server_name`` names this deployment for clients that list several
    servers (the desktop's server list). It is published in the
    ``/.well-known/omnigent.json`` manifest, not in the ``/v1/info``
    branding block, and has no fallback to ``app_name``.
    """

    app_name: str | None
    heading: str | None
    logo_assets: Mapping[str, BrandingAsset]
    powered_by: bool
    server_name: str | None = None

    def config(self) -> dict[str, Any]:
        """Return the public branding block surfaced by ``GET /v1/info``."""
        return {
            "app_name": self.app_name,
            "heading": self.heading,
            "logos": {
                variant: (f"/v1/branding/logo/{variant}" if variant in self.logo_assets else None)
                for variant in LOGO_VARIANTS
            },
            "powered_by": self.powered_by,
        }

    def logo_asset(self, variant: str = "main") -> BrandingAsset | None:
        """Return the already validated asset for *variant*, if configured."""
        return self.logo_assets.get(variant)


_RASTER_FORMATS = {
    ".gif": ("GIF", "image/gif"),
    ".ico": ("ICO", "image/x-icon"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".jpg": ("JPEG", "image/jpeg"),
    ".png": ("PNG", "image/png"),
    ".webp": ("WEBP", "image/webp"),
}


def _jpeg_ends_at_eof(content: bytes) -> bool:
    if not content.startswith(b"\xff\xd8"):
        return False
    offset = 2
    in_scan = False
    while offset < len(content):
        if in_scan:
            marker_start = content.find(b"\xff", offset)
            if marker_start < 0 or marker_start + 1 >= len(content):
                return False
            offset = marker_start + 1
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset >= len(content):
                return False
            marker = content[offset]
            offset += 1
            if marker == 0x00 or 0xD0 <= marker <= 0xD7:
                continue
            in_scan = False
        else:
            if content[offset] != 0xFF:
                return False
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset >= len(content):
                return False
            marker = content[offset]
            offset += 1

        if marker == 0xD9:
            return offset == len(content)
        if marker in {0x00, 0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            return False
        if offset + 2 > len(content):
            return False
        segment_length = int.from_bytes(content[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(content):
            return False
        offset += segment_length
        in_scan = marker == 0xDA
    return False


def _gif_ends_at_eof(content: bytes) -> bool:
    if len(content) < 13 or content[:6] not in {b"GIF87a", b"GIF89a"}:
        return False
    offset = 13
    packed = content[10]
    if packed & 0x80:
        offset += 3 * (1 << ((packed & 0x07) + 1))

    def skip_sub_blocks(start: int) -> int | None:
        while start < len(content):
            block_size = content[start]
            start += 1
            if block_size == 0:
                return start
            start += block_size
            if start > len(content):
                return None
        return None

    while offset < len(content):
        block_type = content[offset]
        offset += 1
        if block_type == 0x3B:
            return offset == len(content)
        if block_type == 0x21:
            if offset >= len(content):
                return False
            next_offset = skip_sub_blocks(offset + 1)
        elif block_type == 0x2C:
            if offset + 9 > len(content):
                return False
            descriptor_packed = content[offset + 8]
            offset += 9
            if descriptor_packed & 0x80:
                offset += 3 * (1 << ((descriptor_packed & 0x07) + 1))
            if offset >= len(content):
                return False
            next_offset = skip_sub_blocks(offset + 1)
        else:
            return False
        if next_offset is None:
            return False
        offset = next_offset
    return False


def _container_ends_at_eof(image_format: str, content: bytes) -> bool:
    """Reject bytes a decoder would silently ignore after the image container."""
    if image_format == "PNG":
        offset = 8
        while offset + 12 <= len(content):
            length = int.from_bytes(content[offset : offset + 4], "big")
            chunk_type = content[offset + 4 : offset + 8]
            chunk_end = offset + 12 + length
            if chunk_end > len(content):
                return False
            if chunk_type == b"IEND":
                return length == 0 and chunk_end == len(content)
            offset = chunk_end
        return False
    if image_format == "JPEG":
        return _jpeg_ends_at_eof(content)
    if image_format == "GIF":
        return _gif_ends_at_eof(content)
    if image_format == "WEBP":
        return (
            len(content) >= 12
            and content[:4] == b"RIFF"
            and content[8:12] == b"WEBP"
            and int.from_bytes(content[4:8], "little") + 8 == len(content)
        )
    return False


def _valid_frame_shape(width: int, height: int) -> bool:
    return (
        0 < width <= BRANDING_ASSET_MAX_DIMENSION
        and 0 < height <= BRANDING_ASSET_MAX_DIMENSION
        and width * height <= BRANDING_ASSET_MAX_PIXELS
    )


@dataclass(frozen=True)
class _IcoEntry:
    width: int
    height: int
    payload_start: int
    payload_end: int


def _valid_ico(content: bytes) -> bool:
    if len(content) < 6 or content[:4] != b"\x00\x00\x01\x00":
        return False
    image_count = int.from_bytes(content[4:6], "little")
    directory_end = 6 + image_count * 16
    if image_count <= 0 or image_count > BRANDING_ASSET_MAX_FRAMES or directory_end > len(content):
        return False

    entries: list[_IcoEntry] = []
    for index in range(image_count):
        entry = 6 + index * 16
        width = content[entry] or 256
        height = content[entry + 1] or 256
        color_count = content[entry + 2]
        reserved = content[entry + 3]
        planes = int.from_bytes(content[entry + 4 : entry + 6], "little")
        bit_count = int.from_bytes(content[entry + 6 : entry + 8], "little")
        payload_size = int.from_bytes(content[entry + 8 : entry + 12], "little")
        payload_start = int.from_bytes(content[entry + 12 : entry + 16], "little")
        payload_end = payload_start + payload_size
        if (
            color_count != 0
            or reserved != 0
            or planes not in {0, 1}
            or bit_count not in {0, 32}
            or not _valid_frame_shape(width, height)
            or payload_size <= 0
            or payload_start < directory_end
            or payload_end > len(content)
        ):
            return False
        entries.append(_IcoEntry(width, height, payload_start, payload_end))

    cursor = directory_end
    for entry in sorted(entries, key=lambda item: item.payload_start):
        if entry.payload_start != cursor:
            return False
        cursor = entry.payload_end
    if cursor != len(content):
        return False

    decoded_pixels = 0
    for entry in entries:
        payload = content[entry.payload_start : entry.payload_end]
        if not payload.startswith(b"\x89PNG\r\n\x1a\n") or not _container_ends_at_eof(
            "PNG", payload
        ):
            return False
        with Image.open(BytesIO(payload)) as image:
            if (
                image.format != "PNG"
                or image.size != (entry.width, entry.height)
                or int(getattr(image, "n_frames", 1)) != 1
            ):
                return False
            image.verify()
        with Image.open(BytesIO(payload)) as image:
            image.load()
        decoded_pixels += entry.width * entry.height
        if decoded_pixels > BRANDING_ASSET_MAX_DECODED_PIXELS:
            return False
    return True


def _raster_media_type(path: Path, content: bytes) -> str | None:
    expected = _RASTER_FORMATS.get(path.suffix.lower())
    if expected is None:
        return None
    expected_format, media_type = expected
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            if expected_format == "ICO":
                return media_type if _valid_ico(content) else None
            with Image.open(BytesIO(content)) as image:
                if image.format != expected_format or not _valid_frame_shape(*image.size):
                    return None
                frame_count = int(getattr(image, "n_frames", 1))
                if (
                    frame_count <= 0
                    or frame_count > BRANDING_ASSET_MAX_FRAMES
                    or image.width * image.height * frame_count > BRANDING_ASSET_MAX_DECODED_PIXELS
                ):
                    return None
                image.verify()
            with Image.open(BytesIO(content)) as image:
                decoded_pixels = 0
                for decoded_frames, frame in enumerate(ImageSequence.Iterator(image), start=1):
                    if not _valid_frame_shape(*frame.size):
                        return None
                    decoded_pixels += frame.width * frame.height
                    if (
                        decoded_frames > BRANDING_ASSET_MAX_FRAMES
                        or decoded_pixels > BRANDING_ASSET_MAX_DECODED_PIXELS
                    ):
                        return None
                    frame.load()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
    ):
        return None
    return media_type if _container_ends_at_eof(expected_format, content) else None


def _validated_image(path: Path) -> BrandingAsset | None:
    try:
        size = path.stat().st_size
        if size <= 0 or size > BRANDING_ASSET_MAX_BYTES:
            return None
        content = path.read_bytes()
    except OSError:
        return None
    if len(content) != size:
        return None
    media_type = _raster_media_type(path, content)
    if media_type is None:
        return None
    return BrandingAsset(path=path, media_type=media_type, content=content)


def _branding_assets_dir() -> Path:
    """Return the dedicated branding-assets directory for the resolved config."""
    config_path = resolve_config_path()
    config_dir = config_path.parent if config_path is not None else resolve_data_dir()
    return config_dir / BRANDING_ASSETS_DIRNAME


def _resolve_branding_asset(
    name: str,
    *,
    assets_dir: Path,
    validated_assets: dict[Path, BrandingAsset | None],
) -> BrandingAsset | None:
    """Resolve a validated image below the dedicated branding-assets directory."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        logger.warning("branding.logo %r escapes %s — ignoring", name, assets_dir)
        return None
    if assets_dir.is_symlink():
        logger.warning("branding assets directory %s is a symlink — ignoring", assets_dir)
        return None
    try:
        assets_root = assets_dir.resolve(strict=True)
        path = assets_root.joinpath(relative)
        for parent in (path, *path.parents):
            if parent == assets_root.parent:
                break
            if parent.is_symlink():
                logger.warning("branding.logo %r traverses a symlink — ignoring", name)
                return None
        resolved = path.resolve(strict=True)
        resolved.relative_to(assets_root)
    except (FileNotFoundError, OSError, ValueError):
        logger.warning(
            "branding.logo %r is outside or missing from %s — ignoring", name, assets_dir
        )
        return None
    if not resolved.is_file():
        return None
    if resolved in validated_assets:
        return validated_assets[resolved]
    asset = validated_assets[resolved] = _validated_image(resolved)
    if asset is None:
        logger.warning("branding.logo %r is not a supported image — ignoring", name)
        return None
    return asset


def _branding_logo_names(section: Mapping[str, Any]) -> dict[str, str]:
    """Map logo variant to filename from ``branding.logo`` (a bare string sets ``main``)."""
    raw = section.get("logo")
    if isinstance(raw, str):
        name = raw.strip()
        return {"main": name} if name else {}
    if isinstance(raw, dict):
        names: dict[str, str] = {}
        for variant in LOGO_VARIANTS:
            value = raw.get(variant)
            if isinstance(value, str) and value.strip():
                names[variant] = value.strip()
        return names
    return {}


def load_branding_snapshot(config: Mapping[str, Any] | None = None) -> BrandingSnapshot:
    """Load and validate branding once for a single application instance."""
    loaded_config = load_server_config() if config is None else config
    section = _branding_section(loaded_config)
    assets_dir = _branding_assets_dir()
    validated_assets: dict[Path, BrandingAsset | None] = {}
    logo_assets: dict[str, BrandingAsset] = {}
    for variant, name in _branding_logo_names(section).items():
        asset = _resolve_branding_asset(
            name,
            assets_dir=assets_dir,
            validated_assets=validated_assets,
        )
        if asset is not None:
            logo_assets[variant] = asset
    return BrandingSnapshot(
        app_name=_branding_str(section, "app_name"),
        heading=_branding_heading(section),
        logo_assets=MappingProxyType(logo_assets),
        powered_by=_branding_powered_by(section),
        server_name=_branding_str(section, "server_name"),
    )


def branding_logo_asset(variant: str = "main") -> BrandingAsset | None:
    """Resolve the configured, validated image asset for *variant*."""
    return load_branding_snapshot().logo_asset(variant)


def branding_config() -> dict[str, Any]:
    """Branding block surfaced by ``GET /v1/info`` for the web UI."""
    return load_branding_snapshot().config()


def read_only_code_hosts(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Host patterns whose pull requests this server serves read-only.

    :param config: Loaded server config with the optional ``read_only_code_hosts`` key, a
        list of host names where ``*`` matches any run of characters, such as
        ``["*.code.example.com"]``. Their pull requests can be read, but they offer no write
        capabilities and the server refuses their writes. A URL or a path isn't a host name
        and is ignored.
    """
    from omnigent.server.read_only_code_hosts import is_host_pattern, parse_patterns

    raw = config.get("read_only_code_hosts")
    if "read_only_code_hosts" in config and not isinstance(raw, list):
        logger.warning("server config read_only_code_hosts=%r is not a list, ignoring", raw)
        return ()
    for entry in raw or ():
        if not is_host_pattern(entry):
            logger.warning(
                "server config read_only_code_hosts entry %r is not a host name, such as "
                "code.example.com, ignoring",
                entry,
            )
    return parse_patterns(raw)
