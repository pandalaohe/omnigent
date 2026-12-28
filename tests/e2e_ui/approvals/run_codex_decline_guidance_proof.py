"""Isolated parent-to-child guided decline through a real runner and Codex.

Invoke with the checkout's Python (`-I`) and `--codex` pointing to the verified CLI.
The only scripted peer is the loopback Responses model. Temporary profiles, runtime
logs, sessions and repositories are removed when the script exits.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import http.server
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CHECKOUT = Path(__file__).resolve().parents[3]
OWNER = "local"  # The sole identity in each fresh, loopback-only runtime.
PROVIDER_NAME = "proof-loopback"
PARENT_MODEL = "mock-proof-parent"
CHILD_MODEL = "mock-proof-child"
START_MARKER = "Begin the disposable approval proof."
LATER_MARKER = "This is a later independent input for the proof."
DECLINE_REASON = "The proposed command is disallowed in this proof."
NEXT_STEP = "Continue the disposable proof at checkpoint G17."
GUIDANCE = f"Reason: {DECLINE_REASON}\nNext step: {NEXT_STEP}"
PRIVATE_REASON = "Private decision record A42."
OFFER_PREFIX = "[System: approval offered. "
GUIDANCE_PREFIX = "[System: approval #"
DENIED_COMMAND = "printf blocked > denied.txt"
VERIFY_COMMAND = "test -d .git && printf verified > verified.txt"
NATIVE_ID = re.compile(r"(?:conv_|elicit_)?[a-f0-9]{32}")
DEADLINE = 100.0
UNIX_PATH_LIMIT = 103


class ProofFailure(Exception):
    """A fixed, content-free reason for a failed proof phase."""


def require(condition: object, code: str) -> None:
    if not condition:
        raise ProofFailure(code)


def evidence(phase: str, **fields: str | int | bool) -> None:
    print(json.dumps({"phase": phase, **fields}), flush=True)


def check_socket_path(path: Path, root: Path) -> None:
    require(path.resolve().is_relative_to(root.resolve()), "socket_outside_fixture")
    require(
        max(len(os.fsencode(path)), len(os.fsencode(path.resolve()))) <= UNIX_PATH_LIMIT,
        "fixture_unix_socket_path_too_long",
    )


def response_payload(
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    namespace: str | None = None,
) -> bytes:
    """Emit a real Responses streaming function call, including its namespace."""
    item = {
        "type": "function_call",
        "id": f"fc-{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }
    if namespace is not None:
        item["namespace"] = namespace
    response_id = f"resp-{call_id}"
    events = (
        ("response.created", {"response": {"id": response_id}}),
        (
            "response.output_item.added",
            {"output_index": 0, "item": {**item, "arguments": "", "status": "in_progress"}},
        ),
        (
            "response.function_call_arguments.delta",
            {"output_index": 0, "item_id": item["id"], "delta": item["arguments"]},
        ),
        (
            "response.function_call_arguments.done",
            {"output_index": 0, "item_id": item["id"], "arguments": item["arguments"]},
        ),
        ("response.output_item.done", {"output_index": 0, "item": item}),
        (
            "response.completed",
            {
                "response": {
                    "id": response_id,
                    "status": "completed",
                    "output": [item],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                }
            },
        ),
    )
    return "".join(
        f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n" for kind, data in events
    ).encode()


def model_functions(body: dict[str, Any]) -> set[tuple[str, str | None]]:
    functions = set()
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if tool.get("type") == "namespace" and name == "mcp__omnigent":
            functions.update(
                (member["name"], name)
                for member in tool.get("tools") or []
                if isinstance(member, dict)
                and member.get("type") in {None, "function"}
                and isinstance(member.get("name"), str)
            )
        if tool.get("type") == "function" and isinstance(name, str):
            namespace = tool.get("namespace")
            if namespace is None or namespace == "mcp__omnigent":
                functions.add((name, namespace))
    return functions


def model_input(body: dict[str, Any]) -> list[dict[str, Any]]:
    items = body.get("input", [])
    # A convenience string in the Responses API lacks explicit role framing.
    # It cannot name a proof actor or authorize fixture actions.
    if isinstance(items, str):
        return []
    require(
        isinstance(items, list) and all(isinstance(item, dict) for item in items),
        "invalid_responses_input_format",
    )
    return items


def model_user_texts(items: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for item in items:
        if item.get("role") != "user":
            continue
        # Preserve every user boundary so an unrecognized echo cannot expose an older marker.
        texts.append("")
        if item.get("type") not in {None, "message"}:
            continue
        content = item.get("content")
        if isinstance(content, str):
            texts[-1] = content
        elif isinstance(content, list) and len(content) == 1:
            part = content[0]
            if (
                isinstance(part, dict)
                and part.get("type") in {None, "input_text", "text"}
                and isinstance(part.get("text"), str)
            ):
                texts[-1] = part["text"]
    return texts


def request_shape(body: dict[str, Any], parent: str | None, child: str | None) -> dict[str, int]:
    """Record fixed categories only. These diagnostics never establish eligibility."""
    key = body.get("prompt_cache_key")
    valid = isinstance(key, str) and bool(key)
    tools = body.get("tools")
    declarations = tools if isinstance(tools, list) else []
    row: dict[str, int] = {
        "tools_absent": "tools" not in body,
        "tools_null": "tools" in body and tools is None,
        "tools_empty": tools == [],
        "tools_present": bool(declarations),
        "tool_count": min(len(declarations), 128),
        "key_present": valid,
        "parent_bound": bool(parent),
        "child_bound": bool(child),
        "parent_match": valid and key == parent,
        "child_match": valid and key == child,
        "mismatch": valid and key not in (parent, child),
        "shared": bool(parent) and parent == child,
        "first_command": False,
        "second_command": False,
        "bare": False,
        "functions_group": False,
        "mcp_group": False,
        "other_group": False,
    }

    def scan(group: list[Any], scope: object = None, depth: int = 0) -> None:
        for tool in group[:256]:
            if not isinstance(tool, dict):
                continue
            name = tool.get("name")
            namespace = tool.get("namespace") or scope
            if name in ("exec_command", "shell_command"):
                row["first_command" if name == "exec_command" else "second_command"] = True
                if namespace is None:
                    row["bare"] = True
                elif namespace == "functions":
                    row["functions_group"] = True
                elif namespace == "mcp__omnigent":
                    row["mcp_group"] = True
                else:
                    row["other_group"] = True
            if depth < 3:
                for field_name in ("tools", "functions"):
                    members = tool.get(field_name)
                    if isinstance(members, list):
                        scan(members, name or field_name, depth + 1)
                if isinstance(tool.get("function"), dict):
                    scan([tool["function"]], namespace, depth + 1)

    scan(declarations)
    try:
        row["eligible_function"] = bool(
            model_functions({"tools": declarations})
            & {("exec_command", None), ("shell_command", None)}
        )
        items = model_input(body)
        texts = [s.strip() for s in model_user_texts(items)]
    except (ProofFailure, TypeError):
        # Malformed auxiliary input must not change the classifier's early returns.
        row["invalid_structure"] = True
        return row
    parts: list[str] = []
    embedded = False
    for item in items:
        if item.get("role") != "user":
            continue
        content = item.get("content")
        parts = [content.strip()] if isinstance(content, str) else []
        if isinstance(content, list):
            parts = [
                part["text"].strip()
                for part in content
                if isinstance(part, dict)
                and part.get("type") in (None, "input_text", "text")
                and isinstance(part.get("text"), str)
            ]
        embedded |= any(START_MARKER in s and s != START_MARKER for s in parts)
    row.update(
        users=min(len(texts), 64),
        exact=START_MARKER in texts,
        embedded=embedded,
        last_empty=bool(texts) and not texts[-1],
        last_exact=bool(texts) and texts[-1] == START_MARKER,
        last_parts=min(len(parts), 64),
        part_empty=bool(parts) and not parts[-1],
        last_part_exact=bool(parts) and parts[-1] == START_MARKER,
    )
    return row


def result_objects(value: object, depth: int = 0) -> Iterator[dict[str, Any]]:
    """Inspect MCP's JSON/text containers in memory and keep only the expected fields."""
    if depth >= 5:
        return
    if isinstance(value, dict):
        yield value
        for key in ("result", "content", "structuredContent", "text"):
            yield from result_objects(value.get(key), depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from result_objects(item, depth + 1)
    elif isinstance(value, str):
        with contextlib.suppress(ValueError):
            yield from result_objects(json.loads(value), depth + 1)


def call_output(items: list[dict[str, Any]], call_id: str) -> object:
    matches = [
        item
        for item in items
        if item.get("type") == "function_call_output" and item.get("call_id") == call_id
    ]
    if not matches:
        return None
    require(
        len(matches) == 1 and matches[0].get("output") is not None,
        "invalid_exact_tool_result_format",
    )
    return matches[0]["output"]


def expected_action(action: object) -> bool:
    if action == DENIED_COMMAND:
        return True
    if not isinstance(action, str):
        return False
    return any(
        action == shlex.join([shell, flag, DENIED_COMMAND])
        for shell in ("/bin/zsh", "/bin/bash", "/bin/sh")
        for flag in ("-lc", "-c")
    )


def bound_thread(home: Path, store: Any, session: str) -> str | None:
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
        read_bridge_state,
    )

    conversation = store.get_conversation(session)
    require(conversation is not None and conversation.id == session, "fixture_session_missing")
    bridge_id = conversation.labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY) or session
    bridge = (
        home / ".omnigent" / "codex-native" / hashlib.sha256(bridge_id.encode()).hexdigest()[:32]
    )
    state = read_bridge_state(bridge)
    if state is None:
        return None
    require(state.session_id == session, "wrong_native_bridge_owner")
    return state.thread_id


