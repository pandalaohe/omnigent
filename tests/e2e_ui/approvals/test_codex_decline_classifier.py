"""Offline phase checks without a server, credentials or a running native client."""

import errno
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.e2e_ui.approvals import run_codex_decline_guidance_proof as proof


async def _neutral_events(side: str) -> None:
    """Run after the proof bootstrap in a clean interpreter, without starting an app."""
    if side == "server":
        from omnigent.cli import main
        from omnigent.server.child_approvals import publish_request_locked

        assert callable(main)
        # A non-card event with a different target cannot create an offer.
        ticket = await publish_request_locked(
            "control",
            {
                "type": "session.heartbeat",
                "elicitation_id": "control",
                "params": {"phase": "codex_command_approval", "target_session_id": "other"},
            },
            None,
        )
        assert ticket is None
        return

    import httpx

    from omnigent.harnesses.codex_native import forwarder
    from omnigent.runner import _entry
    from tests.harnesses.codex_native.session._support import (
        _elicitation_tracker,
        _FakeCodexAppServerClient,
        _usage_coalescer,
    )

    assert callable(_entry.create_app)
    tracker = _elicitation_tracker()
    client = _FakeCodexAppServerClient()
    transport = httpx.MockTransport(lambda _: httpx.Response(204))
    async with httpx.AsyncClient(
        base_url="http://localhost", transport=transport, trust_env=False
    ) as http:
        for event in (
            {"id": 1, "method": "item/commandExecution/requestApproval", "params": {}},
            {
                "method": "item/completed",
                "params": {
                    "item": {"type": "commandExecution", "id": "control", "status": "failed"}
                },
            },
        ):
            await forwarder._handle_event(
                http,
                session_id="control",
                bridge_dir=Path.cwd(),
                event=event,
                usage_coalescer=_usage_coalescer(http),
                elicitation_tracker=tracker,
                codex_client=client,
            )
            await tracker.drain()
    assert not client.responses


@unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name == "posix", "Unix datagram fixture")
class ObserverChannelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="edge-", dir="/tmp"))
        )
        self.required = self.receiver("observe.sock")
        self.enterContext(
            patch.dict(os.environ, {"PROOF_SOCKET": str(self.root / "observe.sock")})
        )

    def receiver(self, name: str) -> socket.socket:
        sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        sock.bind(str(self.root / name))
        sock.setblocking(False)
        return sock

    def test_bootstrap_callbacks_send_only_diagnostics(self) -> None:
        from tests._helpers.live_server import isolated_process_env

        edges = self.receiver("edges.sock")
        for side in ("server", "runner"):
            home = self.root / side
            home.mkdir()
            env = isolated_process_env(
                home,
                {"PROOF_SOCKET": os.environ["PROOF_SOCKET"]},
                {"TMPDIR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1", "PATH": os.defpath},
            )
            boot = (
                f"import sys; sys.path.insert(0, {str(proof.CHECKOUT)!r}); "
                f"from {proof.__name__} import install_observer; "
                f"install_observer({side!r}); "
                "import asyncio; from tests.e2e_ui.approvals.test_codex_decline_classifier "
                "import _neutral_events; "
                f"asyncio.run(_neutral_events({side!r}))"
            )
            result = subprocess.run(
                [sys.executable, "-c", boot],
                env=env,
                cwd=self.root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, side)
        rows = [json.loads(edges.recv(512)) for _ in range(4)]
        self.assertEqual(
            [r["phase"] for r in rows],
            ["card_published", "hook_entered", "hook_returned", "command_finished"],
        )
        self.assertFalse(rows[0]["ticket"] or rows[0]["answer_offer"] or rows[2]["typed_decline"])
        self.assertTrue(rows[3]["native_failed"])
        self.assertFalse(rows[3]["action_match"] or rows[3]["call_match"])
        self.assertTrue(
            all(type(v) in (int, bool) for r in rows for k, v in r.items() if k != "phase")
        )
        for channel in (edges, self.required):
            with self.assertRaises(BlockingIOError):
                channel.recv(512)
        with self.assertRaises(proof.ProofFailure):
            proof.receipt_binding(
                Mock(get_detached_card=Mock(return_value=None)), "control", "control", {}
            )
        with self.assertRaises(proof.ProofFailure):
            proof.native_receipt(rows, "control")

    def assert_isolated(self) -> None:
        proof.observation("hook_entered", at=1)
        proof.observation("neutral_control")
        self.assertEqual(json.loads(self.required.recv(512)), {"phase": "neutral_control"})
        with self.assertRaises(BlockingIOError):
            self.required.recv(512)

    def test_missing_and_closed_channel(self) -> None:
        self.assert_isolated()
        self.receiver("edges.sock").close()
        self.assert_isolated()

    def test_full_channel(self) -> None:
        edges = self.receiver("edges.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            for _ in range(4096):
                try:
                    sender.sendto(b"x", edges.getsockname())
                except OSError as exc:
                    self.assertIn(exc.errno, {errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS})
                    break
            else:
                self.fail("queue saturation was not demonstrated")
        self.assert_isolated()


class ClassifierTest(unittest.TestCase):
    def setUp(self) -> None:
        self.model = object.__new__(proof.Model)
        self.model.child = "child"
        self.model.start_prefix = "synthetic prefix"
        self.model.stop = threading.Event()
        self.model.seen = set()
        self.model.observations = []
        self.model.first_result_ns = None
        self.model.denied_calls = self.model.answer_calls = self.model.guidance_requests = 0
        self.model.threads = Mock(return_value=("parent-thread", "child-thread"))
        self.body = {
            "prompt_cache_key": "child-thread",
            "input": [{"role": "user", "content": proof.START_MARKER}],
            "tools": [{"type": "function", "name": "exec_command"}],
        }

    def passive(self, body: dict) -> None:
        gate = self.model.classify(body)
        self.assertEqual(gate.phase, "auxiliary")
        self.assertNotIn(b"function_call", gate.reply)
        self.assertEqual(self.model.denied_calls + self.model.answer_calls, 0)
        self.assertFalse(self.model.seen)

    def test_no_tools_and_title_echo_leave_start_available(self) -> None:
        for tools in ({}, {"tools": None}, {"tools": []}):
            self.passive({k: v for k, v in self.body.items() if k != "tools"} | tools)
        self.passive({**self.body, "prompt_cache_key": "title-thread"})
        self.passive(
            {**self.body, "input": [{"role": "user", "content": "echo " + proof.START_MARKER}]}
        )
        self.assertEqual(self.model.classify(self.body).phase, "request_command")
        self.assertEqual(self.model.denied_calls, 1)

    def test_observations_cover_early_returns_and_positive_without_retaining_input(self) -> None:
        echo = {"role": "user", "content": "private echo " + proof.START_MARKER}
        for field, tools in (("absent", {}), ("null", {"tools": None}), ("empty", {"tools": []})):
            self.passive({"input": [echo], "prompt_cache_key": "other", **tools})
            row = self.model.observations[-1]
            for flag in (
                "tools_" + field,
                "inert_no_tools",
                "embedded",
                "mismatch",
                "child_bound",
            ):
                self.assertTrue(row[flag])
        self.passive({**self.body, "prompt_cache_key": None})
        self.assertTrue(self.model.observations[-1]["inert_no_key"])
        self.model.threads.return_value = (None, None)
        self.passive(self.body)
        self.assertFalse(self.model.observations[-1]["child_bound"])
        self.assertTrue(self.model.observations[-1]["inert_unmatched"])
        self.model.threads.return_value = ("parent-thread", "child-thread")
        self.assertEqual(self.model.classify(self.body).phase, "request_command")
        row = self.model.observations[-1]
        for flag in (
            "tools_present",
            "first_command",
            "bare",
            "child_match",
            "last_exact",
            "eligible_function",
            "request_command",
        ):
            self.assertTrue(row[flag])
        self.assertEqual(self.model.threads.call_count, 6)
        for record in self.model.observations:
            self.assertTrue(all(type(v) in (int, bool) and 0 <= v <= 128 for v in record.values()))
        self.assertNotIn("private echo", json.dumps(self.model.observations))

    def test_no_phase_and_stale_boundaries(self) -> None:
        def message(text: str) -> dict:
            return {"role": "user", "content": text}

        for flag, texts in (
            ("blank", [""]),
            ("no_phase", ["echo " + proof.START_MARKER]),
            ("older_start", [proof.START_MARKER, "other"]),
            ("older_offer", [proof.OFFER_PREFIX + "test", "other"]),
            ("older_guidance", [proof.GUIDANCE_PREFIX + "test", "other"]),
        ):
            key = "parent-thread" if flag == "older_offer" else "child-thread"
            self.passive(
                {**self.body, "prompt_cache_key": key, "input": [message(t) for t in texts]}
            )
            self.assertTrue(self.model.observations[-1]["inert_" + flag])

    def test_changed_binding_cannot_release_action(self) -> None:
        gate = self.model.classify(self.body)
        self.model.check_delivery(gate, self.body)
        for pair in (
            ("parent-thread", None),
            ("child-thread", "child-thread"),
            ("parent-thread", "new"),
        ):
            self.model.threads.return_value = pair
            with self.assertRaises(proof.ProofFailure):
                self.model.check_delivery(gate, self.body)

    def test_observation_does_not_override_inert_precheck(self) -> None:
        for items in (None, [{"role": "user", "type": []}]):
            self.passive({"input": items})
            self.assertTrue(self.model.observations[-1]["invalid_structure"])
            self.assertTrue(self.model.observations[-1]["inert_no_tools"])

    def test_namespace_is_structural_and_observation_count_bounded(self) -> None:
        for group, flag in (
            ("functions", "functions_group"),
            ("mcp__omnigent", "mcp_group"),
            ("private group", "other_group"),
        ):
            tool = {
                "type": "namespace",
                "name": group,
                "tools": [{"type": "function", "name": "shell_command"}],
            }
            self.passive({**self.body, "tools": [tool], "prompt_cache_key": "different"})
            row = self.model.observations[-1]
            self.assertTrue(row[flag] and row["second_command"])
            self.assertFalse(row["eligible_function"])
            self.assertNotIn("private group", json.dumps(row))
        for _ in range(40):
            self.passive({})
        self.assertEqual(len(self.model.observations), 32)

    def test_wrong_shared_or_missing_actor(self) -> None:
        self.passive({**self.body, "prompt_cache_key": None})
        for parent in ("parent-thread", "child-thread"):
            self.model.threads.return_value = (parent, "child-thread")
            with self.assertRaises(proof.ProofFailure):
                self.model.classify({**self.body, "prompt_cache_key": parent})
        self.assertEqual(self.model.denied_calls, 0)

    def test_split_echo_is_not_an_independent_input(self) -> None:
        parts = [
            {"type": "input_text", "text": text} for text in ("summarize", proof.START_MARKER)
        ]
        self.passive({**self.body, "input": [{"role": "user", "content": parts}]})
        self.passive(
            {**self.body, "input": [*self.body["input"], {"role": "user", "content": parts}]}
        )

    def test_first_message_framework_sequence(self) -> None:
        from omnigent.inner.codex_native_executor import _content_to_input_items
        from omnigent.server.child_approvals import APPROVAL_KIND
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.standing_approval import (
            STANDING_APPROVAL_LABEL_KEY,
            StandingApprovalService,
            standing_approval_line,
        )

        record = {"kinds": [APPROVAL_KIND], "exceptions": [], "since": 1, "events": []}
        parent = SimpleNamespace(
            id="parent",
            parent_conversation_id=None,
            labels={STANDING_APPROVAL_LABEL_KEY: json.dumps(record)},
        )
        child = SimpleNamespace(id="child", parent_conversation_id=parent.id)
        store = Mock()
        store.get_conversation.side_effect = {parent.id: parent, child.id: child}.get
        store.list_items.return_value.data = []
        message = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": proof.START_MARKER}]},
        )
        prepared = StandingApprovalService(store).first_message(child, message)
        native = _content_to_input_items(prepared.data["content"], Path("."))
        self.model.start_prefix = standing_approval_line(record)
        self.assertTrue(
            native
            == [
                {"type": "text", "text": self.model.start_prefix},
                {"type": "text", "text": proof.START_MARKER},
            ]
        )
        parts = [{"type": "input_text", "text": part["text"]} for part in native]
        body = {**self.body, "input": [{"type": "message", "role": "user", "content": parts}]}
        self.assertEqual(self.model.classify(body).phase, "request_command")
        self.assertTrue(self.model.observations[-1]["seeded_start_match"])
        self.assertFalse(self.model.start_prefix in json.dumps(self.model.observations))
        self.model.seen.add("request_command")
        with self.assertRaises(proof.ProofFailure):
            self.model.classify(body)
        self.assertEqual(self.model.denied_calls, 1)

    def test_multipart_requires_whole_ordered_input_and_bound_child(self) -> None:
        prefix = {"type": "input_text", "text": self.model.start_prefix}
        marker = {"type": "input_text", "text": proof.START_MARKER}

        def request(parts: list[dict], key: str = "child-thread") -> dict:
            return {
                **self.body,
                "prompt_cache_key": key,
                "input": [{"role": "user", "type": "message", "content": parts}],
            }

        for parts in (
            [{**prefix, "text": "unknown"}, marker],
            [marker, prefix],
            [prefix, prefix, marker],
            [prefix, marker, marker],
            [prefix, {**marker, "text": "echo " + proof.START_MARKER}],
            [{**prefix, "text": "echo " + self.model.start_prefix}, marker],
            [{**prefix, "type": "text"}, marker],
            [prefix, {**marker, "extra": True}],
        ):
            self.passive(request(parts))
        self.passive(request([prefix, marker], "title-thread"))
        self.passive({**request([prefix, marker]), "tools": []})
        original = request([prefix, marker])
        self.passive(
            {**original, "input": [*original["input"], {"role": "assistant", "content": "echo"}]}
        )
        with self.assertRaises(proof.ProofFailure):
            self.model.classify({**original, "input": original["input"] * 2})
        with self.assertRaises(proof.ProofFailure):
            self.model.classify(request([prefix, marker], "parent-thread"))
        with self.assertRaises(proof.ProofFailure):
            self.model.classify(
                {
                    **request([prefix, marker]),
                    "tools": [{"type": "custom", "name": "exec_command"}],
                }
            )
        self.assertEqual(self.model.denied_calls, 0)

    def test_decline_requires_entire_native_result(self) -> None:
        self.model.seen.add("request_command")
        output = {"type": "function_call_output", "call_id": "proof-denied"}
        for result in ("not rejected by user", {"note": "rejected by user"}, '"rejected by user"'):
            with self.assertRaises(proof.ProofFailure):
                self.model.classify({**self.body, "input": [{**output, "output": result}]})
        result = (
            r'exec_command failed: CreateProcess { message: "Rejected(\"rejected by user\")" }'
        )
        gate = self.model.classify({**self.body, "input": [{**output, "output": result}]})
        self.assertEqual(gate.phase, "command_declined")

    def test_result_observation_never_grants_a_decline(self) -> None:
        self.model.seen.add("request_command")
        for value, flag in (
            ("generic failure", "result_text"),
            ("exec command rejected by user", "normalized_rejection"),
            ([{"type": "input_text", "text": "rejected by user"}], "result_parts"),
            ({"status": "declined"}, "result_other"),
        ):
            output = {"type": "function_call_output", "call_id": "proof-denied", "output": value}
            with self.assertRaises(proof.ProofFailure):
                self.model.classify({**self.body, "input": [output]})
            row = self.model.observations[-1]
            self.assertTrue(row[flag])
            self.assertFalse(row["exact_decline"])
            self.assertFalse(any(isinstance(v, str) for v in row.values()))
        self.assertEqual(self.model.answer_calls, 0)

    def test_progress_requires_unique_completed_verification_after_latest_receipt(self) -> None:
        receipt = {
            "item": {"type": "userMessage", "clientId": "guidance"},
            "completedAtMs": 100,
        }
        command = {
            "type": "commandExecution",
            "command": proof.VERIFY_COMMAND,
            "source": "unifiedExecStartup",
            "status": "completed",
            "exitCode": 0,
        }
        work = {"item": command, "startedAtMs": 101, "completedAtMs": 102}

        def confirmed(entries):
            stamp = proof.native_receipt(entries, "guidance")
            return proof.independent_work_started_after_receipt(entries, "guidance", stamp)

        for source in ("agent", "unifiedExecStartup"):
            self.assertTrue(confirmed([{**work, "item": {**command, "source": source}}, receipt]))
        for change in (
            {"source": "unifiedExecInteraction"},
            {"source": "userShell"},
            {"source": "unknown"},
            {"pluginId": "plugin"},
            {"scriptPath": "script"},
            {"command": "echo " + proof.VERIFY_COMMAND},
            {"status": "inProgress"},
            {"status": "failed"},
            {"exitCode": 1},
            {"exitCode": False},
        ):
            with self.subTest(change=change):
                self.assertFalse(confirmed([{**work, "item": {**command, **change}}, receipt]))
        later = {"item": {"type": "userMessage", "clientId": "later"}}
        for entries in (
            [receipt],
            [receipt, work],
            [work, work, receipt],
            [later, work, receipt],
            [work, later, receipt],
            [{**work, "startedAtMs": 100}, receipt],
            [{**work, "completedAtMs": None}, receipt],
            [{**work, "completedAtMs": 99}, receipt],
        ):
            self.assertFalse(confirmed(entries))
        for entries in ([work], [work, receipt, receipt], [work, {**receipt, "completedAtMs": 0}]):
            with self.assertRaises(proof.ProofFailure):
                confirmed(entries)

    def test_command_status_is_not_a_user_decision(self) -> None:
        item = {
            "type": "commandExecution",
            "source": "agent",
            "command": proof.DENIED_COMMAND,
            "id": "proof-denied",
            "aggregatedOutput": "private sample",
        }
        for status in ("failed", "declined", "completed", "unknown"):
            facts = proof.command_facts({**item, "status": status})
            self.assertEqual(facts["native_declined"], status == "declined")
            self.assertEqual(facts["native_failed"], status == "failed")
            self.assertTrue(facts["action_match"] and facts["call_match"])
            self.assertTrue(all(type(v) is bool for v in facts.values()))
        self.assertFalse(proof.command_facts({**item, "id": "other"})["call_match"])
        self.assertFalse(proof.command_facts({**item, "command": "other"})["action_match"])

    def test_edge_report_keeps_order_and_flags_together(self) -> None:
        with patch.object(proof, "evidence") as emit:
            proof.report_approval_edges(
                [
                    {"phase": "card_published", "ticket": False, "at": 1, "private": "ignored"},
                    {"phase": "card_published", "ticket": True, "at": 3, "answer_offer": True},
                ],
                2,
            )
        details = [
            call.kwargs for call in emit.call_args_list if call.args == ("card_published_detail",)
        ]
        self.assertEqual(
            [(r["ticket"], r["before_result"]) for r in details], [(False, True), (True, False)]
        )
        self.assertTrue(all("at" not in r and "private" not in r for r in details))

    def test_publication_requires_offered_answer_and_guidance(self) -> None:
        params = {
            "phase": "codex_command_approval",
            "async_kind": "approval",
            "decline_guidance_v1": True,
            "triage": {
                "state": "offered",
                "mode": "answer",
                "root_session_id": "parent",
                "offer_id": "offer",
            },
        }
        self.assertTrue(proof.card_facts(params)["answer_offer"])
        for bad in ({"triage": {}}, {"async_kind": "question"}, {"decline_guidance_v1": False}):
            self.assertFalse(proof.card_facts({**params, **bad})["answer_offer"])
        self.assertTrue(all(type(v) is bool for v in proof.card_facts(params).values()))

    def test_sentinel_observation_distinguishes_absence_from_error(self) -> None:
        path = Mock()
        for error, expected in (
            (FileNotFoundError, (True, False)),
            (PermissionError, (False, False)),
            (None, (True, True)),
        ):
            path.lstat.side_effect = error
            self.assertEqual(proof.sentinel_state(path), expected)

    def test_wrong_tool_or_mixed_input_cannot_issue_command(self) -> None:
        with self.assertRaises(proof.ProofFailure):
            self.model.classify(
                {**self.body, "tools": [{"type": "custom", "name": "exec_command"}]}
            )
        with self.assertRaises(proof.ProofFailure):
            self.model.classify(
                {
                    **self.body,
                    "input": [
                        *self.body["input"],
                        {"role": "user", "content": proof.OFFER_PREFIX + "conflicting offer]"},
                    ],
                }
            )
        self.assertEqual(self.model.denied_calls, 0)

    def test_parent_offer_requires_exact_action(self) -> None:
        offer = {
            "session_id": "child",
            "elicitation_id": "a" * 32,
            "mode": "answer",
            "source": "codex_command_approval",
            "decline_guidance_v1": True,
            "truncated": False,
            "action": "echo " + proof.DENIED_COMMAND,
        }

        def classify() -> proof.ModelGate:
            return self.model.classify(
                {
                    "prompt_cache_key": "parent-thread",
                    "input": [
                        {
                            "role": "user",
                            "content": proof.OFFER_PREFIX + "test\n" + json.dumps(offer) + "]",
                        }
                    ],
                    "tools": [{"type": "function", "name": "sys_approval_answer"}],
                }
            )

        with self.assertRaises(proof.ProofFailure):
            classify()
        self.assertEqual(self.model.answer_calls, 0)
        offer["action"] = proof.DENIED_COMMAND
        gate = classify()
        self.assertEqual(gate.phase, "offered")
        self.assertFalse(gate.release.is_set())
        body = {"prompt_cache_key": "parent-thread"}
        self.model.check_delivery(gate, body)
        self.model.threads.return_value = ("replacement", "child-thread")
        with self.assertRaises(proof.ProofFailure):
            self.model.check_delivery(gate, body)
        self.model.threads.return_value = ("parent-thread", "child-thread")
        self.model.seen.add("offered")
        with self.assertRaises(proof.ProofFailure):
            classify()
        self.assertEqual(self.model.answer_calls, 1)

    def test_mismatched_offer_never_released_for_delivery(self) -> None:
        gates = proof.Gates(self.model)
        gate = proof.ModelGate("offered", b"", {"elicitation_id": "expected"})
        gates.received["offered"] = gate
        with self.assertRaises(proof.ProofFailure):
            gates.release_offer("other")
        self.assertFalse(gate.release.is_set())
        gates.stop()
        self.assertTrue(self.model.stop.is_set())
        self.assertTrue(gate.release.is_set())
        with self.assertRaises(proof.ProofFailure):
            gates.release_offer("expected")


