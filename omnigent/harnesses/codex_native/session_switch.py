"""Native, single-input provider moves for a verified CX session.

The owner supplies the live instance check and the local CLI transport. Neither a
model override nor a saved configuration can construct an explicit picker action.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    bridge_dir_for_codex_home,
    codex_auto_compact_token_limit,
)


class SwitchRefused(RuntimeError):
    """The caller must leave the original thread intact."""


def _result(envelope: object) -> object:
    if (
        not isinstance(envelope, dict)
        or envelope.get("ok") is not True
        or envelope.get("error") is not None
    ):
        raise SwitchRefused("The local router refused the model change.")
    return envelope.get("result")


def matches_saved_alias(bridge_dir: Path, thread: str, model: str, provider: str) -> bool:
    from omnigent.harnesses.codex_native.local_route_guard import read_routed_namespace_binding

    binding = read_routed_namespace_binding(bridge_dir)
    return bool(
        binding
        and binding.kind == "alias"
        and binding.pick == model
        and binding.namespace == model.partition("/")[0]
        and binding.target == provider
        and binding.harness == "codex-native"
        and binding.thread_id == thread
        and binding.binding_ref
    )


@dataclass(frozen=True)
class PickerIntent:
    """A deliberate selection paired with its first full user delivery."""

    session_id: str
    thread_id: str
    input_id: str
    attempt_id: str
    source_provider: str
    previous_model: str
    model: str

    def matches(self, state: CodexNativeBridgeState, attributes: Mapping[str, object]) -> bool:
        return bool(
            self.session_id
            and self.thread_id
            and self.input_id
            and self.attempt_id
            and self.session_id == state.session_id
            and self.thread_id == state.thread_id
            and self.input_id == attributes.get("input_stable_id")
            and self.attempt_id == attributes.get("delivery_attempt_id")
        )


@dataclass
class ProviderSwitch:
    """One picker action. Access only under the owning executor's injection lock."""

    intent: PickerIntent
    invoke: Callable[..., Awaitable[object]]
    verify_instance: Callable[[CodexNativeBridgeState, CodexAppServerClient], bool]
    metadata: Mapping[str, str] = field(default_factory=dict)
    consumed: bool = field(default=False, init=False)
    pending: Literal["settings", "delivery", "rollback"] | None = field(default=None, init=False)
    turn_id: str | None = field(default=None, init=False)
    previous_seen: float | None = None
    verify_history: bool = False
    expected_last_turn: str | None = None
    target_history: Callable[[str], Awaitable[str | None]] | None = None
    wire_model: str | None = None
    effort: str | None = None
    previous_effort: str | None = None
    reset_effort: bool = False

    @property
    def unresolved(self) -> bool:
        return self.pending is not None

    def require_current(self, state: CodexNativeBridgeState, client: CodexAppServerClient) -> None:
        if (
            self.intent.session_id != state.session_id
            or self.intent.thread_id != state.thread_id
            or not self.verify_instance(state, client)
        ):
            raise SwitchRefused("Cannot verify the original Codex instance.")

    async def _binding(self) -> dict[str, object]:
        rows = _result(
            await self.invoke("cxrouter", "threads", "--thread", self.intent.thread_id, "--json")
        )
        if isinstance(rows, list) and len(rows) == 1:
            row = rows[0]
            if (
                isinstance(row, dict)
                and row.get("thread_id") == self.intent.thread_id
                and (row.get("accepted") == 1 or row.get("seeded") == 1)
            ):
                return row
        raise SwitchRefused("Cannot verify the current provider binding.")

    async def consume(
        self,
        state: CodexNativeBridgeState,
        client: CodexAppServerClient,
        attributes: Mapping[str, object],
    ) -> dict[str, str]:
        """Exchange once, after matching the delivery. Never retain the returned marker."""
        pick = self.intent
        if self.consumed or not pick.matches(state, attributes) or state.active_turn_id:
            raise SwitchRefused("The model selection belongs to a different or completed input.")
        self.require_current(state, client)
        target, _, model = pick.model.partition("/")
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", target)
            or not re.fullmatch(r"[^/\s\x00-\x1f\x7f]+", model)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", pick.source_provider)
            or not re.fullmatch(r"([^/]+/)?[^/\s\x00-\x1f\x7f]+", pick.previous_model)
            or (
                "/" in pick.previous_model
                and pick.previous_model.partition("/")[0] not in {"cxrouter", pick.source_provider}
                and not matches_saved_alias(
                    bridge_dir_for_codex_home(Path(state.codex_home)),
                    state.thread_id,
                    pick.previous_model,
                    pick.source_provider,
                )
            )
            or "cxrouter_choice_id" in self.metadata
        ):
            raise SwitchRefused("Select a fully qualified provider and model.")
        self.consumed = True
        if self.verify_history:
            await self._check_history(state, client, self.expected_last_turn)
        before = await self._binding()
        if before.get("route") != pick.source_provider:
            raise SwitchRefused("The serving provider changed. Select the model again.")
        seen = before.get("last_seen")
        if isinstance(seen, (int, float)) and not isinstance(seen, bool) and math.isfinite(seen):
            self.previous_seen = seen
        elif self.verify_history or target in ("cxrouter", pick.source_provider):
            raise SwitchRefused("The original route revision could not be verified.")
        self.require_current(state, client)
        result = _result(
            await self.invoke(
                "cxrouter",
                "select-model",
                "--thread",
                pick.thread_id,
                "--from-provider",
                pick.source_provider,
                "--model",
                pick.model,
                "--json",
            )
        )
        if (
            isinstance(result, dict)
            and result.get("pending") is True
            and result.get("model") != pick.model
        ):
            # Only a current host-catalog alias may explain a different
            # provider. Never accept a changed bare model or Auto substitution.
            canonical = result.get("model")
            if (
                not isinstance(canonical, str)
                or target == "cxrouter"
                or canonical.partition("/")[2] != model
            ):
                raise SwitchRefused("The selected model changed.")
            catalog = _result(
                await self.invoke(
                    "router",
                    "cx",
                    "catalog",
                    "--zone",
                    "omnigent",
                    "--harness",
                    "codex-native",
                    "--json",
                )
            )
            aliases = catalog.get("aliases") if isinstance(catalog, dict) else None
            alias = aliases.get(target) if isinstance(aliases, dict) else None
            if not (
                isinstance(alias, dict)
                and alias.get("alias") == target
                and alias.get("status") == "active"
                and alias.get("eligible") is True
                and alias.get("target") == canonical.partition("/")[0]
                and alias.get("target") != "cxrouter"
            ):
                raise SwitchRefused("The provider alias could not be verified.")
            self.wire_model = canonical
        if (
            isinstance(result, dict)
            and result.get("pending") is True
            and result.get("model") == (self.wire_model or pick.model)
        ):
            patch = result.get("responsesapiClientMetadataPatch")
            if isinstance(patch, dict) and set(patch) == {"cxrouter_choice_id"}:
                marker = patch["cxrouter_choice_id"]
                if isinstance(marker, str) and re.fullmatch("[0-9a-f]{32}", marker):
                    wire_model = self.wire_model or pick.model
                    if self.target_history and wire_model.partition("/")[0] not in (
                        "cxrouter",
                        pick.source_provider,
                    ):
                        expected = await self.target_history(wire_model)
                        self.require_current(state, client)
                        if expected and expected != self.expected_last_turn:
                            await self._check_history(state, client, expected)
                    return {**self.metadata, "cxrouter_choice_id": marker}
        raise SwitchRefused("The router did not authorize the selected model.")

    async def _check_history(
        self, state: CodexNativeBridgeState, client: CodexAppServerClient, expected: str | None
    ) -> None:
        prior = expected or state.last_terminal_turn_id
        if (
            not prior
            or state.last_terminal_turn_id not in (None, prior)
            or (state.last_terminal_turn_id and state.last_terminal_outcome != "completed")
        ):
            raise SwitchRefused("The previous Codex turn could not be verified.")
        reply = await client.request(
            "thread/read", {"threadId": self.intent.thread_id, "includeTurns": True}
        )
        data = reply.get("result")
        thread = data.get("thread") if isinstance(data, dict) else None
        turns = (
            thread.get("turns")
            if isinstance(thread, dict) and thread.get("id") == self.intent.thread_id
            else None
        )
        last = turns[-1] if isinstance(turns, list) and turns else None
        if (
            not isinstance(last, dict)
            or last.get("id") != prior
            or last.get("status") != "completed"
        ):
            raise SwitchRefused("The original Codex thread history could not be verified.")
        self.require_current(state, client)

    async def restore(self, state: CodexNativeBridgeState, client: CodexAppServerClient) -> None:
        """Restore after unsent or rejected input. A lost ACK leaves rollback pending."""
        self.pending = "rollback"
        self.require_current(state, client)
        response = await client.request(
            "thread/settings/update",
            {
                "threadId": self.intent.thread_id,
                "model": self.intent.previous_model,
                **({"effort": self.previous_effort} if self.previous_effort else {}),
            },
        )
        if "result" not in response:
            raise SwitchRefused("The previous model could not be confirmed.")
        self.pending = None

    async def reconcile(
        self,
        state: CodexNativeBridgeState,
        client: CodexAppServerClient,
        check_idle: Callable[[], None],
    ) -> str | None:
        """Read the latest native receipt. Never infer completion from the start ACK."""
        if not self.unresolved or state.active_turn_id:
            return None
        check_idle()
        if self.pending in {"settings", "rollback"}:
            # No user input was submitted, or Codex definitively rejected it.
            # A lost settings ACK has no userMessage receipt to wait for.
            if (await self._binding()).get("route") == self.intent.source_provider:
                check_idle()
                await self.restore(state, client)
            return None
        reply = await client.request(
            "thread/read", {"threadId": state.thread_id, "includeTurns": True}
        )
        result = reply.get("result")
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict) or thread.get("id") != state.thread_id:
            return None
        turns = thread.get("turns")
        if not isinstance(turns, list) or not turns or not isinstance(turns[-1], dict):
            return None
        turn = turns[-1]
        turn_id = turn.get("id")
        items = turn.get("items")
        if (
            not isinstance(turn_id, str)
            or not turn_id
            or (self.turn_id and self.turn_id != turn_id)
            or (
                state.input_turn_id == turn_id
                and state.input_id
                and state.input_id != self.intent.input_id
            )
            or not isinstance(items, list)
            or not any(
                isinstance(item, dict)
                and item.get("type") == "userMessage"
                and isinstance(item.get("id"), str)
                and item["id"]
                and item.get("clientId") == self.intent.attempt_id
                for item in items
            )
        ):
            return None
        # Receipt of the input is independent of the model/pin outcome.
        check_idle()
        self.turn_id = turn_id
        if turn.get("status") in ("failed", "interrupted"):
            if (await self._binding()).get("route") != self.intent.source_provider:
                return None
            check_idle()
            await self.restore(state, client)
            return None
        if turn.get("status") != "completed":
            return None
        reported_model = turn.get("model")
        if reported_model is not None and reported_model != (self.wire_model or self.intent.model):
            return None
        row = await self._binding()
        check_idle()
        target = (self.wire_model or self.intent.model).partition("/")[0]
        automatic = target == "cxrouter"
        route = row.get("route")
        seen = row.get("last_seen")
        if (
            row.get("accepted") != 1
            or not isinstance(route, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", route)
            or route in {"cxrouter", "unresolved"}
            or (not automatic and route != target)
            or row.get("pinned") != int(not automatic)
            or (
                self.previous_seen is not None
                and (
                    not isinstance(seen, (int, float))
                    or isinstance(seen, bool)
                    or not math.isfinite(seen)
                    or seen <= self.previous_seen
                )
            )
            or (
                (automatic or target == self.intent.source_provider) and self.previous_seen is None
            )
        ):
            return None
        return self.intent.model


@dataclass(frozen=True)
class CompletionScope:
    """Trusted pre-turn baseline and current route identity for a native thread."""

    host: str
    policy_revision: str
    publication_revision: str
    sequence: int
    thread_id: str
    model: str
    identities: Mapping[str, str]
    registered_pools: Mapping[str, str] | None = None

    def completed_provider(
        self, snapshot: Mapping[str, object], *, now: float, status: str
    ) -> str | None:
        """Consume a validated read_completion_observations snapshot, never a launch prediction."""
        if (
            status != "completed"
            or not self.thread_id
            or not self.host
            or not self.policy_revision
            or not self.publication_revision
        ):
            return None
        revisions = {
            "policy_revision": self.policy_revision,
            "publication_revision": self.publication_revision,
        }
        rows = snapshot.get("rows")
        sequence = snapshot.get("sequence")
        identities = snapshot.get("route_identities")
        if (
            snapshot.get("schema") != "collab.cx-completion/1"
            or snapshot.get("version") != 1
            or snapshot.get("host") != self.host
            or type(sequence) is not int
            or not isinstance(rows, list)
            or not isinstance(identities, dict)
            or any(snapshot.get(k) != v for k, v in revisions.items())
        ):
            return None
        key = hashlib.sha256(self.thread_id.encode()).hexdigest()
        matches = [row for row in rows if isinstance(row, dict) and row.get("thread_key") == key]
        if len(matches) != 1:
            return None
        row = matches[0]
        provider = row.get("provider_id")
        generation = row.get("identity_generation")
        namespace, _, model = self.model.partition("/")
        if (
            not isinstance(provider, str)
            or not provider
            or namespace not in ("cxrouter", provider)
            or not model
            or row.get("canonical_model") != model
            or row.get("attribution_state") != "verified"
            or not generation
            or generation != self.identities.get(provider)
            or generation != identities.get(provider)
            or any(row.get(k) != v for k, v in revisions.items())
            or type(row.get("sequence")) is not int
            or not self.sequence < row["sequence"] <= sequence
            or type(row.get("accepted_at")) is not int
            or type(row.get("expires_at")) is not int
            or not row["accepted_at"] <= now < row["expires_at"]
        ):
            return None
        if self.registered_pools is not None:
            expected_pool = self.registered_pools.get(provider)
            if not expected_pool or row.get("pool_id") != expected_pool:
                return None
        return provider

    async def refresh(
        self,
        snapshot: Mapping[str, object],
        *,
        now: float,
        status: str,
        config: Mapping[str, object],
        fetch: Callable[[str, dict[str, str]], Awaitable[object]],
    ) -> dict[str, int] | None:
        """Build settings for a subsequent verified idle resume, without mutating a live thread."""
        provider = self.completed_provider(snapshot, now=now, status=status)
        if provider is None:
            return None
        catalog = await fetch(
            "/codex/omnigent/models",
            {
                "x-codex-turn-metadata": json.dumps({"thread_id": self.thread_id}),
            },
        )
        rows = catalog.get("models") if isinstance(catalog, dict) else None
        if not isinstance(rows, list):
            return None
        slug = provider + "/" + self.model.partition("/")[2]
        matching = [row for row in rows if isinstance(row, dict) and row.get("slug") == slug]
        if len(matching) != 1:
            return None
        entry = matching[0]
        window = config.get("model_context_window", entry.get("context_window"))
        maximum = entry.get("max_context_window")
        # Codex defaults to 95 percent when a scoped upstream omits this field.
        entry = {"effective_context_window_percent": 95, **entry}
        percent = entry["effective_context_window_percent"]
        if (
            type(window) is not int
            or window <= 0
            or type(percent) is not int
            or not 0 < percent <= 100
        ):
            return None
        if type(maximum) is int and maximum > 0:
            window = min(window, maximum)
        limit = codex_auto_compact_token_limit(
            config, entry, effective_context_window=window * percent // 100
        )
        if limit is None:
            return None
        return {"model_context_window": window, "model_auto_compact_token_limit": limit}