def notice_data(text: str, prefix: str, error: str) -> dict[str, Any]:
    try:
        _, payload = text[text.index(prefix) :].split("\n", 1)
        value, end = json.JSONDecoder().raw_decode(payload.lstrip())
    except (ValueError, IndexError) as exc:
        raise ProofFailure(error) from exc
    require(isinstance(value, dict), error)
    require(payload.lstrip()[end:].strip() == ("]" if prefix == OFFER_PREFIX else ""), error)
    return value


@dataclass
class ModelGate:
    phase: str
    reply: bytes
    facts: dict[str, Any] = field(default_factory=dict)
    status: int = 200
    release: threading.Event = field(default_factory=threading.Event)


class Model(http.server.ThreadingHTTPServer):
    """A disposable Responses provider. Keep phase data, never request transcripts."""

    def __init__(self, outcome: str) -> None:
        super().__init__(("127.0.0.1", 0), ModelHandler)
        self.outcome = outcome
        self.child: str | None = None
        self.start_prefix: str | None = None
        self.threads: Callable[[], tuple[str | None, str | None]] = lambda: (None, None)
        self.elicitation: str | None = None
        self.loop = asyncio.get_running_loop()
        self.gates: asyncio.Queue[ModelGate] = asyncio.Queue()
        self.command_response_sent = asyncio.Event()
        self.failed = asyncio.Event()
        self.waiting: dict[str, ModelGate] = {}
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.seen: set[str] = set()
        self.error: str | None = None
        self.phases: dict[str, int] = {}
        self.observations: list[dict[str, int]] = []
        self.first_result_ns: int | None = None
        self.provider_posts = 0
        self.rejected_proxy_requests = 0
        self.denied_calls = 0
        self.answer_calls = 0
        self.guidance_requests = 0

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def classify(self, body: dict[str, Any]) -> ModelGate:
        # Never cache a binding across requests, even for title and summary traffic.
        parent, child = self.threads()
        row = request_shape(body, parent, child)
        if len(self.observations) < 32:
            self.observations.append(row)
        try:
            gate = self._classify(body, parent, child, row)
        except ProofFailure:
            row["rejected"] = True
            raise
        row[gate.phase] = True
        return gate

    def check_delivery(self, gate: ModelGate, body: dict[str, Any]) -> None:
        # A scripted reply may have waited behind a card or a receipt barrier.
        if gate.phase not in {"request_command", "offered", "command_declined", "guided"}:
            return
        parent, child = self.threads()
        expected = parent if gate.phase == "offered" else child
        require(
            bool(expected) and parent != child and body.get("prompt_cache_key") == expected,
            "native_actor_changed_before_delivery",
        )

    def _classify(
        self, body: dict[str, Any], parent: str | None, child: str | None, row: dict[str, int]
    ) -> ModelGate:
        from tests.e2e._codex_loopback_resume import sse_text_response

        done = sse_text_response("The disposable proof step ended.")

        def inert(reason: str) -> ModelGate:
            row["inert_" + reason] = True
            return ModelGate("auxiliary", done)

        tools = body.get("tools")
        key = body.get("prompt_cache_key")
        if not tools or not isinstance(key, str) or not key:
            return inert("no_tools" if not tools else "no_key")
        require(isinstance(tools, list), "invalid_native_tool_collection")
        require(parent is None or parent != child, "ambiguous_native_thread")
        if key not in (parent, child):
            return inert("unmatched")
        items = model_input(body)
        texts = [text.strip() for text in model_user_texts(items)]
        # The server prepends the disposable parent's standing line only to the
        # first child message. Compare the entire wire sequence, never a suffix.
        last_user = next((item for item in reversed(items) if item.get("role") == "user"), None)
        seeded_start = bool(
            self.start_prefix
            and last_user is not None
            and last_user.get("type") == "message"
            and last_user.get("content")
            == [
                {"type": "input_text", "text": self.start_prefix},
                {"type": "input_text", "text": START_MARKER},
            ]
        )
        row["seeded_start_match"] = seeded_start
        if seeded_start:
            require(key == child, "wrong_native_actor")
            require(
                sum(
                    json.dumps(item.get("content")).count(START_MARKER)
                    for item in items
                    if item.get("role") == "user"
                )
                == 1,
                "ambiguous_seeded_start",
            )
            if "request_command" not in self.seen and last_user is not items[-1]:
                return inert("older_start")
        offers = [text for text in texts if text.startswith(OFFER_PREFIX)]
        guidance = [text for text in texts if text.startswith(GUIDANCE_PREFIX)]
        start = seeded_start or START_MARKER in texts
        later = LATER_MARKER in texts
        output = call_output(items, "proof-answer")
        declined = call_output(items, "proof-denied")
        verification = call_output(items, "proof-verify")
        keep_turn = call_output(items, "proof-keep-turn")
        parent_input = bool(offers) or output is not None
        child_input = any(
            (
                start,
                later,
                guidance,
                declined is not None,
                verification is not None,
                keep_turn is not None,
            )
        )
        require(not (parent_input and child_input), "ambiguous_parent_and_child_model_input")
        if texts and not texts[-1] and not seeded_start:
            return inert("blank")
        if not parent_input and not child_input:
            return inert("no_phase")
        require(key == (parent if parent_input else child), "wrong_native_actor")
        if parent_input:
            if output is not None:
                require("offered" in self.seen, "parent_answer_result_without_offer")
                decision = next(
                    (record for record in result_objects(output) if "decision_ref" in record),
                    {},
                )
                require(decision, "native_parent_answer_response_format")
                reference = decision.get("decision_ref")
                require(
                    isinstance(reference, str)
                    and NATIVE_ID.fullmatch(reference)
                    and decision
                    == {"status": "answered", "guidance": "pending", "decision_ref": reference},
                    "parent_answer_not_pending",
                )
                return ModelGate("answered", done, {"decision_ref": reference})
            require(len(offers) == 1, "ambiguous_native_parent_offers")
            if texts[-1] != offers[0]:
                return inert("older_offer")
            require("offered" not in self.seen, "native_parent_offer_repeated")
            offer = notice_data(offers[0], OFFER_PREFIX, "native_parent_offer_format")
            elicit = offer.get("elicitation_id")
            require(
                self.child is not None
                and offer.get("session_id") == self.child
                and isinstance(elicit, str)
                and NATIVE_ID.fullmatch(elicit)
                and offer.get("source") == "codex_command_approval"
                and offer.get("truncated") is False
                and expected_action(offer.get("action"))
                and offer.get("mode") == "answer"
                and offer.get("decline_guidance_v1") is True,
                "native_parent_offer_unsupported",
            )
            answer_tools = model_functions(body).intersection(
                {
                    ("sys_approval_answer", "mcp__omnigent"),
                    ("sys_approval_answer", None),
                    ("mcp__omnigent__sys_approval_answer", None),
                    ("mcp__omnigent.sys_approval_answer", None),
                }
            )
            require(len(answer_tools) == 1, "native_parent_answer_tool_unavailable_or_ambiguous")
            answer_name, namespace = answer_tools.pop()
            self.elicitation = elicit
            arguments = {
                "session_id": self.child,
                "elicitation_id": elicit,
                "decision": "decline",
                "reason": PRIVATE_REASON,
                "decline_reason": DECLINE_REASON,
                "next_step": NEXT_STEP,
            }
            self.answer_calls += 1
            return ModelGate(
                "offered",
                response_payload("proof-answer", answer_name, arguments, namespace=namespace),
                {"elicitation_id": elicit},
            )

        require(
            PRIVATE_REASON not in json.dumps(items),
            "private_reason_reached_child",
        )
        if later:
            require("guided" in self.seen, "unrelated_input_before_guidance")
            return ModelGate("later_input", done)
        if verification is not None:
            require("guided" in self.seen, "verification_before_guidance")
            return ModelGate("verification_finished", done)
        functions = model_functions(body)
        command_name = "exec_command" if ("exec_command", None) in functions else "shell_command"
        require((command_name, None) in functions, "native_exec_function_not_advertised")
        command_key = "cmd" if command_name == "exec_command" else "command"
        if declined is None and not guidance and keep_turn is None:
            if not seeded_start and texts[-1] != START_MARKER:
                return inert("older_start")
            require(
                texts.count(START_MARKER) + int(seeded_start) == 1
                and "request_command" not in self.seen,
                "initial_command_phase_repeated",
            )
            self.denied_calls += 1
            reply = response_payload(
                "proof-denied",
                command_name,
                {
                    command_key: DENIED_COMMAND,
                    "sandbox_permissions": "require_escalated",
                    "justification": "Run only the disposable approval probe.",
                },
            )
            return ModelGate("request_command", reply)

        if declined is not None:
            require("request_command" in self.seen, "decline_without_request")
            if self.first_result_ns is None:
                self.first_result_ns = time.monotonic_ns()
            exact = isinstance(declined, str) and declined in {
                "exec_command failed: CreateProcess "
                r'{ message: "Rejected(\"rejected by user\")" }',
                "rejected by user",
            }
            row.update(
                result_text=isinstance(declined, str),
                result_parts=isinstance(declined, list),
                result_other=not isinstance(declined, (str, list)),
                normalized_rejection=declined == "exec command rejected by user",
                exact_decline=exact,
            )
            require(exact, "native_command_did_not_return_decline")
        if guidance:
            require(len(guidance) == 1, "duplicate_native_guidance")
            if texts[-1] != guidance[0]:
                return inert("older_guidance")
            text = guidance[0]
            facts = notice_data(text, GUIDANCE_PREFIX, "native_guidance_response_format")
            require(
                "denied.txt" not in text[text.index(GUIDANCE_PREFIX) :]
                and facts.get("decline_reason") == DECLINE_REASON
                and facts.get("next_step") == NEXT_STEP
                and facts.get("guidance") == GUIDANCE
                and self.elicitation is not None
                and facts.get("elicitation_id") == self.elicitation
                and facts.get("child_session_id") == self.child,
                "native_guidance_content_mismatch",
            )
            self.guidance_requests += 1
            if self.outcome == "blocked":
                failure = json.dumps(
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_request_error",
                            "message": "Deliberate terminal failure in the proof model.",
                        }
                    }
                ).encode()
                return ModelGate("guided", failure, facts, status=400)
            reply = response_payload("proof-verify", command_name, {command_key: VERIFY_COMMAND})
            return ModelGate("guided", reply, facts)

        # Codex processes queued turn input between inference iterations. Keep
        # the original turn alive through that boundary with a harmless check.
        if keep_turn is not None:
            raise ProofFailure("steer_missing_at_next_model_request")
        reply = response_payload("proof-keep-turn", command_name, {command_key: "pwd"})
        return ModelGate("command_declined", reply)