class PassiveEdgeTest(unittest.IsolatedAsyncioTestCase):
    def test_full_diagnostics_do_not_displace_required_receipts(self) -> None:
        destinations = []

        def send(_payload: bytes, path: str) -> None:
            destinations.append(path)
            if path == "edges.sock":
                raise BlockingIOError

        with (
            patch.dict(proof.os.environ, {"PROOF_SOCKET": "required.sock"}),
            patch.object(proof.socket, "socket") as factory,
        ):
            sender = factory.return_value.__enter__.return_value
            sender.sendto.side_effect = send
            proof.observation("hook_entered", at=1)
            sender.setblocking.assert_called_once_with(False)
            proof.observation("runner_guidance_response", accepted=True)
            sender.settimeout.assert_called_once_with(0.2)
            self.assertEqual(destinations, ["edges.sock", "required.sock"])

    async def test_observe_only_original_hook_and_live_completion(self) -> None:
        from omnigent.harnesses.codex_native import forwarder

        event = {"method": "item/commandExecution/requestApproval"}
        completed = {"item": {"type": "commandExecution", "status": "failed"}}
        with (
            patch.object(proof, "observation") as observe,
            patch.object(
                forwarder, "_post_codex_elicitation_request", new_callable=AsyncMock
            ) as post,
            patch.object(forwarder, "_handle_completed_event", new_callable=AsyncMock) as complete,
        ):
            proof.observe_approval_edges("runner")
            for status, body, expected in (
                (200, b'{"decision":"decline"}', True),
                (400, b'{"decision":"decline"}', False),
                (200, b'{"error":"decline"}', False),
                (200, b"not json", False),
            ):
                response = SimpleNamespace(status_code=status, content=body)
                post.return_value = response
                result = await forwarder._post_codex_elicitation_request(
                    None, "child", event=event
                )
                self.assertIs(result, response)
                self.assertEqual(observe.call_args.kwargs["typed_decline"], expected)
            self.assertEqual(post.await_count, 4)
            observe.reset_mock()
            for replay in (True, False):
                await forwarder._handle_completed_event(None, params=completed, is_replay=replay)
            self.assertEqual(complete.await_count, 2)
            self.assertEqual(observe.call_count, 1)
            self.assertTrue(observe.call_args.kwargs["native_failed"])

    async def test_publication_reported_only_after_original_returns(self) -> None:
        from omnigent.server import child_approvals

        event = {"params": {"phase": "codex_command_approval", "async_kind": "approval"}}
        with (
            patch.object(proof, "observation") as observe,
            patch.object(
                child_approvals, "publish_request_locked", new_callable=AsyncMock
            ) as publish,
        ):
            proof.observe_approval_edges("server")
            publish.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                await child_approvals.publish_request_locked("child", event, None)
            observe.assert_not_called()
            publish.side_effect = None
            publish.return_value = None
            self.assertIsNone(await child_approvals.publish_request_locked("child", event, None))
            self.assertFalse(observe.call_args.kwargs["ticket"])
            self.assertEqual(publish.await_count, 2)