class ModelHandler(http.server.BaseHTTPRequestHandler):
    server: Model

    def do_GET(self) -> None:
        if self.path.startswith("/") and urlsplit(self.path).path == "/v1/models":
            self.send_payload(200, b'{"object":"list","data":[]}')
        else:
            with self.server.lock:
                self.server.rejected_proxy_requests = min(
                    self.server.rejected_proxy_requests + 1, 100
                )
            self.send_payload(403, b"{}")

    def do_CONNECT(self) -> None:
        with self.server.lock:
            self.server.rejected_proxy_requests = min(self.server.rejected_proxy_requests + 1, 100)
        self.send_payload(403, b"{}")

    def do_POST(self) -> None:
        try:
            with self.server.lock:
                self.server.provider_posts = min(self.server.provider_posts + 1, 100)
            require(self.path == "/v1/responses", "unexpected_provider_route")
            size = int(self.headers.get("Content-Length", "0"))
            require(0 < size <= 4 * 1024 * 1024, "provider_request_size")
            try:
                body = json.loads(self.rfile.read(size))
            except ValueError as exc:
                raise ProofFailure("invalid_responses_request_json") from exc
            require(isinstance(body, dict), "invalid_responses_request_format")
            with self.server.lock:
                require(self.server.error is None, "provider_request_after_fixture_error")
                gate = self.server.classify(body)
                self.server.phases[gate.phase] = min(
                    self.server.phases.get(gate.phase, 0) + 1, 100
                )
                if gate.phase != "auxiliary":
                    require(gate.phase not in self.server.seen, "unexpected_repeated_model_phase")
                    self.server.seen.add(gate.phase)
                if gate.phase not in {"request_command", "auxiliary"}:
                    self.server.waiting[gate.phase] = gate
            if gate.phase not in {"request_command", "auxiliary"}:
                self.server.loop.call_soon_threadsafe(self.server.gates.put_nowait, gate)
                require(gate.release.wait(DEADLINE), "model_gate_timeout")
            if not self.server.stop.is_set():
                self.server.check_delivery(gate, body)
                if self.server.stop.is_set() or self.server.error is not None:
                    return
                self.send_payload(gate.status, gate.reply)
                if gate.phase == "request_command":
                    self.server.loop.call_soon_threadsafe(self.server.command_response_sent.set)
        except Exception as exc:
            # All ProofFailure messages originate from local fixed codes.
            code = str(exc) if isinstance(exc, ProofFailure) else type(exc).__name__
            with self.server.lock:
                if self.server.error is None:
                    self.server.error = code
            self.server.loop.call_soon_threadsafe(self.server.failed.set)
            with contextlib.suppress(OSError):
                self.send_payload(400, b'{"error":{"message":"Proof model rejected the request"}}')

    def send_payload(self, status: int, payload: bytes) -> None:
        self.send_response(status)
        content_type = "text/event-stream" if payload.startswith(b"event:") else "application/json"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def log_error(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def model_server(outcome: str) -> Iterator[Model]:
    with Model(outcome) as model:
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield model
        finally:
            model.stop.set()
            with model.lock:
                for gate in model.waiting.values():
                    gate.release.set()
            model.shutdown()
            thread.join(timeout=3)


class Gates:
    def __init__(self, model: Model) -> None:
        self.model = model
        self.received: dict[str, ModelGate] = {}

    async def get(self, phase: str) -> ModelGate:
        try:
            async with asyncio.timeout(DEADLINE):
                while phase not in self.received:
                    gate = await self.model.gates.get()
                    self.received[gate.phase] = gate
        except TimeoutError as exc:
            raise ProofFailure(f"timed_out_waiting_for_{phase}") from exc
        return self.received[phase]

    def stop(self) -> None:
        self.model.stop.set()
        for gate in self.received.values():
            gate.release.set()

    def release_offer(self, elicitation_id: str) -> None:
        gate = self.received["offered"]
        require(gate.facts["elicitation_id"] == elicitation_id, "parent_offer_id_mismatch")
        require(not gate.release.is_set() and not self.model.stop.is_set(), "offer_already_closed")
        gate.release.set()


@dataclass
class ChildStream:
    events: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    counts: dict[str, int] = field(default_factory=dict)
    waiting_for: str = "child_stream_ready"
    http_status: int = 0
    running_response: str | None = None


STREAM_EVENTS = frozenset(
    {
        "session.heartbeat",
        "session.resource.created",
        "session.resource.updated",
        "session.resource.deleted",
        "session.terminal_pending",
        "session.terminal.activity",
        "session.status",
        "response.elicitation_request",
    }
)


async def child_events(client: Any, child_id: str, stream: ChildStream) -> None:
    import httpx

    timeout = httpx.Timeout(30, read=DEADLINE)
    async with client.stream(
        "GET", f"/v1/sessions/{child_id}/stream", timeout=timeout
    ) as response:
        stream.http_status = response.status_code
        check_status(response, "child_event_subscription")
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].lstrip(" ")
            if raw == "[DONE]":
                raise ProofFailure("child_stream_received_end")
            if not raw:
                continue
            event = json.loads(raw)
            kind = event.get("type")
            if kind in STREAM_EVENTS:
                stream.counts[kind] = min(stream.counts.get(kind, 0) + 1, 100)
            if kind == "session.status" and event.get("status") in {
                "launching",
                "running",
                "waiting",
                "idle",
                "failed",
            }:
                code = f"status_{event['status']}"
                stream.counts[code] = min(stream.counts.get(code, 0) + 1, 100)
            if kind == "session.status":
                status = event.get("status")
                response_id = event.get("response_id")
                if status == "running" and isinstance(response_id, str):
                    if response_id.startswith("codex_"):
                        stream.running_response = response_id
                before_card = stream.waiting_for in {
                    "first_child_model",
                    "first_child_approval_card",
                    "send_first_child_input",
                }
                if before_card and status == "failed":
                    raise ProofFailure("child_failed_before_approval_card")
                if (
                    before_card
                    and not stream.counts.get("response.elicitation_request")
                    and status == "idle"
                    and stream.running_response is not None
                    and response_id == stream.running_response
                ):
                    raise ProofFailure("child_turn_finished_before_approval_card")
            if kind in {"session.heartbeat", "response.elicitation_request", "session.status"}:
                await stream.events.put(event)
    raise ProofFailure("child_stream_disconnected")


async def wait_event(events: asyncio.Queue[dict[str, Any]], predicate: Any) -> dict[str, Any]:
    async with asyncio.timeout(DEADLINE):
        while True:
            event = await events.get()
            if predicate(event):
                return event


def check_status(response: Any, code: str, expected: tuple[int, ...] = (200,)) -> None:
    require(response.status_code in expected, f"{code}_http_{response.status_code}")


async def session_snapshot(client: Any, session_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/sessions/{session_id}")
    check_status(response, "session_snapshot")
    return response.json()


async def send_text(client: Any, child_id: str, text: str, *, steer: bool = False) -> None:
    data: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    if steer:
        data["delivery_mode"] = "steer"
    response = await client.post(
        f"/v1/sessions/{child_id}/events", json={"type": "message", "data": data}
    )
    check_status(response, "send_input", (202,))


async def native_items(native: Any, thread_id: str, turn_id: str) -> list[dict[str, Any]]:
    response = await native.request(
        "thread/items/list",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "limit": 40,
            "sortDirection": "desc",
            "deferOutput": {"commandExecution": True, "mcpToolCall": True},
        },
    )
    entries = response.get("result", {}).get("data")
    require(isinstance(entries, list), "native_item_page_unavailable")
    require(all(entry.get("turnId") == turn_id for entry in entries), "native_item_turn_mismatch")
    return entries


def native_receipt(entries: list[dict[str, Any]], message_id: str) -> int:
    matches = [
        entry
        for entry in entries
        if entry.get("item", {}).get("type") == "userMessage"
        and entry["item"].get("clientId") == message_id
    ]
    require(len(matches) == 1, "native_guidance_client_id_not_unique")
    received_ms = matches[0].get("completedAtMs")
    if received_ms is None:
        received_ms = matches[0]["item"].get("completedAtMs")
    require(type(received_ms) is int and received_ms > 0, "native_guidance_timestamp_unavailable")
    return received_ms


def independent_work_started_after_receipt(
    entries: list[dict[str, Any]], message_id: str, received_ms: int
) -> bool:
    accepted_commands = {VERIFY_COMMAND}
    for shell in ("/bin/zsh", "/bin/bash", "/bin/sh"):
        for flag in ("-lc", "-c"):
            accepted_commands.add(shlex.join([shell, flag, VERIFY_COMMAND]))
    commands = [
        (index, entry)
        for index, entry in enumerate(entries)
        if entry["item"].get("type") == "commandExecution"
        and isinstance(entry["item"].get("command"), str)
        and entry["item"]["command"] in accepted_commands
    ]
    # The native page is newest-first. The verification must be unique, and
    # the guidance receipt must be the latest user input in the original turn.
    if len(commands) != 1:
        return False
    command_index, command = commands[0]
    receipt_index, receipt = next(
        (
            (index, entry)
            for index, entry in enumerate(entries)
            if entry["item"].get("type") == "userMessage"
        ),
        (0, {}),
    )
    item = command["item"]
    started = command.get("startedAtMs")
    if started is None:
        started = item.get("startedAtMs")
    completed = command.get("completedAtMs")
    if completed is None:
        completed = item.get("completedAtMs")
    return (
        command_index < receipt_index
        and receipt["item"].get("clientId") == message_id
        and item.get("source") in ("agent", "unifiedExecStartup")
        and item.get("pluginId") is None
        and item.get("scriptPath") is None
        and item.get("status") == "completed"
        and type(item.get("exitCode")) is int
        and item["exitCode"] == 0
        and type(started) is int
        and type(completed) is int
        and 0 < received_ms < started <= completed
    )


async def guidance_status(
    actor: Any, parent_id: str, child_id: str, elicitation_id: str, decision_ref: str
) -> dict[str, str]:
    from omnigent.runner.tool_dispatch import execute_tool

    return json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps(
                {
                    "session_id": child_id,
                    "elicitation_id": elicitation_id,
                    "decision_ref": decision_ref,
                }
            ),
            conversation_id=parent_id,
            server_client=actor,
        )
    )


async def inbox_notices(client: Any) -> dict[str, dict[str, Any]]:
    rows = {}
    params = {"limit": "50"}
    for _ in range(4):
        response = await client.get("/v1/inbox/items", params=params)
        check_status(response, "inbox_read")
        page = response.json()
        for row in page["data"]:
            require(row["id"] not in rows, "duplicate_inbox_row")
            rows[row["id"]] = row
        after = page.get("next_cursor")
        if not after:
            return rows
        require(after != params.get("after"), "inbox_cursor_did_not_advance")
        params["after"] = after
    raise ProofFailure("inbox_pagination_bound_exceeded")


def observation(phase: str, **facts: str | int | bool) -> None:
    with (
        contextlib.suppress(OSError),
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock,
    ):
        path = Path(os.environ["PROOF_SOCKET"])
        # A full diagnostic queue must not delay or displace a required receipt.
        if phase in {"hook_entered", "hook_returned", "card_published", "command_finished"}:
            path = path.with_name("edges.sock")
            sock.setblocking(False)
        else:
            sock.settimeout(0.2)
        sock.sendto(json.dumps({"phase": phase, **facts}).encode(), str(path))


class RegistrationObserver(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if (
            getattr(record, "event_name", None) == "runner_tunnel"
            and getattr(record, "attributes", {}).get("phase") == "connected"
        ):
            observation("runner_registered")


NATIVE_STARTUP_EVENTS = frozenset(
    {
        "agent_startup_pending",
        "codex_app_server_start_failed",
        "codex_startup_exit_watch_unarmed",
        "codex_terminal_launch",
        "codex_thread_start_failed",
        "native_input_starting",
        "native_terminal_start_failed",
        "terminal_start_failed",
        "terminal_started",
    }
)


class NativeStartupObserver(logging.Handler):
    """Observe only fixed native startup names, a few enums and one boolean."""

    def emit(self, record: logging.LogRecord) -> None:
        event = getattr(record, "event_name", None)
        if event not in NATIVE_STARTUP_EVENTS:
            return
        attributes = getattr(record, "attributes", {})
        if not isinstance(attributes, dict):
            return
        reason = attributes.get("reason")
        command = attributes.get("command")
        launch_binary_matches = False
        if event == "codex_terminal_launch" and isinstance(command, str):
            with contextlib.suppress(OSError, RuntimeError):
                launch_binary_matches = (
                    Path(command).is_absolute()
                    and Path(command).resolve()
                    == Path(os.environ["OMNIGENT_CODEX_PATH"]).resolve()
                )
        observation(
            "native_startup",
            code=event,
            reason=reason
            if isinstance(reason, str)
            and reason in {"terminal_exited", "timeout", "event_stream_ended"}
            else "unspecified",
            login_required=attributes.get("login_required") is True,
            launch_binary_matches=launch_binary_matches,
        )


class ProofBoundary:
    """Count actual requests and observe the runner's actual acknowledgement."""

    def __init__(self, app: Any, *, side: str) -> None:
        self.app = app
        self.side = side
        self.progress_gate_used = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        method = scope.get("method")
        parts = scope.get("path", "").split("/")
        if scope["type"] != "http" or parts[:3] != ["", "v1", "sessions"]:
            await self.app(scope, receive, send)
            return
        if self.side == "server":
            if len(parts) == 7 and parts[4] == "child-approvals":
                if method == "POST":
                    observation("parent_answer_request")
                elif method == "GET":
                    observation("parent_status_request")
            await self.app(scope, receive, send)
            return
        if len(parts) == 5 and parts[4] == "decline-guidance-progress" and method == "GET":
            observation("runner_progress_read")
            await self.observe_runner_progress(scope, receive, send)
        elif len(parts) == 5 and parts[4] == "events" and method == "POST":
            await self.observe_runner_event(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def observe_runner_progress(self, scope: Any, receive: Any, send: Any) -> None:
        async def observe_send(message: dict[str, Any]) -> None:
            path = Path(os.environ["PROOF_SOCKET"]).with_name("revoke.sock")
            if (
                not self.progress_gate_used
                and message["type"] == "http.response.body"
                and not message.get("more_body", False)
                and path.is_socket()
            ):
                self.progress_gate_used = True
                await self.hold_progress_response(path, message.get("body", b""))
            await send(message)

        await self.app(scope, receive, observe_send)

    @staticmethod
    async def hold_progress_response(path: Path, body: bytes) -> None:
        writer = None
        status = "other"
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            observed = json.loads(body).get("status")
            if observed in ("acknowledged", "continued", "blocked", "unavailable"):
                status = observed
        try:
            # Shorter than the server's five-second downstream request budget.
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_unix_connection(str(path))
                observation("runner_progress_held", status=status)
                if await reader.readexactly(1) == b"1":
                    observation("runner_progress_released")
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            observation("runner_progress_gate_interrupted")
        finally:
            if writer is not None:
                writer.close()

    async def observe_runner_event(self, scope: Any, receive: Any, send: Any) -> None:
        request = bytearray()
        response = bytearray()
        message_id = None
        status = None

        async def observe_receive() -> Any:
            nonlocal message_id
            message = await receive()
            if message["type"] == "http.request" and len(request) <= 16 * 1024:
                request.extend(message.get("body", b"")[: 16 * 1024 + 1 - len(request)])
                if not message.get("more_body", False) and len(request) <= 16 * 1024:
                    with contextlib.suppress(ValueError, AttributeError, TypeError):
                        body = json.loads(request)
                        candidate = body.get("stable_id")
                        if (
                            body.get("_decline_guidance_target") is not None
                            and body.get("delivery_mode") == "steer"
                            and isinstance(candidate, str)
                            and NATIVE_ID.fullmatch(candidate)
                        ):
                            message_id = candidate
                            observation("runner_guidance_request", message_id=candidate)
            return message

        async def observe_send(message: dict[str, Any]) -> None:
            nonlocal status
            if message_id is not None:
                if message["type"] == "http.response.start":
                    status = message["status"]
                elif message["type"] == "http.response.body" and len(response) <= 4096:
                    response.extend(message.get("body", b"")[: 4097 - len(response)])
                    if not message.get("more_body", False):
                        accepted = False
                        with contextlib.suppress(ValueError, TypeError, AttributeError):
                            body = json.loads(response)
                            accepted = (
                                status == 202 and body.get("decline_guidance_ack") == message_id
                            )
                        observation(
                            "runner_guidance_response", message_id=message_id, accepted=accepted
                        )
            await send(message)

        await self.app(scope, observe_receive, observe_send)


def card_facts(params: dict[str, Any]) -> dict[str, bool]:
    triage = params.get("triage")
    detached = (
        params.get("phase") == "codex_command_approval" and params.get("async_kind") == "approval"
    )
    return {
        "detached": detached,
        "answer_offer": detached
        and params.get("decline_guidance_v1") is True
        and isinstance(triage, dict)
        and triage.get("state") == "offered"
        and triage.get("mode") == "answer"
        and bool(triage.get("offer_id"))
        and bool(triage.get("root_session_id")),
    }


def command_facts(item: dict[str, Any]) -> dict[str, bool]:
    # Even a typed declined status can represent a runtime failure in Codex.
    return {
        "native_declined": item.get("status") == "declined",
        "native_failed": item.get("status") == "failed",
        "native_completed": item.get("status") == "completed",
        "action_match": expected_action(item.get("command")),
        "call_match": item.get("id") == "proof-denied",
        "agent_source": item.get("source") == "agent",
    }


def sentinel_state(path: Path) -> tuple[bool, bool]:
    """Return (observable, present) without following links or opening the file."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True, False
    except OSError:
        return False, False
    return True, True


def observe_approval_edges(side: str) -> None:
    """Only installed in the disposable processes. Never supply or modify a result."""
    if side == "server":
        from omnigent.server import child_approvals

        publish = child_approvals.publish_request_locked

        async def published(session_id: str, event: dict[str, Any], store: Any) -> Any:
            ticket = await publish(session_id, event, store)
            params = event.get("params")
            if isinstance(params, dict) and params.get("phase") == "codex_command_approval":
                observation(
                    "card_published",
                    at=time.monotonic_ns(),
                    ticket=ticket is not None,
                    **card_facts(params),
                )
            return ticket

        child_approvals.publish_request_locked = published
        return

    from omnigent.harnesses.codex_native import forwarder

    post = forwarder._post_codex_elicitation_request
    complete = forwarder._handle_completed_event

    async def hook(*args: Any, **kwargs: Any) -> Any:
        command = kwargs.get("event", {}).get("method") == "item/commandExecution/requestApproval"
        if command:
            observation("hook_entered", at=time.monotonic_ns())
        response = await post(*args, **kwargs)
        if command:
            ok = response is not None and response.status_code == 200
            typed = False
            if ok and len(response.content) <= 4096:
                with contextlib.suppress(ValueError, RecursionError):
                    typed = json.loads(response.content) == {"decision": "decline"}
            observation("hook_returned", at=time.monotonic_ns(), ok=ok, typed_decline=typed)
        return response

    async def completed(*args: Any, **kwargs: Any) -> Any:
        item = kwargs.get("params", {}).get("item")
        if (
            isinstance(item, dict)
            and item.get("type") == "commandExecution"
            and not kwargs.get("is_replay")
        ):
            observation("command_finished", at=time.monotonic_ns(), **command_facts(item))
        return await complete(*args, **kwargs)

    forwarder._post_codex_elicitation_request = hook
    forwarder._handle_completed_event = completed


def report_approval_edges(records: list[dict[str, Any]], first_result_ns: int | None) -> None:
    fields = {
        "card_published": ("ticket", "detached", "answer_offer"),
        "hook_entered": (),
        "hook_returned": ("ok", "typed_decline"),
        "command_finished": (
            "native_declined",
            "native_failed",
            "native_completed",
            "action_match",
            "call_match",
            "agent_source",
        ),
    }
    for phase, keys in fields.items():
        rows = [r for r in records if r.get("phase") == phase]
        evidence(phase, count=min(len(rows), 100), result_observed=first_result_ns is not None)
        for index, row in enumerate(rows[:16], 1):
            evidence(
                phase + "_detail",
                ordinal=index,
                before_result=first_result_ns is not None
                and type(row.get("at")) is int
                and row["at"] < first_result_ns,
                **{k: row.get(k) is True for k in keys},
            )


def install_observer(side: str) -> None:
    # Add passive observation in the spawned app. The route and its input and
    # output bytes are still handled by the unmodified production stack.
    if side == "server":
        from omnigent.server import app as module

        logging.getLogger("omnigent.server.routes.runner_tunnel").addHandler(
            RegistrationObserver()
        )
        name = "create_app"
    else:
        from omnigent.runner import app as module

        logging.getLogger("omnigent").addHandler(NativeStartupObserver())
        name = "create_runner_app"
    observe_approval_edges(side)
    factory = getattr(module, name)

    def create(*args: Any, **kwargs: Any) -> Any:
        app = factory(*args, **kwargs)
        app.add_middleware(ProofBoundary, side=side)
        return app

    setattr(module, name, create)


async def wait_observation(
    sock: socket.socket,
    phase: str,
    *,
    message_id: str | None = None,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(DEADLINE):
            while True:
                data = json.loads(await loop.sock_recv(sock, 512))
                if records is not None:
                    records.append(data)
                if data["phase"] == phase and (
                    message_id is None or data.get("message_id") == message_id
                ):
                    return data
    except TimeoutError as exc:
        raise ProofFailure(f"missing_{phase}") from exc


async def revoke_during_read(
    root: Path,
    observe: socket.socket,
    records: list[dict[str, Any]],
    client: Any,
    child_id: str,
    status: Any,
    expected_runner_status: str,
) -> None:
    path = root / "revoke.sock"
    check_socket_path(path, root)
    connected: asyncio.Future[asyncio.StreamWriter] = asyncio.get_running_loop().create_future()

    def on_connect(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if connected.done():
            writer.close()
        else:
            connected.set_result(writer)

    async with await asyncio.start_unix_server(on_connect, path=str(path)):
        inflight = asyncio.create_task(status())
        try:
            async with asyncio.timeout(4):
                held = await wait_observation(observe, "runner_progress_held", records=records)
                require(held["status"] == expected_runner_status, "unexpected_held_native_status")
                writer = await connected
                require(not inflight.done(), "parent_read_finished_before_revocation")
                response = await client.patch(
                    f"/v1/sessions/{child_id}/approval-card-mode", json={"mode": "blind_all"}
                )
                check_status(response, "revoke_visibility")
                writer.write(b"1")
                await writer.drain()
                require(
                    await inflight == {"status": "unavailable"},
                    "inflight_read_disclosed_revoked_status",
                )
                await wait_observation(observe, "runner_progress_released", records=records)
        except TimeoutError as exc:
            raise ProofFailure("revocation_read_barrier_timeout") from exc
        finally:
            if connected.done() and not connected.cancelled():
                connected.result().close()
            else:
                connected.cancel()
            if not inflight.done():
                inflight.cancel()
            await asyncio.gather(inflight, return_exceptions=True)


def receipt_binding(
    store: Any, elicitation_id: str, reference: str, original_params: dict[str, Any]
) -> tuple[str, str, str]:
    card = store.get_detached_card(elicitation_id)
    require(
        card is not None and card.state == "answered" and card.verdict is not None,
        "durable_verdict_unavailable",
    )
    intent = card.verdict.get("decline_guidance", {})
    binding = card.payload["decline_guidance_binding"]
    require(
        intent.get("decision_ref") == reference and intent.get("audit_reason") == PRIVATE_REASON,
        "decision_reference_or_audit_mismatch",
    )
    require(
        binding.get("thread_id") == original_params.get("thread_id")
        and binding.get("turn_id") == original_params.get("turn_id")
        and binding.get("request_fingerprint")
        == original_params.get("approval_request_fingerprint"),
        "original_turn_binding_mismatch",
    )
    message_id = intent.get("message_id")
    require(
        isinstance(message_id, str) and NATIVE_ID.fullmatch(message_id),
        "native_guidance_message_id_missing",
    )
    return binding["thread_id"], binding["turn_id"], message_id


async def native_turns(native: Any, thread_id: str) -> list[str]:
    reply = await native.request(
        "thread/turns/list",
        {"threadId": thread_id, "limit": 10, "sortDirection": "desc", "itemsView": "notLoaded"},
    )
    turns = reply.get("result", {}).get("data")
    require(isinstance(turns, list), "native_turn_page_unavailable")
    return [turn["id"] for turn in turns]


async def journey(
    *,
    client: Any,
    actor: Any,
    stack: Any,
    root: Path,
    model: Model,
    parent_id: str,
    child_id: str,
    store: Any,
    observe: socket.socket,
    child_stream: ChildStream,
) -> None:
    from omnigent.harnesses.codex_native.app_server import client_for_transport
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
        read_bridge_state,
    )

    gates = Gates(model)
    child_queue = child_stream.events
    native = None
    try:
        await wait_event(child_queue, lambda event: event.get("type") == "session.heartbeat")
        evidence("child_stream_ready")
        child_stream.waiting_for = "send_first_child_input"
        await send_text(client, child_id, START_MARKER)
        evidence("child_input_accepted")
        child_stream.waiting_for = "first_child_model"
        async with asyncio.timeout(DEADLINE):
            await model.command_response_sent.wait()
        evidence("first_child_model", response_phase="request_command")
        child_stream.waiting_for = "first_child_approval_card"
        card_event = await wait_event(
            child_queue,
            lambda event: (
                event.get("type") == "response.elicitation_request"
                and event.get("params", {}).get("phase") == "codex_command_approval"
            ),
        )
        evidence("first_child_approval_card")
        params = card_event["params"]
        elicitation_id = card_event["elicitation_id"]
        require(
            params.get("async_kind") == "approval"
            and params.get("decline_guidance_v1") is True
            and bool(params.get("approval_request_fingerprint"))
            and params.get("triage", {}).get("root_session_id") == parent_id,
            "live_child_approval_not_bound_for_guidance",
        )
        declined = await gates.get("command_declined")
        require(
            sentinel_state(stack.workspace / "denied.txt") == (True, False),
            "declined_operation_not_excluded",
        )
        await gates.get("offered")
        evidence("native_approval", offered=True, original_command_declined=True)

        child_stream.waiting_for = "parent_answer_and_real_runner_ack"
        gates.release_offer(elicitation_id)
        answered = await gates.get("answered")
        reference = answered.facts["decision_ref"]
        thread_id, turn_id, message_id = receipt_binding(store, elicitation_id, reference, params)
        records: list[dict[str, Any]] = []
        completion = await wait_observation(
            observe, "runner_guidance_response", message_id=message_id, records=records
        )
        require(completion["accepted"] is True, "original_turn_steer_rejected")

        child_stream.waiting_for = "native_guidance_receipt"
        snapshot = await session_snapshot(client, child_id)
        bridge_id = snapshot["labels"].get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY) or child_id
        bridge = (
            stack.runner_home
            / ".omnigent"
            / "codex-native"
            / hashlib.sha256(bridge_id.encode()).hexdigest()[:32]
        )
        state = read_bridge_state(bridge)
        require(
            state is not None and state.session_id == child_id and state.thread_id == thread_id,
            "owned_native_bridge_unavailable",
        )
        target = urlsplit(state.socket_path)
        if not target.scheme:
            check_socket_path(Path(state.socket_path), root)
        else:
            require(
                target.scheme == "ws" and target.hostname == "127.0.0.1",
                "native_transport_not_isolated",
            )
        native = client_for_transport(state.socket_path, client_name="decline-proof-observer")
        await native.connect()
        declined.release.set()
        guided = await gates.get("guided")
        require(
            guided.facts.get("child_session_id") == child_id
            and guided.facts.get("turn_id") == turn_id
            and guided.facts.get("elicitation_id") == elicitation_id,
            "native_guidance_reference_mismatch",
        )
        entries = await native_items(native, thread_id, turn_id)
        receipt_ms = native_receipt(entries, message_id)
        turns = await native_turns(native, thread_id)
        require(turns and turns[0] == turn_id, "native_original_turn_no_longer_latest")

        manual_status_reads = 0

        async def status() -> dict[str, str]:
            nonlocal manual_status_reads
            manual_status_reads += 1
            return await guidance_status(actor, parent_id, child_id, elicitation_id, reference)

        before_reads = await inbox_notices(client)
        require(await status() == {"status": "acknowledged"}, "initial_status_not_acknowledged")
        evidence(
            "native_receipt",
            pending_answer=True,
            thread_turn_matched=True,
            matched_client_ids=1,
            audit_reason_in_child=False,
        )

        child_stream.waiting_for = "native_outcome"
        if model.outcome == "continued":
            guided.release.set()
            verified = await gates.get("verification_finished")
            marker = stack.workspace / "verified.txt"
            require(
                marker.is_file() and not marker.is_symlink() and marker.read_text() == "verified",
                "verification_not_run",
            )
            entries = await native_items(native, thread_id, turn_id)
            require(
                native_receipt(entries, message_id) == receipt_ms
                and independent_work_started_after_receipt(entries, message_id, receipt_ms),
                "continued_work_missing_native_post_receipt_timestamps",
            )
            require(await status() == {"status": "continued"}, "real_continuation_unconfirmed")
            await send_text(client, child_id, LATER_MARKER, steer=True)
            verified.release.set()
            later = await gates.get("later_input")
            require(
                await status() == {"status": "acknowledged"},
                "later_input_did_not_disqualify_progress",
            )
            later.release.set()
            terminal = "idle"
        else:
            # Native turn completion is second-granularity; observe a strictly
            # later second before returning the scripted terminal failure.
            delay = (receipt_ms // 1000) + 1.05 - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            guided.release.set()
            terminal = "failed"
        await wait_event(
            child_queue,
            lambda event: (
                event.get("type") == "session.status"
                and event.get("status") == terminal
                and event.get("response_id") == f"codex_{turn_id}"
            ),
        )
        if model.outcome == "blocked":
            require(
                await status() == {"status": "blocked", "reason": "turn_failed"},
                "real_structured_failure_unconfirmed",
            )

        require(
            await native_turns(native, thread_id) == turns,
            "status_read_or_later_input_started_a_turn",
        )
        after_reads = await inbox_notices(client)
        notice_ids = {
            key for key, row in after_reads.items() if row["title"] == "Approval declined"
        }
        require(
            before_reads.keys() == after_reads.keys()
            and any(f"/c/{child_id}" in after_reads[key]["body_md"] for key in notice_ids),
            "visible_notification_missing_or_status_read_added_notification",
        )
        child_stream.waiting_for = "revoke_during_native_readback"
        await revoke_during_read(
            root,
            observe,
            records,
            client,
            child_id,
            status,
            "acknowledged" if model.outcome == "continued" else "blocked",
        )
        require(await status() == {"status": "unavailable"}, "blind_status_disclosed_data")
        child_stream.waiting_for = "verify_inbox_and_request_counts"
        blind_notices = await inbox_notices(client)
        sensitive = (
            parent_id,
            child_id,
            elicitation_id,
            reference,
            thread_id,
            turn_id,
            message_id,
            params.get("approval_ref"),
            params.get("approval_request_fingerprint"),
            params.get("decline_guidance_fingerprint"),
            DENIED_COMMAND,
            "Proof child",
            DECLINE_REASON,
            NEXT_STEP,
            GUIDANCE,
            PRIVATE_REASON,
        )
        require(
            blind_notices.keys() == after_reads.keys()
            and all(
                not row["links"]
                and row["primary_link"] is None
                and not row["actions"]
                and row["source_session_id"] is None
                and row["dedupe_key"] == row["id"]
                for key, row in blind_notices.items()
                if key in notice_ids
            )
            and all(
                not any(marker and marker in json.dumps(row) for marker in sensitive)
                for row in blind_notices.values()
            ),
            "blind_read_added_notification_or_disclosed_content",
        )
        require(
            sentinel_state(stack.workspace / "denied.txt") == (True, False),
            "declined_operation_not_excluded",
        )
        require(
            model.error is None
            and model.denied_calls == model.answer_calls == model.guidance_requests == 1,
            "unexpected_model_activity",
        )
        with contextlib.suppress(BlockingIOError):
            while True:
                records.append(json.loads(observe.recv(512)))

        def count(phase: str) -> int:
            return sum(row["phase"] == phase for row in records)

        require(
            count("runner_guidance_request") == count("runner_guidance_response") == 1
            and any(
                row["phase"] == "runner_guidance_request" and row.get("message_id") == message_id
                for row in records
            ),
            "duplicate_or_unmatched_guidance_steer",
        )
        require(count("parent_answer_request") == 1, "unexpected_parent_answer_requests")
        require(
            count("parent_status_request") == manual_status_reads
            and count("runner_progress_read") == manual_status_reads - 1
            and count("runner_progress_held") == count("runner_progress_released") == 1
            and count("runner_progress_gate_interrupted") == 0,
            "unexpected_status_or_native_readback_requests",
        )
        evidence(
            "outcome",
            value=model.outcome,
            parent_answer_requests=count("parent_answer_request"),
            guidance_steers=count("runner_guidance_request"),
            matched_guidance_inputs=1,
            status_reads=count("parent_status_request"),
            runner_readbacks=count("runner_progress_read"),
            denied_executions=0,
            turns_added_by_status_reads=0,
            new_read_notifications=0,
            unavailable_after_revocation=True,
            unavailable_for_inflight_read=True,
        )
    finally:
        gates.stop()
        if native is not None:
            await native.close()


async def guarded_journey(
    client: Any, child_id: str, model: Model, observe: socket.socket, **kwargs: Any
) -> None:
    child_stream = ChildStream()
    stream_task = asyncio.create_task(child_events(client, child_id, child_stream))
    model_error = asyncio.create_task(model.failed.wait())
    operation = asyncio.create_task(
        journey(
            client=client,
            child_id=child_id,
            model=model,
            observe=observe,
            child_stream=child_stream,
            **kwargs,
        )
    )
    tasks = (stream_task, model_error, operation)
    source = "journey"
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if model_error in done:
            source = "model"
            raise ProofFailure(model.error or "model_error")
        if stream_task in done:
            source = "child_stream"
            stream_task.result()
        await operation
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
        code = str(exc) if isinstance(exc, ProofFailure) else type(exc).__name__
        evidence(
            "journey_failed",
            at=child_stream.waiting_for,
            source=source,
            code=code,
            stream_http_status=child_stream.http_status,
        )
        evidence("child_stream_event_counts", **child_stream.counts)
        with model.lock:
            phases = dict(model.phases)
            posts = model.provider_posts
            denied = model.rejected_proxy_requests
        evidence(
            "model_phase_counts",
            provider_posts=posts,
            rejected_proxy_requests=denied,
            no_execution_request="request_command" not in phases,
            **phases,
        )
        with contextlib.suppress(BlockingIOError):
            for _ in range(64):
                row = json.loads(observe.recv(512))
                if row["phase"] == "native_startup":
                    assert row["code"] in NATIVE_STARTUP_EVENTS
                    evidence(
                        "native_startup_observed",
                        code=row["code"],
                        reason=row["reason"],
                        login_required=row["login_required"],
                        launch_binary_matches=row["launch_binary_matches"],
                    )
        raise
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def fixture_environment(
    root: Path, workspace: Path, codex: Path, tmux: Path, model: Model
) -> tuple[dict[str, str], dict[str, str]]:
    import yaml

    for directory in ("bin", "cfg", "codex", "home", "tmp", "xdg", "git-template"):
        (root / directory).mkdir()
    (root / "bin" / "codex").symlink_to(codex)
    (root / "bin" / "tmux").symlink_to(tmux)
    base_env = {
        "PATH": os.pathsep.join((str(root / "bin"), "/usr/bin", "/bin")),
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "TMUX_TMPDIR": str(root / "tmp"),
        "XDG_CONFIG_HOME": str(root / "xdg"),
        "XDG_CACHE_HOME": str(root / "xdg"),
        "XDG_DATA_HOME": str(root / "xdg"),
        "XDG_STATE_HOME": str(root / "xdg"),
        "LANG": "en_US.UTF-8",
        "TERM": "xterm-256color",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OTEL_SDK_DISABLED": "true",
    }
    url = f"{model.origin}/v1"
    runtime_env = {
        "CODEX_HOME": str(root / "codex"),
        "OMNIGENT_CONFIG_HOME": str(root / "cfg"),
        "OMNIGENT_CODEX_NATIVE_STATE_DIR": str(root / "state"),
        "OMNIGENT_CODEX_PATH": str(root / "bin" / "codex"),
        "OMNIGENT_HARNESS_TMP_PARENT": str(root / "tmp"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_SKIP_WEB_UI": "true",
        "OMNIGENT_LOG_LEVEL": "INFO",
        "OPENAI_BASE_URL": url,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        **dict.fromkeys(
            ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"),
            model.origin,
        ),
        "PROOF_SOCKET": str(root / "observe.sock"),
    }
    (root / "cfg" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    PROVIDER_NAME: {
                        "kind": "key",
                        "default": ["openai"],
                        "openai": {
                            "base_url": url,
                            "api_key": "proof-placeholder",
                            "wire_api": "responses",
                            "models": {"default": PARENT_MODEL, "worker": CHILD_MODEL},
                        },
                    }
                },
                "telemetry": False,
            }
        ),
        encoding="utf-8",
    )
    (root / "codex" / "config.toml").write_text(
        "check_for_update_on_startup = false\n"
        'web_search = "disabled"\n'
        "[analytics]\n"
        "enabled = false\n"
        "[feedback]\n"
        "enabled = false\n"
        "[features]\n"
        "plugins = false\n"
        "[otel]\n"
        'exporter = "none"\n'
        'trace_exporter = "none"\n'
        'metrics_exporter = "none"\n'
        "[sandbox_workspace_write]\n"
        "network_access = false\n",
        encoding="utf-8",
    )
    workspace.mkdir()
    initialized = subprocess.run(
        [
            "/usr/bin/git",
            "init",
            "--quiet",
            "--initial-branch=main",
            f"--template={root / 'git-template'}",
        ],
        cwd=workspace,
        env=base_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    require(initialized.returncode == 0, "scratch_git_initialization_failed")
    return base_env, runtime_env


async def await_server(client: Any, process: subprocess.Popen[bytes]) -> None:
    """Probe listener startup before opening production event streams."""
    import httpx

    async with asyncio.timeout(60):
        while process.poll() is None:
            try:
                response = await client.get("/health", timeout=1)
                if response.status_code == 200:
                    return
            except (OSError, TimeoutError, httpx.TransportError):
                pass
            await asyncio.sleep(0.2)
    raise ProofFailure("server_exited_before_listening")


def seed_sessions(stack: Any, client: Any) -> tuple[str, str, Any, str]:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.server.child_approvals import APPROVAL_KIND
    from omnigent.server.standing_approval import StandingApprovalService, standing_approval_line
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.native_session import create_native_session
    from tests._helpers.session import bind_session_runner

    SqlAlchemyUserPreferencesStore(stack.database_uri).patch_namespace(
        OWNER,
        "approval_timeout",
        {
            "policy": {
                "async_approvals": True,
                "mother_first_for_children": True,
                "advice_source": "off",
            }
        },
    )
    metadata = {
        "workspace": str(stack.workspace),
        "terminal_launch_args": PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"],
    }
    parent_id = create_native_session(
        client,
        stack.base_url,
        harness="codex",
        metadata={**metadata, "title": "Proof parent"},
        model=PARENT_MODEL,
    )["session_id"]
    bind_session_runner(client.patch, stack.base_url, parent_id, stack.runner_id, timeout=45)
    store = SqlAlchemyConversationStore(stack.database_uri)
    parent = store.get_conversation(parent_id)
    require(
        parent is not None and parent.runner_id == stack.runner_id,
        "proof_parent_not_bound",
    )
    # Scope the one standing grant to the disposable root. The public grant
    # route would require a second human approval unrelated to this journey.
    grant = StandingApprovalService(store).change(
        parent, "grant", [APPROVAL_KIND], "approval:disposable-proof"
    )
    require(
        grant["kinds"] == [APPROVAL_KIND] and not grant["exceptions"], "unexpected_fixture_grant"
    )
    start_prefix = standing_approval_line(grant)
    require(bool(start_prefix), "missing_fixture_standing_line")
    child_id = create_native_session(
        client,
        stack.base_url,
        harness="codex",
        metadata={**metadata, "title": "Proof child", "parent_session_id": parent_id},
        model=CHILD_MODEL,
    )["session_id"]
    child = store.get_conversation(child_id)
    require(
        child is not None
        and child.parent_conversation_id == parent_id
        and child.runner_id == stack.runner_id,
        "proof_child_did_not_inherit_parent_binding",
    )
    return parent_id, child_id, store, start_prefix


def stop_fixture_processes(stack: Any, root: Path, tmux: Path, base_env: dict[str, str]) -> None:
    """Snapshot descendants by owned PID, then close only private terminal sockets."""
    import psutil

    from tests._helpers.live_server import terminate_process

    def sockets() -> set[Path]:
        return {path for path in (root / "tmp").glob("**/tmux.sock") if path.is_socket()}

    def tmux_call(path: Path, *args: str, capture: bool = False) -> subprocess.CompletedProcess:
        check_socket_path(path, root)
        return subprocess.run(
            [str(tmux), "-S", str(path), *args],
            cwd=root,
            env=base_env,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )

    descendants: dict[int, psutil.Process] = {}

    def collect_terminal(path: Path) -> None:
        server = tmux_call(path, "display-message", "-p", "#{pid}", capture=True)
        if server.returncode == 0:
            pid = server.stdout.strip()
            require(pid.isdigit() and 1 < int(pid) != os.getpid(), "owned_tmux_pid_invalid")
            with contextlib.suppress(psutil.NoSuchProcess):
                child = psutil.Process(int(pid))
                descendants[child.pid] = child
                descendants.update((proc.pid, proc) for proc in child.children(recursive=True))

    for proc in (stack.server, stack.runner):
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(psutil.NoSuchProcess):
                descendants.update(
                    (child.pid, child)
                    for child in psutil.Process(proc.pid).children(recursive=True)
                )
    before_stop = sockets()
    for path in before_stop:
        collect_terminal(path)
    terminate_process(stack.runner)
    terminate_process(stack.server)
    remaining = sockets()
    for path in remaining - before_stop:
        collect_terminal(path)
    for path in remaining:
        tmux_call(path, "kill-server")
    for proc in descendants.values():
        with contextlib.suppress(psutil.NoSuchProcess):
            proc.terminate()
    _, alive = psutil.wait_procs(descendants.values(), timeout=3)
    for proc in alive:
        with contextlib.suppress(psutil.NoSuchProcess):
            proc.kill()
    _, alive = psutil.wait_procs(alive, timeout=3)
    require(not alive, "fixture_descendants_survived_cleanup")
    for path in sockets():
        result = tmux_call(path, "display-message", "-p", "#{pid}")
        require(result.returncode != 0, "fixture_tmux_server_survived_cleanup")


async def prove(root: Path, codex: Path, tmux: Path, outcome: str) -> None:
    import secrets

    import httpx

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
    from tests._helpers.server_runner import ServerRunner

    observer = (
        f"import sys; sys.path.insert(0, {str(CHECKOUT)!r}); "
        "from tests.e2e_ui.approvals.run_codex_decline_guidance_proof import install_observer; "
    )
    with (
        model_server(outcome) as model,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as observe,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as edges,
        contextlib.ExitStack() as owned,
    ):
        workspace = root / "work"
        base, env = fixture_environment(root, workspace, codex, tmux, model)
        check_socket_path(Path(env["PROOF_SOCKET"]), root)
        check_socket_path(root / "tmp" / "omnigent-terminal-00000000" / "tmux.sock", root)
        check_socket_path(
            root / "home" / ".omnigent" / "codex-native" / ("0" * 32) / "app-server.sock",
            root,
        )
        observe.bind(env["PROOF_SOCKET"])
        observe.setblocking(False)
        edges.bind(str(root / "edges.sock"))
        edges.setblocking(False)
        binding = secrets.token_urlsafe(32)
        stack = ServerRunner(
            root,
            owned,
            server_bootstrap=(
                observer + "install_observer('server'); " + "from omnigent.cli import main; main()"
            ),
            server_env=env,
            base_env=base,
            server_cwd=workspace,
            workspace=workspace,
            database_uri=None,
            artifact_location=None,
            binding_token=binding,
            health_timeout=60,
            poll_interval=0.5,
        )
        phase = "server_start"
        try:
            stack.start_server(wait_ready=False)
            headers = {"x-omnigent-background-session-titles": "off"}
            async with (
                httpx.AsyncClient(
                    base_url=stack.base_url, headers=headers, trust_env=False, timeout=30
                ) as client,
                httpx.AsyncClient(
                    base_url=stack.base_url,
                    headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
                    trust_env=False,
                    timeout=10,
                ) as actor,
            ):
                require(stack.server is not None, "fixture_server_not_started")
                await await_server(client, stack.server)
                phase = "runner_registration"
                stack.start_runner(
                    bootstrap=(
                        observer
                        + "install_observer('runner'); "
                        + "import runpy; "
                        + "runpy.run_module('omnigent.runner._entry', run_name='__main__')"
                    ),
                    env=env,
                    cwd=workspace,
                    wait_ready=False,
                )
                await wait_observation(observe, "runner_registered")
                phase = "fixture_session_setup"
                with httpx.Client(
                    base_url=stack.base_url, headers=headers, trust_env=False, timeout=30
                ) as setup:
                    parent_id, child_id, store, model.start_prefix = seed_sessions(stack, setup)
                model.child = child_id
                model.threads = lambda: (
                    bound_thread(stack.runner_home, store, parent_id),
                    bound_thread(stack.runner_home, store, child_id),
                )
                evidence(
                    "setup", outcome=outcome, loopback_provider=True, bound_parent_and_child=True
                )
                phase = "journey"
                async with asyncio.timeout(180):
                    await guarded_journey(
                        client=client,
                        actor=actor,
                        stack=stack,
                        root=root,
                        model=model,
                        parent_id=parent_id,
                        child_id=child_id,
                        store=store,
                        observe=observe,
                    )
        except (Exception, KeyboardInterrupt) as exc:
            evidence(
                "case_failed",
                outcome=outcome,
                at=phase,
                code=str(exc) if isinstance(exc, ProofFailure) else type(exc).__name__,
            )
            raise
        finally:
            model.stop.set()
            try:
                known, present = sentinel_state(workspace / "denied.txt")
                evidence("sentinel_before_teardown", observable=known, present=present)
                if sys.exc_info()[0] is None:
                    require(known and not present, "declined_operation_not_excluded")
            finally:
                try:
                    stop_fixture_processes(stack, root, tmux, base)
                finally:
                    records = []
                    with contextlib.suppress(OSError, ValueError):
                        for _ in range(64):
                            records.append(json.loads(edges.recv(512)))
                    report_approval_edges(records, model.first_result_ns)
                    with model.lock:
                        for index, row in enumerate(model.observations, 1):
                            evidence("request_shape", ordinal=index, **row)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path, help="absolute verified Codex binary")
    parser.add_argument(
        "--tmux", type=Path, help="absolute tmux binary, or use an installed binary"
    )
    args = parser.parse_args()
    # Re-exec is unnecessary. Set the proof process's environment before any
    # repository imports or temporary children so library discovery is local.
    os.environ.clear()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(CHECKOUT))
    os.chdir(CHECKOUT)
    outcome = "setup"
    try:
        require(
            args.codex.is_absolute() and args.codex.is_file(), "absolute_codex_binary_required"
        )
        tmux = args.tmux
        if tmux is None:
            search = os.pathsep.join((str(args.codex.parent), "/usr/bin", "/bin"))
            resolved = shutil.which("tmux", path=search)
            require(resolved is not None, "tmux_binary_required")
            tmux = Path(resolved)
        require(tmux.is_absolute() and tmux.is_file(), "absolute_tmux_binary_required")
        require(
            not any(
                Path("/etc/codex", name).exists()
                for name in ("config.toml", "managed_config.toml", "requirements.toml")
            ),
            "system_codex_config_present",
        )
        signal.signal(signal.SIGALRM, on_timeout)
        signal.signal(signal.SIGTERM, on_timeout)
        signal.alarm(540)
        for outcome in ("continued", "blocked"):
            with tempfile.TemporaryDirectory(prefix="d", dir="/tmp") as directory:
                root = Path(directory)
                os.environ.update(
                    HOME=str(root / "home"),
                    TMPDIR=str(root / "tmp"),
                    OMNIGENT_DATA_DIR=str(root / "proof"),
                    OMNIGENT_CONFIG_HOME=str(root / "cfg"),
                    CODEX_HOME=str(root / "codex"),
                    OMNIGENT_DISABLE_TELEMETRY="1",
                    OTEL_SDK_DISABLED="true",
                )
                tempfile.tempdir = str(root / "tmp")
                try:
                    asyncio.run(prove(root, args.codex, tmux, outcome))
                finally:
                    tempfile.tempdir = None
        evidence("complete", cases_passed=2)
    except ProofFailure as exc:
        evidence("failed", outcome=outcome, code=str(exc))
        return 1
    except (Exception, KeyboardInterrupt) as exc:
        evidence("failed", outcome=outcome, code=type(exc).__name__)
        return 1
    finally:
        signal.alarm(0)
    return 0


def on_timeout(_signum: int, _frame: object) -> None:
    raise ProofFailure("runtime_interrupted_or_timed_out")


if __name__ == "__main__":
    raise SystemExit(main())
