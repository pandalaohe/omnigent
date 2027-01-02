"""Session Choice must dispatch the same AG member it scored."""

import asyncio
import hashlib
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from omnigent.entities import Conversation
from omnigent.server.agent_quota import AgentQuotaService, QuotaContext
from omnigent.server.session_choice import ChoiceRequest, SessionChoice, choose
from omnigent.server.session_choice_runtime import (
    choice_labels,
    limit_receipt,
    with_resolved_quotas,
)
from omnigent.usage import ag_router
from omnigent.usage.account_groups import account_group_view
from omnigent.usage.contract import (
    AccountGroupSection,
    QuotaResolution,
    UsageAccountView,
    UsageReportV2,
    UsageWindowView,
)
from omnigent.usage.routes import decode_harness_routes

NOW = 1800000000.0
MODEL = "gemini-pro-orchestrator-neon"
POOL = "gemini"
ACCOUNTS = ["antigravity-one", "antigravity-two", "antigravity-three"]
IDS = [
    "gw-"
    + hashlib.sha256(json.dumps([a, "group", POOL], separators=(",", ":")).encode()).hexdigest()[
        :28
    ]
    for a in ACCOUNTS
]


def scenario(
    remaining=(3.06154, 98, 96),
    *,
    order=(0, 1, 2),
    stale=(),
    host="east",
    fresh=True,
    age=0,
    meter=POOL,
    service=None,
    now=NOW,
    want_record=False,
    preset=None,
):
    settings = SessionChoice.model_validate(
        {
            "enabled": True,
            "presets": (
                [
                    {
                        "id": "fixed",
                        "name": "Fixed",
                        "links": [{"agent": "orch", "model": MODEL, "meter": preset}],
                    }
                ]
                if preset
                else []
            ),
            "workTypes": [{"id": "debug", "label": "Debug"}],
            "hosts": {
                host: {"debug": [[{"links": [{"agent": "orch", "model": MODEL, "meter": meter}]}]]}
            },
            "limits": {POOL: {"reserve": {"mode": "total", "window": "7d", "pct": 4}}},
        }
    )
    members = {}
    for i, (key, value) in enumerate(zip(IDS, remaining, strict=True)):
        members[key] = UsageAccountView(
            id=key,
            kind="account",
            display_name=f"Member {i}",
            product="antigravity",
            read_at=NOW - 10 - i,
            freshness="old" if i in stale else "fresh",
            state="ok",
            deciding_window="5h",
            windows=[
                UsageWindowView(
                    id=name,
                    kind=kind,
                    state="ok",
                    remaining_pct=pct,
                    percent_used=100 - pct,
                    resets_at=NOW + seconds,
                    window_minutes=minutes,
                )
                for name, kind, pct, seconds, minutes in [
                    ("5h", "session", 80 - i, 500 - i, 300),
                    ("7d", "weekly", value, 10000 - i, 10080),
                ]
            ],
        )
    declaration = AccountGroupSection.model_validate(
        {
            "members": [{"account_id": key} for key in reversed(IDS)],
            "pick": IDS[0],
            "host_picks": {host: IDS[0]},
        }
    )
    view = account_group_view(
        POOL,
        declaration,
        members,
        router_fresh=fresh,
        product="antigravity",
        now=NOW,
        read_at=NOW - 2,
        model=MODEL,
        host_id=host,
    )
    route = decode_harness_routes(
        {
            "antigravity": {
                "launcher": True,
                "ag_members": {POOL: [IDS[i] for i in order]},
                "ag_observed_at": now - age,
            }
        }
    )["antigravity"]
    request = ChoiceRequest(
        "owner",
        host,
        {"orch": "antigravity"},
        harnesses={"orch": "ag-acp"},
        pin="fixed" if preset else None,
        host_routes={"antigravity": route},
    )

    def resolve(owner, queries, now, **kwargs):
        return [
            QuotaResolution(view=view, matched_claim=True, claim_source="router") for _ in queries
        ]

    app = SimpleNamespace(
        state=SimpleNamespace(agent_quota_service=SimpleNamespace(resolve_quotas_batch=resolve))
    )
    if service:
        app.state.agent_quota_service = service
    resolved = with_resolved_quotas(app, settings, request, {}, now, work_type="debug")
    choice = choose(settings, "debug", resolved, {POOL: view}, {}, {}, {}, {}, now=now)
    result = resolved.quota_resolutions[("orch", MODEL)].view
    assert result and result.group and view.group
    if want_record:
        app.state.conversation_store = SimpleNamespace(get_conversations=lambda ids: [])
        receipt = limit_receipt(app, settings, "v", choice.link, resolved, {}, now)
        choice = replace(choice, saved_revision="v", legacy_checks=receipt["legacyChecks"])
    return choice, result, view


def real_service(now):
    service = AgentQuotaService(Mock(), None, None, None, None)

    def report(key, **data):
        service.report_account(
            "owner",
            key,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": now,
                    "fresh_until": now + 180,
                    "product": "antigravity",
                    "source": "usage",
                    "display_name": key,
                    **data,
                }
            ),
            now=now,
        )

    for i, used in enumerate([96.93846, 2.0, 4.0]):
        report(
            IDS[i],
            windows=[
                {
                    "id": "5h",
                    "kind": "session",
                    "percent_used": i + 5,
                    "window_minutes": 300,
                    "resets_at": now + 600,
                },
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": used,
                    "window_minutes": 10080,
                    "resets_at": now + 60000,
                },
            ],
        )
    report(
        POOL,
        account_group={
            "members": [{"account_id": k, "label": f"Member {i}"} for i, k in enumerate(IDS)],
            "hosts": ["east", "west"],
            "host_picks": {"east": IDS[0], "west": IDS[0]},
            "pick": IDS[0],
        },
        route={
            "product": "antigravity",
            "host_ids": ["east", "west"],
            "launcher": True,
            "models": ["gemini-"],
        },
    )
    return service


def picked(view: UsageAccountView):
    assert view.group
    return view.group.pick


class TestMemberAdmission(unittest.TestCase):
    def test_preferred_below_reserve(self):
        choice, view, raw = scenario()
        self.assertEqual(choice.outcome, "pick", choice.skipped)
        self.assertEqual(picked(view), IDS[1])
        self.assertEqual(view.read_at, NOW - 11)
        self.assertEqual({w.id: w.remaining_pct for w in view.windows}, {"5h": 79, "7d": 98})
        self.assertEqual(picked(raw), IDS[0])

    def test_order_recovery_and_reserve(self):
        self.assertEqual(picked(scenario(order=(0, 2), host="west")[1]), IDS[2])
        self.assertEqual(picked(scenario((4.01, 98, 96))[1]), IDS[0])
        choice, _, _ = scenario((4, 2, 1))
        self.assertNotEqual(choice.outcome, "pick")
        self.assertEqual(choice.skipped[0].why, "reserve")

    def test_pin_and_stale(self):
        self.assertNotEqual(scenario(order=(0,))[0].outcome, "pick")
        self.assertEqual(picked(scenario(stale=(1,))[1]), IDS[2])
        for kwargs in ({"stale": (0, 1, 2)}, {"fresh": False}, {"age": 200}, {"order": ()}):
            with self.subTest(kwargs=kwargs):
                self.assertNotEqual(scenario((80, 90, 85), **kwargs)[0].outcome, "pick")

    def test_report_to_concurrent_receipts_and_footer(self):
        now = time.time()
        service = real_service(now)

        def run(host):
            order = (0, 1, 2) if host == "east" else (0, 2)
            choice, _, _ = scenario(
                host=host, order=order, service=service, now=now, want_record=True
            )
            self.assertEqual(choice.outcome, "pick", choice.skipped)
            labels = choice_labels(choice, json.dumps([host, "orch", "launcher"]))
            binding = ag_router.session_binding(labels)
            assert binding
            return labels, json.loads(binding)["id"]

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(run, ["east", "west"]))
        self.assertEqual([r[1] for r in results], IDS[1:])
        for host, (labels, key), used in zip(["east", "west"], results, [2, 4], strict=True):
            ctx = QuotaContext(
                "owner", host, product="antigravity", model=MODEL, model_override=MODEL
            )
            conv = Conversation(
                id=host,
                root_conversation_id=host,
                host_id=host,
                labels=labels,
                model_override=MODEL,
                created_at=int(now),
                updated_at=int(now),
            )
            with patch.object(service, "context", return_value=ctx):
                self.assertIsNone(service.ag_provider_limits(conv, "owner"))
                conv.runner_id = "runner"
                conv.labels["omnigent.session_choice.ag_launch"] = json.dumps(
                    [host, "runner", key, "lease"]
                )
                snapshot = service.ag_provider_limits(conv, "owner")
                assert snapshot
                self.assertEqual(snapshot["scope"], f"Member {IDS.index(key)}")
                self.assertEqual({w["fresh_until"] for w in snapshot["windows"]}, {now + 180})
                self.assertEqual(
                    {w["label"]: w["used_percent"] for w in snapshot["windows"]}["w"], used
                )
                self.assertIsNone(service.ag_provider_limits(conv, "another"))
                self.assertIsNone(service.ag_session_member(conv, "owner", now + 3600))

    def test_bound_member_stop_uses_each_host_even_when_group_pick_is_healthy(self):
        from omnigent.server import session_choice_runtime as runtime

        async def verify():
            now = NOW
            settings = SessionChoice.model_validate(
                {
                    "enabled": True,
                    "workTypes": [],
                    "hosts": {},
                    "limits": {POOL: {"reserve": {"mode": "total", "window": "7d", "stopPct": 5}}},
                }
            )
            choice, _, _ = scenario(want_record=True)
            healthy = scenario(remaining=(98, 98, 98))[2]
            low = scenario(remaining=(98, 2, 98))[2]
            rows = [
                Conversation(
                    labels=choice_labels(choice, "route"),
                    id=host,
                    root_conversation_id=host,
                    created_at=int(now),
                    updated_at=int(now),
                    host_id=host,
                    live_status="running",
                    runner_last_seen=int(now),
                    model_override=MODEL,
                    harness_override="antigravity-native",
                )
                for host in ("east", "west")
            ]
            prefs = Mock(
                stop_line_owners=Mock(return_value=[(0, "owner", settings)]),
                choice_floor_off=Mock(return_value={}),
            )
            store = SimpleNamespace(
                list_conversations=lambda **kwargs: SimpleNamespace(
                    data=rows, has_more=False, last_id=None
                ),
                get_conversation=lambda sid: next(c for c in rows if c.id == sid),
            )
            post = AsyncMock(return_value={"stopped": False})
            service = SimpleNamespace(
                pool_readings=lambda ctx, now: {POOL: low if ctx.host_id == "east" else healthy}
            )
            app = SimpleNamespace(
                state=SimpleNamespace(
                    user_preferences_store=prefs,
                    conversation_store=store,
                    permission_store=None,
                    agent_quota_service=service,
                    quota_stop_post_event=post,
                )
            )
            with (
                patch.object(runtime, "time", SimpleNamespace(time=lambda: NOW)),
                patch("omnigent.server.session_collab.collab_owner_for", return_value="owner"),
                patch.object(runtime, "read_provider_groups", return_value={}),
                patch.object(runtime, "choice_settings", return_value=settings),
            ):
                await runtime.enforce_stop_lines(app)
                self.assertEqual([call.args[1] for call in post.await_args_list], ["east"])

        asyncio.run(verify())

    def test_launch_race_and_pin(self):
        report = {
            "selected": ACCOUNTS[0],
            "eligible": True,
            "pool": POOL,
            "candidates": [{"candidate": key, "admitted": True} for key in ACCOUNTS],
        }
        binding = json.dumps({"pool": POOL, "model": MODEL, "id": IDS[1]})
        self.assertEqual(ag_router.ordered_accounts(report, POOL), ACCOUNTS)
        self.assertEqual(ag_router.ordered_accounts(report, "claude-gpt"), [])
        self.assertEqual(
            ag_router.ordered_accounts({**report, "selected": ACCOUNTS[2]}, POOL),
            [ACCOUNTS[2], *ACCOUNTS[:2]],
        )
        pinned = {
            "selected": ACCOUNTS[1],
            "requested_account": ACCOUNTS[1],
            "pinned": True,
            "eligible": True,
            "pool": POOL,
        }
        with (
            patch.object(ag_router, "is_router_entry", return_value=True),
            patch.object(
                ag_router,
                "_router",
                side_effect=[report, pinned, report, {**pinned, "selected": ACCOUNTS[0]}, report],
            ),
        ):
            self.assertEqual(ag_router.launch_account(binding, MODEL, "agy"), ACCOUNTS[1])
            with self.assertRaises(RuntimeError):
                ag_router.launch_account(binding, MODEL, "agy")
            with (
                patch.dict(os.environ, {ag_router.ACCOUNT_ENV: ACCOUNTS[2]}),
                self.assertRaises(RuntimeError),
            ):
                ag_router.launch_account(binding, MODEL, "agy")

    def test_host_session_continuation_policy(self):
        for policy in ("always", "quota", "new_session"):
            with patch.object(
                ag_router,
                "_collab",
                return_value={"effective": {"session_continuation": policy}},
            ) as collab:
                self.assertEqual(ag_router.host_session_continuation(), policy)
                collab.assert_called_once_with("router", "ag", "host", "show", "--json")
        with patch.object(ag_router, "_collab", return_value={"effective": {}}):
            self.assertIsNone(ag_router.host_session_continuation())
            ag_router.require_ag_session_change_allowed()
        for malformed in ({}, {"effective": None}, {"effective": []}):
            with patch.object(ag_router, "_collab", return_value=malformed):
                with self.assertRaisesRegex(ag_router.AgSessionPolicyUnavailable, "effective"):
                    ag_router.host_session_continuation()
                with self.assertRaises(ag_router.AgSessionPolicyUnavailable):
                    ag_router.require_ag_session_change_allowed()
        with patch.object(
            ag_router,
            "_collab",
            return_value={"effective": {"session_continuation": "new_session"}},
        ):
            with self.assertRaisesRegex(ag_router.AgSessionChangeRefused, "new session"):
                ag_router.require_ag_session_change_allowed()
        with patch.object(
            ag_router,
            "_collab",
            return_value={"effective": {"session_continuation": "bogus"}},
        ):
            with self.assertRaisesRegex(RuntimeError, "unsupported session continuation"):
                ag_router.host_session_continuation()

    def test_member_meter_keeps_group_reserve(self):
        choice, _, _ = scenario(meter=IDS[0])
        self.assertNotEqual(choice.outcome, "pick")
        self.assertEqual(choice.skipped[0].why, "reserve")
        self.assertEqual(picked(scenario(meter=IDS[2])[1]), IDS[2])
        self.assertEqual(scenario((0, 0, 0))[0].skipped[0].why, "exhausted")

    def test_preset_and_automatic_link_share_agent_model(self):
        choice, _, _ = scenario(preset=IDS[2], want_record=True)
        self.assertEqual(choice.outcome, "pick")
        binding = ag_router.session_binding(choice_labels(choice, "route"))
        assert binding
        self.assertEqual(json.loads(binding)["id"], IDS[2])
        self.assertNotEqual(scenario(preset=IDS[0])[0].outcome, "pick")

    def test_host_pin_outside_auto_chain(self):
        key = ACCOUNTS[2]

        def preview(*args):
            if "--account" not in args:
                return {}
            return {
                "pool": POOL,
                "selected": key,
                "requested_account": key,
                "eligible": True,
                "pinned": True,
                "candidates": [{"candidate": key, "admitted": True}],
            }

        with (
            patch.object(ag_router, "_router", preview),
            patch.object(ag_router, "is_router_entry", return_value=True),
            patch.dict(os.environ, {ag_router.ACCOUNT_ENV: key}),
        ):
            binding = json.dumps({"id": IDS[2], "model": MODEL, "pool": POOL})
            self.assertEqual(ag_router.launch_account(binding, MODEL, "agy"), key)

    def test_lease_match_is_unique_and_runner_bound(self):
        from omnigent.server.ag_admission import launch_matches, record_launch
        from omnigent.usage.ag_receipts import Launch

        session = SimpleNamespace(id="s", runner_id="r", labels={})
        store = SimpleNamespace(
            get_conversation=lambda sid: session,
            set_labels=lambda sid, d: session.labels.update(d),
        )
        with TemporaryDirectory() as tmp:
            launch = Launch(ACCOUNTS[1], POOL, "east", Path(tmp))
            path = Path(tmp) / "decisions.jsonl"
            row = self.admission(launch)
            for rows in (
                [],
                [row, row],
                [dict(row, host="west")],
                [dict(row, selected=ACCOUNTS[2])],
                [dict(row, launch_id="a" * 32, owner_pid=1)],
                [dict(row, zone="user")],
                [dict(row, engine="other")],
                [dict(row, pinned=False)],
                [dict(row, pool="other")],
            ):
                path.write_text("".join(json.dumps(r) + "\n" for r in rows))
                self.assertIsNone(launch.ready())
            path.write_text(json.dumps(row) + "\n")
            observed = {"member": IDS[1], "lease": launch.ready()}
            record_launch(store, "s", "r", observed)
            self.assertTrue(launch_matches(session, IDS[1]))
            self.assertFalse(launch_matches(session, IDS[0]))
            session.runner_id = "new"
            self.assertFalse(launch_matches(session, IDS[1]))

    @staticmethod
    def admission(launch):
        return {
            "engine": "ag",
            "event": "admit",
            "pinned": True,
            "host": "east",
            "pool": POOL,
            "selected": launch.account,
            "zone": "omnigent",
            "launch_id": launch.launch_id,
            "lease_id": "initial",
            "owner_pid": 1,
        }

    def test_rotation_during_read_cannot_replace_initial_admission(self):
        from omnigent.usage import ag_receipts
        from omnigent.usage.ag_receipts import Launch

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            file = directory / "decisions.jsonl"
            first = self.admission(launch)
            file.write_text(json.dumps(first) + "\n")
            previous = directory / "decisions.jsonl.1"
            original = Path.lstat
            rotated = False
            sleeps = []

            def rotate_once(path, *args, **kwargs):
                nonlocal rotated
                try:
                    return original(path, *args, **kwargs)
                finally:
                    if path == previous and not rotated:
                        rotated = True
                        file.rename(previous)
                        file.write_text(json.dumps(dict(first, lease_id="renewed")) + "\n")

            with (
                patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                patch.object(Path, "lstat", rotate_once),
            ):
                # Without an earlier pinned initial admission, two rows after rotation fail closed.
                self.assertIsNone(launch.ready())
            self.assertTrue(rotated)
            self.assertIsNone(launch.initial)
            self.assertEqual(len(sleeps), 1)

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            file = directory / "decisions.jsonl"
            first = self.admission(launch)
            file.write_text(json.dumps(first) + "\n")
            self.assertEqual(launch.ready(), "initial")
            previous = directory / "decisions.jsonl.1"
            original = Path.lstat
            rotated = False
            sleeps = []

            def rotate_after_pin(path, *args, **kwargs):
                nonlocal rotated
                try:
                    return original(path, *args, **kwargs)
                finally:
                    if path == previous and not rotated:
                        rotated = True
                        file.rename(previous)
                        file.write_text(json.dumps(dict(first, lease_id="renewed")) + "\n")

            with (
                patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                patch.object(Path, "lstat", rotate_after_pin),
            ):
                self.assertEqual(launch.ready(), "renewed")
            self.assertTrue(rotated)
            self.assertEqual(launch.initial, "initial")
            self.assertEqual(len(sleeps), 1)

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            file = directory / "decisions.jsonl"
            first = self.admission(launch)
            file.write_text(json.dumps(first) + "\n")
            previous = directory / "decisions.jsonl.1"
            original = Path.lstat
            sleeps = []

            def mutate_always(path, *args, **kwargs):
                try:
                    return original(path, *args, **kwargs)
                finally:
                    if path == previous:
                        with file.open("a") as stream:
                            stream.write(
                                json.dumps({"event": "admit", "launch_id": "f" * 32}) + "\n"
                            )

            with (
                patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                patch.object(Path, "lstat", mutate_always),
            ):
                self.assertIsNone(launch.ready())
            self.assertEqual(len(sleeps), 4)
            self.assertIsNone(launch.initial)

    def test_renewed_leases_preserve_member_and_clear_ambiguous_footer(self):
        from starlette.requests import Request

        from omnigent.inner.acp_harness import create_app
        from omnigent.server.ag_admission import record_launch
        from omnigent.usage.ag_receipts import Launch

        async def check_harness(directory, launch):
            executor = SimpleNamespace(ag_launch=launch, ag_changed=None)
            with (
                patch.dict(os.environ, {ag_router.BINDING_ENV: "bound"}),
                patch("omnigent.inner.acp_harness._build_acp_executor", return_value=executor),
            ):
                app = create_app()
                app.state.conversation_id = "s"
                app.state.harness_auth_token = None
                routes = {
                    route.path: route.endpoint for route in app.routes if hasattr(route, "path")
                }
                adapter = routes["/v1/sessions/{conversation_id}/events"].__self__
                self.assertIs(adapter._ensure_executor(), executor)
                executor.ag_changed(launch)
                request = Request({"type": "http", "app": app, "headers": []})
                response = await routes["/v1/sessions/{conversation_id}/ag-lease"]("s", request)
                stream = response.body_iterator
                try:
                    return json.loads(await anext(stream))
                finally:
                    await stream.aclose()

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            decisions = directory / "decisions.jsonl"
            previous = directory / "decisions.jsonl.1"
            outcomes = directory / "ag-outcomes.jsonl"
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            base = self.admission(launch)
            decisions.write_text(json.dumps(base) + "\n")
            self.assertEqual(launch.ready(), "initial")
            self.assertEqual(launch.initial, "initial")

            decisions.write_text(
                json.dumps(base) + "\n" + json.dumps(dict(base, lease_id="renewed")) + "\n"
            )
            self.assertEqual(launch.ready(), "renewed")
            self.assertEqual(launch.initial, "initial")

            decisions.rename(previous)
            decisions.write_text(json.dumps(dict(base, lease_id="renewed-2")) + "\n")
            rebound_lease = asyncio.run(check_harness(directory, launch))
            self.assertEqual(rebound_lease, "renewed-2")
            self.assertEqual(launch.initial, "initial")

            now = time.time()
            service = real_service(now)
            choice, _, _ = scenario(
                host="east", order=(0, 1, 2), service=service, now=now, want_record=True
            )
            labels = choice_labels(choice, json.dumps(["east", "orch", "launcher"]))
            conv = Conversation(
                id="east",
                root_conversation_id="east",
                host_id="east",
                runner_id="runner",
                labels=labels,
                model_override=MODEL,
                created_at=int(now),
                updated_at=int(now),
            )
            store = SimpleNamespace(
                get_conversation=lambda sid: conv,
                set_labels=lambda sid, d: conv.labels.update(d),
            )
            ctx = QuotaContext(
                "owner", "east", product="antigravity", model=MODEL, model_override=MODEL
            )
            record_launch(store, "east", "runner", {"member": IDS[1], "lease": rebound_lease})
            with patch.object(service, "context", return_value=ctx):
                snapshot = service.ag_provider_limits(conv, "owner")
                assert snapshot is not None
                self.assertEqual(snapshot["scope"], "Member 1")

                # Ambiguous renewed entry clears footer to unknown.
                decisions.write_text(
                    json.dumps(dict(base, lease_id="renewed-2"))
                    + "\n"
                    + json.dumps(dict(base, lease_id="wrong-acct", selected=ACCOUNTS[2]))
                    + "\n"
                )
                cleared = launch.ready()
                self.assertIsNone(cleared)
                record_launch(store, "east", "runner", {"member": IDS[1], "lease": cleared})
                self.assertIsNone(service.ag_provider_limits(conv, "owner"))

            # Duplicate lease_id clears to None.
            decisions.write_text(
                json.dumps(dict(base, lease_id="renewed-2"))
                + "\n"
                + json.dumps(dict(base, lease_id="renewed-2"))
                + "\n"
            )
            self.assertIsNone(launch.ready())

            # Written outcome clears active footer to None.
            decisions.write_text(json.dumps(dict(base, lease_id="renewed-2")) + "\n")
            outcomes.write_text(
                json.dumps(
                    {
                        "event": "ag_outcome",
                        "engine": "ag",
                        "host": "east",
                        "zone": "omnigent",
                        "pool": POOL,
                        "pinned": True,
                        "account": launch.account,
                        "launch_id": launch.launch_id,
                        "lease_id": "renewed-2",
                        "initial_lease_id": "initial",
                        "outcome": "succeeded",
                        "auth_verified": True,
                        "succeeded": True,
                        "child_pid": 2,
                        "returncode": 0,
                    }
                )
                + "\n"
            )
            self.assertIsNone(launch.ready())

            # Double rotation dropping initial lease fails closed while preserving initial.
            outcomes.unlink()
            previous.write_bytes(b"")
            self.assertIsNone(launch.ready())
            self.assertEqual(launch.initial, "initial")

            # Unobserved launch seeing multiple renewals cannot treat the older renewal as initial.
            unseen = Launch(ACCOUNTS[1], POOL, "east", directory)
            unseen_base = self.admission(unseen)
            previous.write_text(json.dumps({**unseen_base, "lease_id": "renew-1"}) + "\n")
            decisions.write_text(json.dumps({**unseen_base, "lease_id": "renew-2"}) + "\n")
            self.assertIsNone(unseen.ready())
            self.assertIsNone(unseen.initial)

    def test_concurrent_append_and_incomplete_line_bounded_retries(self):
        from omnigent.usage import ag_receipts
        from omnigent.usage.ag_receipts import Launch

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            decisions = directory / "decisions.jsonl"
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            base = self.admission(launch)
            decisions.write_text(json.dumps(base) + "\n")
            original = Path.lstat
            seen = 0
            sleeps = []

            def append_twice(path, *args, **kwargs):
                nonlocal seen
                res = original(path, *args, **kwargs)
                if path == decisions:
                    # Three lstats per attempt: before, _records, after.
                    seen += 1
                    if seen in (1, 4):
                        with decisions.open("a") as stream:
                            stream.write(
                                json.dumps({"event": "admit", "launch_id": "e" * 32}) + "\n"
                            )
                return res

            with (
                patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                patch.object(Path, "lstat", append_twice),
            ):
                self.assertEqual(launch.ready(), "initial")
            self.assertEqual(len(sleeps), 2)

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            decisions = directory / "decisions.jsonl"
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            line = json.dumps(self.admission(launch)) + "\n"
            decisions.write_text(line[:-1])
            sleeps = []
            calls = 0

            def finish_on_retry(_delay):
                nonlocal calls
                sleeps.append(_delay)
                calls += 1
                if calls == 1:
                    decisions.write_text(line)

            with patch.object(ag_receipts, "_retry_sleep", finish_on_retry):
                self.assertEqual(launch.ready(), "initial")
            self.assertEqual(len(sleeps), 1)

            decisions.write_text(line[:-1])
            sleeps = []
            with patch.object(ag_receipts, "_retry_sleep", sleeps.append):
                self.assertIsNone(launch.ready())
            self.assertEqual(len(sleeps), 4)

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            decisions = directory / "decisions.jsonl"
            launch = Launch(ACCOUNTS[1], POOL, "east", directory)
            # Non-transient failures stop immediately with zero retries.
            for payload in (
                json.dumps(dict(self.admission(launch), selected=ACCOUNTS[2])) + "\n",
                json.dumps(dict(self.admission(launch), lease_id="   ")) + "\n",
                json.dumps(self.admission(launch))
                + "\n"
                + f'{{"launch_id":"{launch.launch_id}",corrupt\n',
            ):
                decisions.write_text(payload)
                sleeps = []
                with patch.object(ag_receipts, "_retry_sleep", sleeps.append):
                    self.assertIsNone(launch.ready())
                self.assertEqual(sleeps, [], payload)

            decisions.write_text(json.dumps(self.admission(launch)) + "\n")
            hardlink = directory / "decisions-hardlink.jsonl"
            os.link(decisions, hardlink)
            sleeps = []
            with patch.object(ag_receipts, "_retry_sleep", sleeps.append):
                self.assertIsNone(launch.ready())
            self.assertEqual(sleeps, [])
            hardlink.unlink()

            # Windows sharing (32) and lock (33) errors retry; access denied (5) stops.
            orig_lstat = Path.lstat
            fake_os = SimpleNamespace(name="nt", path=os.path, fstat=os.fstat)
            for code in (32, 33):
                locks = 0
                sleeps = []

                def lock_once(path, *args, _code=code, **kwargs):
                    nonlocal locks
                    if path == decisions and locks == 0:
                        locks += 1
                        exc = PermissionError("sharing violation")
                        exc.winerror = _code
                        raise exc
                    return orig_lstat(path, *args, **kwargs)

                fresh = Launch(ACCOUNTS[1], POOL, "east", directory)
                decisions.write_text(json.dumps(self.admission(fresh)) + "\n")
                with (
                    patch.object(ag_receipts, "os", fake_os),
                    patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                    patch.object(Path, "lstat", lock_once),
                ):
                    self.assertEqual(fresh.ready(), "initial")
                self.assertEqual(len(sleeps), 1, code)

            sleeps = []

            def deny_access(path, *args, **kwargs):
                if path == decisions:
                    exc = PermissionError("access denied")
                    exc.winerror = 5
                    raise exc
                return orig_lstat(path, *args, **kwargs)

            with (
                patch.object(ag_receipts, "os", fake_os),
                patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                patch.object(Path, "lstat", deny_access),
            ):
                self.assertIsNone(launch.ready())
            self.assertEqual(sleeps, [])

            # Cover Path.open where CRT _wopen can drop winerror into bare EACCES.
            import errno

            def _win_perm(code: int, message: str) -> PermissionError:
                err = PermissionError(message)
                err.winerror = code
                return err

            orig_open = Path.open
            for label, error_factory, expected, expected_backoffs in (
                (
                    "open_winerror_32",
                    lambda: _win_perm(32, "sharing violation"),
                    "initial",
                    1,
                ),
                (
                    "open_crt_eacces",
                    lambda: PermissionError(errno.EACCES, "sharing violation"),
                    "initial",
                    1,
                ),
                (
                    "open_winerror_5",
                    lambda: _win_perm(5, "access denied"),
                    None,
                    0,
                ),
            ):
                opened = 0
                sleeps = []

                def open_once(
                    path, *args, _factory=error_factory, _permanent=(expected is None), **kwargs
                ):
                    nonlocal opened
                    if path == decisions and (_permanent or opened == 0):
                        opened += 1
                        raise _factory()
                    return orig_open(path, *args, **kwargs)

                fresh = Launch(ACCOUNTS[1], POOL, "east", directory)
                decisions.write_text(json.dumps(self.admission(fresh)) + "\n")
                with (
                    patch.object(ag_receipts, "os", fake_os),
                    patch.object(ag_receipts, "_retry_sleep", sleeps.append),
                    patch.object(Path, "open", open_once),
                ):
                    self.assertEqual(fresh.ready(), expected, label)
                self.assertEqual(len(sleeps), expected_backoffs, label)

    def test_terminated_and_early_exit_receipts_match_kit_contract(self):
        from omnigent.usage.ag_receipts import Launch

        def write_outcome(path, launch, lease, **kwargs):
            row = {
                "event": "ag_outcome",
                "engine": "ag",
                "host": "east",
                "zone": "omnigent",
                "pool": POOL,
                "pinned": True,
                "account": launch.account,
                "launch_id": launch.launch_id,
                "lease_id": lease,
                **kwargs,
            }
            path.write_text(json.dumps(row) + "\n")

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            decisions = directory / "decisions.jsonl"
            outcomes = directory / "ag-outcomes.jsonl"
            cases = [
                (
                    "terminated",
                    0,
                    {
                        "outcome": "terminated",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 0,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "terminated",
                    143,
                    {
                        "outcome": "terminated",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 143,
                        "succeeded": False,
                    },
                    True,
                ),
                (
                    "terminated",
                    143,
                    {
                        "outcome": "terminated",
                        "auth_verified": False,
                        "returncode": 143,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "launch_failed",
                    75,
                    {
                        "outcome": "launch_failed",
                        "auth_verified": False,
                        "returncode": 75,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "unknown",
                    143,
                    {
                        "outcome": "terminated",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 143,
                        "succeeded": True,
                    },
                    False,
                ),
                (
                    "unknown",
                    0,
                    {
                        "outcome": "terminated",
                        "auth_verified": False,
                        "returncode": 0,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "unknown",
                    143,
                    {
                        "outcome": "terminated",
                        "auth_verified": False,
                        "child_pid": 42,
                        "returncode": 143,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "unknown",
                    143,
                    {
                        "outcome": "terminated",
                        "auth_verified": True,
                        "returncode": 143,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "unknown",
                    0,
                    {
                        "outcome": "succeeded",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 0,
                        "succeeded": False,
                    },
                    False,
                ),
                (
                    "unknown",
                    0,
                    {
                        "outcome": "succeeded",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 0,
                        "succeeded": 1,
                    },
                    False,
                ),
                (
                    "unknown",
                    0,
                    {
                        "outcome": "succeeded",
                        "auth_verified": True,
                        "child_pid": 42,
                        "returncode": 0,
                        "succeeded": True,
                        "initial_lease_id": "",
                    },
                    False,
                ),
            ]
            for expected, code, row_kw, renewed in cases:
                launch = Launch(ACCOUNTS[1], POOL, "east", directory)
                base = self.admission(launch)
                if renewed:
                    decisions.write_text(
                        json.dumps(base) + "\n" + json.dumps(dict(base, lease_id="renewed")) + "\n"
                    )
                    lease = "renewed"
                    row_kw = {**row_kw, "initial_lease_id": "initial"}
                else:
                    decisions.write_text(json.dumps(base) + "\n")
                    lease = "initial"
                write_outcome(outcomes, launch, lease, **row_kw)
                self.assertEqual(launch.outcome(code), expected, (expected, code, row_kw, renewed))

    def test_lifecycle_clears_stale_footer_and_finishes_fallback_early_exit(self):
        from unittest.mock import AsyncMock

        from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
        from omnigent.runner.native import orchestration as native
        from omnigent.terminals.registry import TerminalExitedDuringLaunch
        from omnigent.usage import ag_receipts
        from omnigent.usage.ag_receipts import Launch

        async def check_spawn_failure():
            events = []
            executor = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", model=MODEL))
            executor.ag_changed = events.append
            binding = json.dumps({"id": IDS[1], "pool": POOL, "model": MODEL})

            async def refuse_spawn(*_args, **_kwargs):
                raise OSError("spawn refused")

            with (
                patch.dict(os.environ, {ag_router.BINDING_ENV: binding}),
                patch("omnigent.usage.ag_receipts._collab", return_value={"host": "east"}),
                patch.object(ag_router, "launch_account", return_value=ACCOUNTS[1]),
                patch.object(asyncio, "create_subprocess_exec", refuse_spawn),
            ):
                with self.assertRaises(OSError):
                    await executor._start_process(requested_model=MODEL)
            self.assertIsNone(executor.ag_launch)
            self.assertGreaterEqual(len(events), 2)
            self.assertIsNone(events[-1])

        asyncio.run(check_spawn_failure())

        async def check_native_observer():
            reader = asyncio.current_task()
            publish = Mock()
            with TemporaryDirectory() as tmp:
                attempt = Launch(ACCOUNTS[1], POOL, "east", Path(tmp))
                with (
                    patch.dict(native._AUTO_FORWARDER_TASKS, {"s": reader}),
                    patch.dict(native._AG_LAUNCHES, {("s", "one"): attempt}),
                    patch.object(native, "_agy_cold_start_poll_sleep", AsyncMock()),
                    patch(
                        "omnigent.harnesses.antigravity_native.rpc.resolve_pane_agy_rpc_port",
                        return_value=1234,
                    ),
                ):
                    await native._observe_ag_native(
                        "s", "one", attempt, Path(tmp), "main", reader, publish
                    )
                    publish.assert_called_once_with("s", {"type": "session.ag_launch"})

                    publish.reset_mock()
                    with (
                        patch(
                            "omnigent.harnesses.antigravity_native.rpc.resolve_pane_agy_rpc_port",
                            return_value=None,
                        ),
                        patch.object(native, "_AGY_COLD_START_PORT_TIMEOUT_S", 0.0),
                    ):
                        await native._observe_ag_native(
                            "s", "one", attempt, Path(tmp), "main", reader, publish
                        )
                    publish.assert_called_once_with("s", {"type": "session.ag_launch"})

                    publish.reset_mock()

                    def replace_and_timeout(*_args):
                        native._AUTO_FORWARDER_TASKS.pop("s", None)
                        return

                    with (
                        patch(
                            "omnigent.harnesses.antigravity_native.rpc.resolve_pane_agy_rpc_port",
                            side_effect=replace_and_timeout,
                        ),
                        patch.object(native, "_AGY_COLD_START_PORT_TIMEOUT_S", 0.0),
                    ):
                        await native._observe_ag_native(
                            "s", "one", attempt, Path(tmp), "main", reader, publish
                        )
                    publish.assert_not_called()

        asyncio.run(check_native_observer())

        async def check_fallback_exit():
            binding = json.dumps({"id": IDS[1], "pool": POOL, "model": MODEL})
            primary_attempt = Mock()
            primary_attempt.launch_id = "1" * 32
            fallback_attempt = Mock()
            fallback_attempt.launch_id = "2" * 32
            exited = TerminalExitedDuringLaunch(
                SimpleNamespace(
                    name="antigravity", session_key="main", last_exit_status=lambda: 75
                )
            )
            snapshot = {
                "workspace": "/opt/work/omnigent/fork/wt",
                "model_override": MODEL,
                "labels": {"omnigent.session_choice": "{}"},
            }
            fake_launch = SimpleNamespace(
                argv=["agy", "--flag"],
                env={},
                check_subscription_model=AsyncMock(return_value=None),
            )
            from contextlib import ExitStack

            async def run_case(session_id, prepare_patch, launch_side_effect):
                fb_notice = AsyncMock()
                registry = Mock()
                registry.launch_required_terminal = AsyncMock(side_effect=launch_side_effect)
                patches = (
                    patch.object(
                        native,
                        "_session_payload_for_host_spawn_check",
                        AsyncMock(return_value=snapshot),
                    ),
                    patch.object(native, "_cancel_auto_forwarder_task", AsyncMock()),
                    patch.object(
                        native, "_native_startup_instructions_from_spec", return_value=""
                    ),
                    patch.object(
                        native, "_native_startup_instructions", AsyncMock(return_value="")
                    ),
                    patch.object(
                        native, "_required_runner_env", return_value="http://runner.example"
                    ),
                    patch.object(native, "_post_agent_control_fallback", fb_notice),
                    patch.object(
                        native,
                        "_codex_session_workspace",
                        return_value=Path("/opt/work/omnigent/fork/wt"),
                    ),
                    patch(
                        "omnigent.harnesses.antigravity_native.bridge.prepare_bridge_dir",
                        return_value=Path("/opt/work/bridge"),
                    ),
                    patch.object(native, "clear_agent_instructions_preamble"),
                    patch("omnigent.harnesses.antigravity_native.bridge.clear_bridge_state"),
                    patch("omnigent.harnesses.antigravity_native.bridge.write_mcp_config"),
                    patch(
                        "omnigent.harnesses.antigravity_native.bridge.seed_isolated_agy_home",
                        return_value={},
                    ),
                    patch(
                        "omnigent.harnesses.antigravity_native.bridge."
                        "ensure_agy_feedback_survey_disabled"
                    ),
                    patch(
                        "omnigent.harnesses.antigravity_native.bridge.apply_agy_permission_tier"
                    ),
                    patch("omnigent.harnesses.antigravity_native.bridge.write_bridge_state"),
                    patch(
                        "omnigent.harnesses.antigravity_native.launch.agy_binary_path",
                        return_value="agy",
                    ),
                    patch(
                        "omnigent.harnesses.antigravity_native.launch.build_agy_launch",
                        return_value=fake_launch,
                    ),
                    patch(
                        "omnigent.harnesses.antigravity_native.gateway.wrap_agy_gateway_launch",
                        side_effect=lambda argv, _env: argv,
                    ),
                    patch(
                        "omnigent.agent_controls.decode_launch_fallback_plan",
                        return_value={"fallback_tier": "ask", "fallback_args": []},
                    ),
                    patch("omnigent.runner._entry._make_auth_token_factory", return_value=None),
                    patch("omnigent.usage.ag_router.session_binding", return_value=binding),
                    patch("omnigent.usage.ag_router.launch_account", return_value=ACCOUNTS[1]),
                    prepare_patch,
                    patch(
                        "omnigent.runner.app.get_session_peer_messaging_enabled",
                        return_value=False,
                    ),
                )
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    with self.assertRaises(TerminalExitedDuringLaunch):
                        await native._auto_create_antigravity_terminal(
                            session_id, registry, Mock(), server_client=Mock()
                        )
                return registry, fb_notice

            registry, _ = await run_case(
                "s-fallback",
                patch(
                    "omnigent.usage.ag_receipts.Launch.prepare",
                    side_effect=[primary_attempt, fallback_attempt],
                ),
                [RuntimeError("bad"), exited],
            )
            primary_attempt.finish.assert_not_called()
            fallback_attempt.finish.assert_called_once_with(75)
            second_spec = registry.launch_required_terminal.call_args_list[1].kwargs["spec"]
            self.assertEqual(second_spec.env[ag_router.ACCOUNT_ENV], ACCOUNTS[1])
            self.assertEqual(second_spec.env[ag_receipts.LAUNCH_ENV], "2" * 32)

            # Primary early exit finishes primary and never runs fallback.
            primary_attempt.reset_mock()
            fallback_attempt.reset_mock()
            _, fb_notice = await run_case(
                "s-primary",
                patch("omnigent.usage.ag_receipts.Launch.prepare", return_value=primary_attempt),
                exited,
            )
            primary_attempt.finish.assert_called_once_with(75)
            fallback_attempt.finish.assert_not_called()
            fb_notice.assert_not_called()

        asyncio.run(check_fallback_exit())

    def test_reconnect_cannot_replay_a_superseded_member(self):
        import httpx

        from omnigent.runner import app as runner
        from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

        async def check():
            sid = "ag-reconnect"
            manager = Mock(spec=HarnessProcessManager)
            async with httpx.AsyncClient() as client:
                app = runner.create_runner_app(process_manager=manager, server_client=client)
                routes = {r.path: r.endpoint for r in app.routes if hasattr(r, "path")}
                stream = routes["/v1/sessions/{session_id}/stream"]

                async def disconnected(manager, session_id, client, binding, publish):
                    publish(
                        session_id, {"type": "session.ag_launch", "member": IDS[0], "lease": "old"}
                    )
                    publish(session_id, {"type": "session.ag_launch"})
                    publish(
                        session_id, {"type": "session.ag_launch", "member": IDS[1], "lease": "new"}
                    )
                    done.set()

                done = asyncio.Event()
                with patch.object(runner, "_watch_ag_leases", disconnected):
                    manager.on_ag_worker_start(sid, client, "bound")
                    await done.wait()
                queue = app.state.session_event_queues[sid]
                queue.put_nowait({"type": "session.status", "status": "idle"})
                queue.put_nowait(None)
                response = await stream(sid)
                events = [
                    json.loads(frame[6:])
                    async for frame in response.body_iterator
                    if b"[DONE]" not in frame
                ]
                self.assertEqual(
                    [
                        event.get("lease")
                        for event in events
                        if event["type"] == "session.ag_launch"
                    ],
                    ["new"],
                )
                self.assertEqual(
                    [event.get("status") for event in events if event["type"] == "session.status"],
                    ["idle"],
                )

        with patch.object(runner, "_session_event_queues_ref", {}):
            asyncio.run(asyncio.wait_for(check(), 15))

    def test_overlap_exit_and_rotation(self):
        from omnigent.usage.ag_receipts import Launch

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first, second, third = [
                Launch(account, POOL, "east", directory) for account in ACCOUNTS
            ]
            decisions = directory / "decisions.jsonl"
            outcomes = directory / "ag-outcomes.jsonl"
            decisions.write_text(
                "".join(
                    json.dumps(dict(self.admission(item), lease_id=lease)) + "\n"
                    for item, lease in ((first, "initial"), (second, "second"), (third, "third"))
                )
            )
            self.assertEqual(first.ready(), "initial")
            decisions.rename(directory / "decisions.jsonl.1")
            decisions.write_text(
                json.dumps(dict(self.admission(first), lease_id="renewed")) + "\n"
            )

            def outcome(item, lease, **kwargs):
                return (
                    json.dumps(
                        dict(
                            event="ag_outcome",
                            engine="ag",
                            host="east",
                            zone="omnigent",
                            pool=POOL,
                            pinned=True,
                            account=item.account,
                            launch_id=item.launch_id,
                            lease_id=lease,
                            **kwargs,
                        )
                    )
                    + "\n"
                )

            early = outcome(
                second,
                "second",
                outcome="exited_nonzero",
                auth_verified=True,
                succeeded=False,
                child_pid=2,
                returncode=75,
            )
            refused = outcome(
                third,
                "third",
                outcome="preflight_failed",
                auth_verified=False,
                succeeded=False,
                returncode=75,
            )
            success = outcome(
                first,
                "renewed",
                initial_lease_id="initial",
                outcome="succeeded",
                auth_verified=True,
                succeeded=True,
                child_pid=2,
                returncode=0,
            )
            # Rebinding a still-running wrapper must not overwrite the initial lease.
            prior = directory / "decisions.jsonl.1"
            original = prior.read_bytes()
            prior.write_bytes(b"")
            self.assertIsNone(first.ready())
            self.assertEqual(first.initial, "initial")
            prior.write_bytes(original)
            outcomes.write_text(early + refused)
            self.assertEqual(first.outcome(0), "unknown")
            (directory / "ag-outcomes.jsonl.1").write_text(early + refused)
            outcomes.write_text(success)
            self.assertEqual(second.outcome(75), "exited_nonzero")
            self.assertEqual(third.outcome(75), "preflight_failed")
            self.assertEqual(first.outcome(0), "succeeded")
            self.assertEqual(second.outcome(0), "unknown")
            (directory / "decisions.jsonl.1").write_text("")
            self.assertEqual(first.outcome(0), "succeeded")
            self.assertEqual(second.outcome(75), "unknown")
            for invalid in (
                success + success,
                success[:-1],
                success.replace('initial"', 'wrong"'),
                success.replace("renewed", "unknown"),
                success.replace("east", "west"),
                success.replace("true", "false"),
                success.replace(first.account, third.account),
            ):
                outcomes.write_text(invalid)
                self.assertEqual(first.outcome(0), "unknown", invalid)

    def test_idle_exit_clears_the_lease_and_old_exit_cannot_clear_replacement(self):
        import sys

        from starlette.requests import Request

        from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
        from omnigent.inner.acp_harness import create_app
        from omnigent.usage.ag_receipts import Launch

        async def check(directory):
            executor = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", model=MODEL))
            with (
                patch.dict(os.environ, {ag_router.BINDING_ENV: "bound"}),
                patch("omnigent.inner.acp_harness._build_acp_executor", return_value=executor),
            ):
                app = create_app()
                app.state.conversation_id = "s"
                routes = {
                    route.path: route.endpoint for route in app.routes if hasattr(route, "path")
                }
                self.assertIn("/v1/sessions/{conversation_id}/ag-lease", routes)
                get = routes["/v1/sessions/{conversation_id}/ag-lease"]
                request = Request({"type": "http", "app": app, "headers": []})
                app.state.harness_auth_token = "test-only"
                denied = await get("s", request)
                self.assertEqual(denied.status_code, 401)
                app.state.harness_auth_token = None
                response = await get("s", request)
                stream = response.body_iterator
                self.assertIsNone(json.loads(await anext(stream)))
                adapter = routes["/v1/sessions/{conversation_id}/events"].__self__
                self.assertIs(adapter._ensure_executor(), executor)
                old = Launch(ACCOUNTS[0], POOL, "east", directory)
                new = Launch(ACCOUNTS[0], POOL, "east", directory)
                (directory / "decisions.jsonl").write_text(
                    json.dumps(self.admission(old))
                    + "\n"
                    + json.dumps(dict(self.admission(new), lease_id="new"))
                    + "\n"
                )
                started = []
                try:
                    for launch in (old, new):
                        process = await asyncio.create_subprocess_exec(
                            sys.executable,
                            "-I",
                            "-c",
                            "import sys; sys.stdin.read(); sys.exit(75)",
                            stdin=asyncio.subprocess.PIPE,
                        )
                        started.append(process)
                        executor._proc = process
                        executor.ag_launch = launch
                        executor._bind_session_result(
                            process,
                            {"result": {"sessionId": "same"}},
                            fallback_session_id=None,
                            method="session/new",
                        )
                        self.assertEqual(
                            json.loads(await anext(stream)), "initial" if launch is old else "new"
                        )
                        if launch is old:
                            prior = process
                            executor._reset_session_state()
                            self.assertIsNone(json.loads(await anext(stream)))
                    prior.stdin.close()
                    await executor._observe_ag_exit(prior, old)
                    self.assertIs(executor.ag_launch, new)
                    process.stdin.close()
                    await executor._observe_ag_exit(process, new)
                    self.assertIsNone(json.loads(await anext(stream)))
                    self.assertIsNone(executor.ag_launch)
                    await stream.aclose()
                finally:
                    for child in started:
                        child.stdin.close()
                        await child.wait()

        with TemporaryDirectory() as tmp:
            asyncio.run(asyncio.wait_for(check(Path(tmp)), 15))

    def test_lease_stream_stops_at_replacement_even_with_same_pid(self):
        import httpx

        from omnigent.runner.app import _watch_ag_leases

        async def check():
            manager = Mock()
            records = []

            class Events(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b'"initial"\n'
                    yield b"null\n"
                    yield b'"next"\n'
                    manager.registered_client.return_value = Mock()
                    yield b'"late"\n'

            def handle(request):
                self.assertEqual(request.url.path, "/v1/sessions/s/ag-lease")
                return httpx.Response(200, stream=Events())

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://local"
            ) as client:
                manager.registered_client.return_value = client
                await _watch_ag_leases(
                    manager,
                    "s",
                    client,
                    json.dumps({"id": IDS[1]}),
                    lambda sid, data: records.append((sid, data)),
                )
            empty = {"type": "session.ag_launch"}
            self.assertEqual(
                records,
                [
                    ("s", {**empty, "member": IDS[1], "lease": "initial"}),
                    ("s", empty),
                    ("s", {**empty, "member": IDS[1], "lease": "next"}),
                ],
            )

        asyncio.run(check())

    def test_native_resume_waits_for_ready_and_rejects_replaced_reader(self):
        from unittest.mock import AsyncMock

        from omnigent.runner.native import orchestration as native
        from omnigent.usage.ag_receipts import Launch

        async def check():
            reader = asyncio.current_task()
            publish = Mock()
            with TemporaryDirectory() as tmp:
                attempt = Launch(ACCOUNTS[1], POOL, "east", Path(tmp))
                (Path(tmp) / "decisions.jsonl").write_text(
                    json.dumps(self.admission(attempt)) + "\n"
                )
                with (
                    patch.dict(native._AUTO_FORWARDER_TASKS, {"s": reader}),
                    patch.dict(native._AG_LAUNCHES, {("s", "one"): attempt}),
                    patch.object(native, "_agy_cold_start_poll_sleep", AsyncMock()),
                    patch(
                        "omnigent.harnesses.antigravity_native.rpc.resolve_pane_agy_rpc_port",
                        side_effect=[None, 1234],
                    ) as probe,
                ):
                    await native._observe_ag_native(
                        "s", "one", attempt, Path(tmp), "main", reader, publish
                    )
                    self.assertEqual(probe.call_count, 2)
                    publish.assert_called_once_with(
                        "s", {"type": "session.ag_launch", "member": IDS[1], "lease": "initial"}
                    )
                    publish.reset_mock()

                    def replace_reader(*args):
                        native._AUTO_FORWARDER_TASKS.pop("s")
                        return 1234

                    probe.side_effect = replace_reader
                    await native._observe_ag_native(
                        "s", "one", attempt, Path(tmp), "main", reader, publish
                    )
                    publish.assert_not_called()
                    self.assertIsNone(native.take_ag_launch("s", "other"))
                    self.assertIs(native.take_ag_launch("s", "one"), attempt)

        asyncio.run(check())

    def test_open_session_receives_and_clears_member_usage(self):
        from collections.abc import AsyncGenerator

        import httpx

        from omnigent.runtime import session_stream
        from omnigent.server.routes._sessions.helpers import _stream_live_events
        from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

        async def check():
            sid = "ag-live-usage"
            conv = SimpleNamespace(id=sid, runner_id="worker", labels={})
            store = Mock()
            store.get_conversation.return_value = conv
            store.set_labels.side_effect = lambda sid, d: conv.labels.update(d)
            service = Mock()
            service.ag_provider_limits.side_effect = lambda c, user: (
                {"provider": "Antigravity", "scope": "Member 1"}
                if user == "owner" and c.labels.get("omnigent.session_choice.ag_launch")
                else None
            )
            request = Mock()
            request.headers = {}
            request.app.state.agent_quota_service = service

            async def connected():
                return False

            request.is_disconnected = connected
            streams = [
                _stream_live_events(request, sid, stream_user_id=user, conversation_store=store)
                for user in ("owner", "other")
            ]

            async def dispatch(data):
                body = (
                    "data: "
                    + json.dumps({"type": "session.ag_launch", **data})
                    + "\n\ndata: [DONE]\n\n"
                )
                async with httpx.AsyncClient(
                    base_url="http://runner.example",
                    transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)),
                ) as client:
                    await _relay_runner_stream_once(sid, client, store, runner_id="worker")

            try:
                for stream in streams:
                    self.assertIn("heartbeat", await anext(stream))
                await dispatch({"member": IDS[1], "lease": "first"})
                # A following unrelated usage event must not wipe a valid snapshot.
                session_stream.publish(
                    sid, {"type": "session.usage", "conversation_id": sid, "context_tokens": 12}
                )
                for index, stream in enumerate(streams):
                    frame = await anext(stream)
                    self.assertIn("provider_usage_limits", frame)
                    self.assertEqual("Member 1" in frame, index == 0)
                    self.assertNotIn("lease", frame)
                    self.assertNotIn("context_window", frame)
                    self.assertNotIn("provider_usage_limits", await anext(stream))
                await dispatch({})
                self.assertIn('"provider_usage_limits": null', await anext(streams[0]))
            finally:
                for stream in streams:
                    assert isinstance(stream, AsyncGenerator)
                    await stream.aclose()

        asyncio.run(check())

    def test_argv_and_process_environment(self):
        from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
        from omnigent.usage import ag_receipts

        class SpawnObserved(Exception):
            pass

        launches = set()

        async def spawn(*argv, **kwargs):
            self.assertIn(f"--model={MODEL}", argv)
            self.assertLess(argv.index(f"--model={MODEL}"), argv.index("acp"))
            self.assertEqual(kwargs["env"][ag_router.ACCOUNT_ENV], ACCOUNTS[1])
            launch = kwargs["env"][ag_receipts.LAUNCH_ENV]
            self.assertRegex(launch, r"^[0-9a-f]{32}$")
            launches.add(launch)
            raise SpawnObserved

        executor = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", model=MODEL))
        with (
            patch.dict(
                os.environ,
                {ag_router.BINDING_ENV: json.dumps({"id": IDS[1], "pool": POOL, "model": MODEL})},
            ),
            patch("omnigent.usage.ag_receipts._collab", return_value={"host": "east"}),
            patch.object(ag_router, "launch_account", return_value=ACCOUNTS[1]),
            patch.object(asyncio, "create_subprocess_exec", spawn),
        ):
            for _ in range(2):
                with self.assertRaises(SpawnObserved):
                    asyncio.run(executor._start_process(requested_model=MODEL))
            self.assertEqual(len(launches), 2)

    def test_ag_stale_does_not_mask_cooldown_before_queue(self):
        from omnigent.server.session_choice import Link, _evaluate_pool_candidate, plan_choice

        settings = SessionChoice.model_validate(
            {
                "enabled": True,
                "workTypes": [{"id": "debug", "label": "Debug", "ifFull": "queue"}],
                "hosts": {
                    "east": {
                        "debug": [
                            [{"links": [{"agent": "orch", "model": MODEL, "meter": POOL}]}],
                            [{"links": [{"agent": "codex", "model": "gpt-6", "meter": "cx"}]}],
                        ]
                    }
                },
                "limits": {
                    "cx": {"maxRunning": 1},
                    POOL: {
                        "maxRunning": 1,
                        "reserve": {"mode": "total", "window": "7d", "pct": 4},
                    },
                },
            }
        )
        stale = QuotaResolution(
            view=UsageAccountView(
                id=POOL,
                kind="account",
                display_name="g",
                product="antigravity",
                read_at=NOW,
                freshness="none",
                state="unknown",
                reason="ag_reading_stale",
                windows=[],
            )
        )
        req = ChoiceRequest(
            "owner",
            "east",
            {"orch": "antigravity", "codex": "codex"},
            harnesses={"orch": "ag-acp", "codex": "codex"},
            member_resolutions={("orch", MODEL, POOL): stale},
        )
        # Cooldown on AG must surface ahead of ag_reading_stale and block queuing busy codex.
        plan = plan_choice(
            settings, "debug", req, {}, {"cx": ("busy-1",)}, {}, {POOL: NOW + 300}, {}, now=NOW
        )
        self.assertNotEqual(plan.choice.outcome, "hold")
        self.assertEqual(
            [(item.link.agent_id, item.why) for item in plan.choice.skipped],
            [("orch", "cooldown"), ("codex", "busy")],
        )
        # Without a recognized fault, AG stale still takes precedence over AG busy.
        skip, _ = _evaluate_pool_candidate(
            settings,
            settings.work_types[0],
            Link(agent="orch", model=MODEL, meter=POOL),
            req,
            {},
            {POOL: ("busy-ag",)},
            {},
            {},
            now=NOW,
            pool=POOL,
            raw_pool=None,
        )
        self.assertIsNotNone(skip)
        assert skip is not None
        self.assertEqual(skip.why, "ag_reading_stale")


class TestRouterGroupQuotaHoldBypass(unittest.TestCase):
    def _ready_obs(self, pool: str, *, host: str = "east", admission: str = "ready"):
        from datetime import UTC, datetime, timedelta

        from omnigent.usage.contract import PoolAdmissionObservation

        now_dt = datetime.fromtimestamp(NOW, tz=UTC)
        return PoolAdmissionObservation.model_validate(
            {
                "host": host,
                "pool": pool,
                "admission": admission,
                "reason": None,
                "observedAt": now_dt.isoformat(),
                "validUntil": (now_dt + timedelta(minutes=15)).isoformat(),
                "retryAt": None,
            }
        )

    def _router_view(self, *, pool: str = POOL, total: int = 3, usable: int = 2):
        raw = scenario(remaining=(0.0, 98, 96))[2]
        assert raw.group is not None
        members = list(raw.group.members[:total])
        group = raw.group.model_copy(
            update={
                "declared_by": "router",
                "total": total,
                "usable": usable,
                "pick": members[1].id if total > 1 else members[0].id,
                "members": members,
            }
        )
        return raw.model_copy(update={"id": pool, "group": group, "state": "ok"})

    def test_multi_account_ready_router_group_bypasses_provider_quota_hold(self):
        from omnigent.server.session_choice import (
            EffectiveQuotaReadings,
            _advisory_pool_entries,
            build_pool_state_summary,
            state_for,
        )
        from omnigent.usage.route_holds import RouteHold

        host = "east"
        route = json.dumps([host, "orch", "launcher"])
        app = SimpleNamespace(state=SimpleNamespace())
        state = state_for(app)
        hold = RouteHold(
            route=route,
            state="limited",
            until=NOW + 5 * 86400,
            code="provider_quota_reached",
            observed_at=NOW - 60,
        )
        state.route_holds.record("owner", hold, None)
        gemini_view = self._router_view(pool="gemini", total=3, usable=2)
        claude_view = self._router_view(pool="claude-gpt", total=3, usable=0)
        readings = EffectiveQuotaReadings(
            {"gemini": gemini_view, "claude-gpt": claude_view}, state, "owner", NOW
        )
        obs = [
            self._ready_obs("gemini", admission="ready"),
            self._ready_obs("claude-gpt", admission="unavailable"),
        ]
        settings = SessionChoice.model_validate(
            {
                "enabled": True,
                "workTypes": [{"id": "debug", "label": "Debug"}],
                "hosts": {
                    host: {
                        "debug": [
                            [{"links": [{"agent": "orch", "model": MODEL, "meter": "gemini"}]}]
                        ]
                    }
                },
            }
        )
        req = ChoiceRequest(
            "owner",
            host,
            {"orch": "antigravity"},
            harnesses={"orch": "ag-acp"},
            pool_admission_ready={"gemini": NOW + 900},
            pool_admission_blocks={"claude-gpt": NOW + 600},
        )
        # Advisory summary: gemini admitted with no phantom passive_hold, claude-gpt held.
        adv = _advisory_pool_entries(
            None,
            ChoiceRequest("owner", host, {"orch": "antigravity"}),
            {"gemini": gemini_view, "claude-gpt": claude_view},
            NOW,
            pool_admissions=obs,
            route_holds=[hold],
        )
        by_pool = {entry.pool: entry for entry in adv}
        self.assertEqual(by_pool["gemini"].admission, "admitted")
        self.assertEqual(by_pool["claude-gpt"].admission, "held")
        self.assertEqual(set(by_pool), {"gemini", "claude-gpt"})

        # Selector + configured pool state summary bypass hold for ready gemini.
        choice = choose(settings, "debug", req, readings, {}, {}, {}, {}, now=NOW)
        self.assertEqual(choice.outcome, "pick", choice.skipped)
        summary = build_pool_state_summary(
            settings,
            req,
            readings,
            {},
            {},
            {},
            now=NOW,
            work_type="debug",
            pool_admissions=obs,
            route_holds=[hold],
        )
        self.assertEqual(summary[0].admission, "admitted")

        # Single-account, usable=0, missing ready obs, billing stop, relay_limit,
        # explicit member pin, and pinned endpoint all stay blocked.
        for case in (
            "single_account",
            "usable_zero",
            "no_ready_obs",
            "billing_stop",
            "relay_limit",
            "member_pin",
            "endpoint_pin",
        ):
            with self.subTest(case=case):
                case_app = SimpleNamespace(state=SimpleNamespace())
                case_state = state_for(case_app)
                case_route = (
                    json.dumps([host, "orch", "ep-1234567890ab"])
                    if case == "endpoint_pin"
                    else route
                )
                case_hold = RouteHold(
                    route=case_route,
                    state="stopped" if case == "billing_stop" else "limited",
                    until=None if case == "billing_stop" else NOW + 5 * 86400,
                    code=(
                        "billing_disabled"
                        if case == "billing_stop"
                        else "relay_limit"
                        if case == "relay_limit"
                        else "provider_quota_reached"
                    ),
                    observed_at=NOW - 60,
                )
                case_state.route_holds.record("owner", case_hold, None)
                case_view = self._router_view(
                    pool="gemini",
                    total=1 if case == "single_account" else 3,
                    usable=0 if case == "usable_zero" else (1 if case == "single_account" else 2),
                )
                case_obs = (
                    []
                    if case == "no_ready_obs"
                    else [self._ready_obs("gemini", admission="ready")]
                )
                case_adv = _advisory_pool_entries(
                    None,
                    ChoiceRequest("owner", host, {"orch": "antigravity"}),
                    {"gemini": case_view},
                    NOW,
                    pool_admissions=case_obs,
                    route_holds=[case_hold],
                )
                if case not in {"member_pin"}:
                    self.assertEqual(case_adv[0].admission, "held", case)
                if case == "member_pin":
                    from omnigent.server.session_choice import hold_bypassed_for_router_group

                    self.assertFalse(
                        hold_bypassed_for_router_group(
                            case_hold,
                            case_view,
                            pool="gemini",
                            route=case_route,
                            pool_admission_ready={"gemini": NOW + 900},
                            pool_admission_blocks={},
                            now=NOW,
                            raw_pool=IDS[0],
                        )
                    )
                if case == "endpoint_pin":
                    from omnigent.server.session_choice import hold_bypassed_for_router_group

                    self.assertFalse(
                        hold_bypassed_for_router_group(
                            case_hold,
                            case_view,
                            pool="gemini",
                            route=case_route,
                            pool_admission_ready={"gemini": NOW + 900},
                            pool_admission_blocks={},
                            now=NOW,
                        )
                    )

    def test_record_quota_exhaustion_skips_hold_only_for_healthy_router_group(self):
        from contextlib import asynccontextmanager
        from datetime import UTC, datetime, timedelta

        from omnigent.server.session_choice import state_for
        from omnigent.server.session_choice_runtime import (
            admit_ordinary_route,
            record_quota_exhaustion,
            release_choice_retry_at,
        )
        from omnigent.usage.contract import PoolAdmissionObservation
        from omnigent.usage.route_holds import RouteHold

        class _Locks:
            @asynccontextmanager
            async def hold(self, _key: str):
                yield

        async def _verify(usable: int, admission_state: str | None) -> bool:
            host = "east"
            conv = Conversation(
                id="conv_ag_rg",
                root_conversation_id="conv_ag_rg",
                host_id=host,
                agent_id="orch",
                model_override=MODEL,
                harness_override="ag-acp",
                created_at=int(NOW),
                updated_at=int(NOW),
                labels={"omnigent.session_choice": json.dumps({"pool": "gemini"})},
            )
            store = SimpleNamespace(
                get_conversation=lambda sid: conv if sid == conv.id else None,
                get_conversations=lambda ids: [conv] if conv.id in ids else [],
            )
            view = self._router_view(pool="gemini", total=3, usable=usable)
            service = SimpleNamespace(pool_readings=lambda _ctx, now: {"gemini": view})
            app = SimpleNamespace(
                state=SimpleNamespace(
                    conversation_store=store,
                    child_cap_locks=_Locks(),
                    agent_quota_service=service,
                )
            )
            state = state_for(app)
            if admission_state is not None:
                now_dt = datetime.now(tz=UTC)
                state.pool_admission.record(
                    "local",
                    (
                        PoolAdmissionObservation.model_validate(
                            {
                                "host": host,
                                "pool": "gemini",
                                "admission": admission_state,
                                "reason": None,
                                "observedAt": now_dt.isoformat(),
                                "validUntil": (now_dt + timedelta(minutes=15)).isoformat(),
                                "retryAt": None,
                            }
                        ),
                    ),
                    time.time(),
                )
            with (
                patch(
                    "omnigent.server.session_collab.collab_owner_for",
                    return_value="local",
                ),
                patch(
                    "omnigent.server.session_choice_runtime._session_provider_route",
                    return_value=json.dumps([host, "orch", "launcher"]),
                ),
                patch(
                    "omnigent.server.session_choice_runtime._pool_readings",
                    return_value={"gemini": view},
                ),
            ):
                await record_quota_exhaustion(
                    app,
                    conv,
                    "⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
                    actor=None,
                    from_runner=True,
                    response_id="resp-ag-rg-1",
                )
                return bool(state.route_holds.active_for("local", time.time()))

        self.assertFalse(asyncio.run(_verify(usable=2, admission_state="ready")))
        self.assertTrue(asyncio.run(_verify(usable=0, admission_state="ready")))
        self.assertTrue(asyncio.run(_verify(usable=2, admission_state=None)))
        self.assertTrue(asyncio.run(_verify(usable=2, admission_state="unavailable")))

        # Pre-existing launcher hold is bypassed by admit_ordinary_route & release_choice_retry_at.
        async def _verify_bypass() -> None:
            host = "east"
            route = json.dumps([host, "orch", "launcher"])
            conv = Conversation(
                id="conv_ag_bypass",
                root_conversation_id="conv_ag_bypass",
                host_id=host,
                agent_id="orch",
                model_override=MODEL,
                harness_override="ag-acp",
                created_at=int(NOW),
                updated_at=int(NOW),
                labels={
                    "omnigent.session_choice": json.dumps({"pool": "gemini", "poolRoute": route}),
                },
            )
            queued_conv = replace(
                conv,
                labels={
                    **conv.labels,
                    "omnigent.startup.session_choice": "queued@east@gemini",
                },
            )
            store = SimpleNamespace(
                get_conversation=lambda sid: conv if sid == conv.id else None,
            )
            view = self._router_view(pool="gemini", total=3, usable=2)
            service = SimpleNamespace(pool_readings=lambda _ctx, now: {"gemini": view})
            app = SimpleNamespace(
                state=SimpleNamespace(
                    conversation_store=store,
                    permission_store=None,
                    child_cap_locks=_Locks(),
                    agent_quota_service=service,
                )
            )
            state = state_for(app)
            now_ts = time.time()
            state.route_holds.record(
                "local",
                RouteHold(
                    route=route,
                    state="limited",
                    until=now_ts + 5 * 86400,
                    code="provider_quota_reached",
                    observed_at=now_ts - 60,
                ),
                None,
            )
            now_dt = datetime.fromtimestamp(now_ts, tz=UTC)
            state.pool_admission.record(
                "local",
                (
                    PoolAdmissionObservation.model_validate(
                        {
                            "host": host,
                            "pool": "gemini",
                            "admission": "ready",
                            "reason": None,
                            "observedAt": now_dt.isoformat(),
                            "validUntil": (now_dt + timedelta(minutes=15)).isoformat(),
                            "retryAt": None,
                        }
                    ),
                ),
                now_ts,
            )
            with (
                patch(
                    "omnigent.server.session_collab.collab_owner_for",
                    return_value="local",
                ),
                patch(
                    "omnigent.server.session_choice_runtime._session_admission_route",
                    return_value=route,
                ),
                patch(
                    "omnigent.server.session_choice_runtime._pool_readings",
                    return_value={"gemini": view},
                ),
            ):
                await admit_ordinary_route(app, conv, host)
                self.assertIsNone(release_choice_retry_at(app, queued_conv, host, now=now_ts))

        asyncio.run(_verify_bypass())

    def test_transactional_quota_bypass_checks_db_replacement_expiry_and_errors(self):
        from contextlib import asynccontextmanager
        from datetime import UTC, datetime, timedelta

        from omnigent.server.session_choice import state_for
        from omnigent.server.session_choice_runtime import (
            ProviderRouteLimited,
            _session_router_group_quota_bypass_deadline,
            admit_ordinary_route,
            record_quota_exhaustion,
            release_choice_retry_at,
        )
        from omnigent.usage.contract import PoolAdmissionObservation
        from omnigent.usage.route_holds import RouteHold, RouteHolds, _route_storage_key

        class _Locks:
            @asynccontextmanager
            async def hold(self, _key: str):
                yield

        class _FakeStore:
            def __init__(self) -> None:
                self.rows: dict[tuple[str, str], dict] = {}
                self.on_read_hook = None

            def read(self, owner: str, *, prefix: str = "") -> dict[str, dict]:
                if self.on_read_hook is not None:
                    hook = self.on_read_hook
                    self.on_read_hook = None
                    hook()
                return {
                    key: dict(val)
                    for (row_owner, key), val in self.rows.items()
                    if row_owner == owner and key.startswith(prefix)
                }

            def write(self, owner: str, key: str, payload: dict) -> None:
                self.rows[(owner, key)] = dict(payload)

            def delete(self, owner: str, key: str) -> None:
                self.rows.pop((owner, key), None)

            def upsert(self, owner: str, key: str, merge):
                existing = self.rows.get((owner, key))
                merged = merge(existing)
                if merged is None:
                    return existing, False
                self.rows[(owner, key)] = dict(merged)
                return dict(merged), True

            def update_existing(self, owner: str, key: str, update):
                existing = self.rows.get((owner, key))
                if existing is None:
                    return None, False
                updated = update(existing)
                if updated is None:
                    return existing, False
                self.rows[(owner, key)] = dict(updated)
                return dict(updated), True

        host = "east"
        route = json.dumps([host, "orch", "launcher"])
        key = _route_storage_key(route)
        now_ts = time.time()

        # 1. Replaced hold (billing_disabled / relay_limit) blocks at DB admission time.
        for replacement_state, replacement_code in (
            ("stopped", "billing_disabled"),
            ("limited", "relay_limit"),
        ):
            with self.subTest(replacement=replacement_code):
                store = _FakeStore()
                store.write(
                    "local",
                    key,
                    RouteHold(
                        route=route,
                        state="limited",
                        until=now_ts + 5 * 86400,
                        code="provider_quota_reached",
                        observed_at=now_ts - 60,
                    ).model_dump(),
                )
                holds = RouteHolds()
                holds.hydrate("local", store, now_ts)  # type: ignore[arg-type]
                self.assertTrue(
                    holds.can_admit_routes(
                        "local",
                        (route,),
                        store,  # type: ignore[arg-type]
                        now_ts,
                        quota_bypass_deadlines={route: now_ts + 60},
                    )
                )
                # Another replica replaces the hold before commit.
                store.write(
                    "local",
                    key,
                    RouteHold(
                        route=route,
                        state=replacement_state,  # type: ignore[arg-type]
                        until=None if replacement_state == "stopped" else now_ts + 3600,
                        code=replacement_code,
                        observed_at=now_ts,
                    ).model_dump(),
                )
                self.assertEqual(
                    holds.admit_routes(
                        "local",
                        (route,),
                        store,  # type: ignore[arg-type]
                        now_ts,
                        quota_bypass_deadlines={route: now_ts + 60},
                    ),
                    "blocked",
                )

        # 2. Expired ready observation blocks commit.
        exp_store = _FakeStore()
        exp_store.write(
            "local",
            key,
            RouteHold(
                route=route,
                state="limited",
                until=now_ts + 5 * 86400,
                code="provider_quota_reached",
                observed_at=now_ts - 60,
            ).model_dump(),
        )
        exp_holds = RouteHolds()
        exp_holds.hydrate("local", exp_store, now_ts)  # type: ignore[arg-type]
        self.assertEqual(
            exp_holds.admit_routes(
                "local",
                (route,),
                exp_store,  # type: ignore[arg-type]
                now_ts,
                quota_bypass_deadlines={route: now_ts - 1.0},
            ),
            "blocked",
        )

        # 3. admit_ordinary_route hits authoritative store even when cached hold is quota.
        async def _verify_ordinary_replacement() -> None:
            store = _FakeStore()
            store.write(
                "local",
                key,
                RouteHold(
                    route=route,
                    state="limited",
                    until=now_ts + 5 * 86400,
                    code="provider_quota_reached",
                    observed_at=now_ts - 60,
                ).model_dump(),
            )
            conv = Conversation(
                id="conv_ag_db_race",
                root_conversation_id="conv_ag_db_race",
                host_id=host,
                agent_id="orch",
                model_override=MODEL,
                harness_override="ag-acp",
                created_at=int(now_ts),
                updated_at=int(now_ts),
                labels={
                    "omnigent.session_choice": json.dumps({"pool": "gemini", "poolRoute": route}),
                },
            )
            conv_store = SimpleNamespace(
                get_conversation=lambda sid: conv if sid == conv.id else None,
            )
            view = self._router_view(pool="gemini", total=3, usable=2)
            service = SimpleNamespace(pool_readings=lambda _ctx, now: {"gemini": view})
            app = SimpleNamespace(
                state=SimpleNamespace(
                    conversation_store=conv_store,
                    permission_store=None,
                    child_cap_locks=_Locks(),
                    agent_quota_service=service,
                    usage_snapshot_store=store,
                )
            )
            state = state_for(app)
            now_dt = datetime.fromtimestamp(now_ts, tz=UTC)
            state.pool_admission.record(
                "local",
                (
                    PoolAdmissionObservation.model_validate(
                        {
                            "host": host,
                            "pool": "gemini",
                            "admission": "ready",
                            "reason": None,
                            "observedAt": now_dt.isoformat(),
                            "validUntil": (now_dt + timedelta(minutes=15)).isoformat(),
                            "retryAt": None,
                        }
                    ),
                ),
                now_ts,
            )
            state.route_holds.hydrate("local", store, now_ts)  # type: ignore[arg-type]
            # Replace DB row with billing_disabled while cache still holds provider_quota_reached.
            store.write(
                "local",
                key,
                RouteHold(
                    route=route,
                    state="stopped",
                    until=None,
                    code="billing_disabled",
                    observed_at=now_ts + 1,
                ).model_dump(),
            )
            with (
                patch("omnigent.server.session_collab.collab_owner_for", return_value="local"),
                patch(
                    "omnigent.server.session_choice_runtime._session_admission_route",
                    return_value=route,
                ),
                patch(
                    "omnigent.server.session_choice_runtime._route_snapshot_store",
                    return_value=store,
                ),
                patch(
                    "omnigent.server.session_choice_runtime._pool_readings",
                    return_value={"gemini": view},
                ),
            ):
                with self.assertRaises(ProviderRouteLimited):
                    await admit_ordinary_route(app, conv, host)

        asyncio.run(_verify_ordinary_replacement())

        # 4. Lookup errors fail closed (preserve hold) without crashing callers.
        async def _verify_lookup_error_boundary() -> None:
            conv = Conversation(
                id="conv_ag_err_boundary",
                root_conversation_id="conv_ag_err_boundary",
                host_id=host,
                agent_id="orch",
                model_override=MODEL,
                harness_override="ag-acp",
                created_at=int(now_ts),
                updated_at=int(now_ts),
                labels={
                    "omnigent.session_choice": json.dumps({"pool": "gemini", "poolRoute": route}),
                },
            )
            queued = replace(
                conv,
                labels={
                    **conv.labels,
                    "omnigent.startup.session_choice": "queued@east@gemini",
                },
            )
            service = SimpleNamespace(pool_readings=lambda _ctx, now: {})
            app = SimpleNamespace(
                state=SimpleNamespace(
                    conversation_store=SimpleNamespace(
                        get_conversation=lambda sid: conv if sid == conv.id else None
                    ),
                    permission_store=None,
                    child_cap_locks=_Locks(),
                    agent_quota_service=service,
                )
            )
            state = state_for(app)
            now_dt = datetime.fromtimestamp(now_ts, tz=UTC)
            state.pool_admission.record(
                "local",
                (
                    PoolAdmissionObservation.model_validate(
                        {
                            "host": host,
                            "pool": "gemini",
                            "admission": "ready",
                            "reason": None,
                            "observedAt": now_dt.isoformat(),
                            "validUntil": (now_dt + timedelta(minutes=15)).isoformat(),
                            "retryAt": None,
                        }
                    ),
                ),
                now_ts,
            )
            state.route_holds.record(
                "local",
                RouteHold(
                    route=route,
                    state="limited",
                    until=now_ts + 5 * 86400,
                    code="provider_quota_reached",
                    observed_at=now_ts - 60,
                ),
                None,
            )
            with (
                patch("omnigent.server.session_collab.collab_owner_for", return_value="local"),
                patch(
                    "omnigent.server.session_choice_runtime._session_admission_route",
                    return_value=route,
                ),
                patch(
                    "omnigent.server.session_choice_runtime._session_provider_route",
                    return_value=route,
                ),
                patch(
                    "omnigent.server.session_choice_runtime._pool_readings",
                    side_effect=RuntimeError("quota store down"),
                ),
            ):
                self.assertIsNone(
                    _session_router_group_quota_bypass_deadline(
                        app, conv, host, "local", route, now_ts, state, pool_hint="gemini"
                    )
                )
                with self.assertRaises(ProviderRouteLimited):
                    await admit_ordinary_route(app, conv, host)
                self.assertIsNotNone(release_choice_retry_at(app, queued, host, now=now_ts))
                await record_quota_exhaustion(
                    app,
                    conv,
                    "⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
                    actor=None,
                    from_runner=True,
                    response_id="resp-err-1",
                )
                self.assertTrue(state.route_holds.active_for("local", now_ts))

        asyncio.run(_verify_lookup_error_boundary())

    def test_create_release_and_availability_enforce_quota_bypass_atomically(self):
        from datetime import UTC, datetime

        from fastapi import HTTPException
        from pydantic import BaseModel

        from omnigent.server.dispatch_availability import (
            DispatchAvailabilityNotices,
            _DispatchWatch,
        )
        from omnigent.server.session_choice import (
            CHOICE_LABEL,
            SLOT_LABEL,
            RunningIdentity,
            state_for,
        )
        from omnigent.server.session_choice_runtime import admit_create, plan_release_choice
        from omnigent.usage.contract import PoolAdmissionObservation
        from omnigent.usage.route_holds import RouteHold
        from omnigent.usage.routes import HarnessRoutes
        from tests.server.test_route_admission import _make_recovery_env

        class _Body(BaseModel):
            parent_session_id: str | None = None
            work_type: str | None = "work"
            agent_id: str | None = "c" * 32
            user_named: bool = False
            choice_reason: str | None = "probe"
            model_override: str | None = MODEL
            reasoning_effort: str | None = None
            permission_tier: str | None = None
            permission_mode: str | None = None
            host_id: str | None = "a" * 32
            host_type: str = "host"
            project_id: str | None = None
            sandbox_provider: str | None = None
            sub_agent_name: str | None = None
            harness_override: str | None = None
            exclude: list[str] = []
            differ_from: str | None = None
            require_work_type: bool = False

        owner = "owner@example.test"
        host = "a" * 32
        agent = "c" * 32
        t0 = NOW
        ag_routes = {
            "antigravity": HarnessRoutes(
                default_provider="launcher",
                providers={},
                launcher=True,
                official=False,
            )
        }
        route = json.dumps([host, agent, "launcher"])

        async def _run_case(case: str) -> None:
            with TemporaryDirectory() as tmpdir:
                db_uri = f"sqlite:///{Path(tmpdir) / f'{case}.db'}"
                app, _service, store, convs, prefs, _settings, _rm = _make_recovery_env(
                    db_uri,
                    mode="meter",
                    host_routes=ag_routes,
                    agent=agent,
                    model=MODEL,
                )
                settings = SessionChoice.model_validate(
                    {
                        "schemaVersion": 1,
                        "enabled": True,
                        "workTypes": [{"id": "work", "label": "Work"}],
                        "hosts": {
                            host: {
                                "work": [
                                    [
                                        {
                                            "links": [
                                                {
                                                    "agent": agent,
                                                    "model": MODEL,
                                                    "meter": "gemini",
                                                }
                                            ]
                                        }
                                    ]
                                ]
                            }
                        },
                    }
                )
                prefs.replace_session_choice(
                    owner,
                    settings.model_dump(mode="json", by_alias=True, exclude_none=True),
                    prefs.session_choice(owner)["revision"],
                )
                state = state_for(app)
                clock = [t0]
                ready_until = t0 + 120.0
                now_dt = datetime.fromtimestamp(t0, tz=UTC)
                state.pool_admission.record(
                    owner,
                    (
                        PoolAdmissionObservation.model_validate(
                            {
                                "host": host,
                                "pool": "gemini",
                                "admission": "ready",
                                "reason": None,
                                "observedAt": now_dt.isoformat(),
                                "validUntil": datetime.fromtimestamp(
                                    ready_until, tz=UTC
                                ).isoformat(),
                                "retryAt": None,
                            }
                        ),
                    ),
                    t0,
                )
                state.route_holds.record(
                    owner,
                    RouteHold(
                        route=route,
                        state="limited",
                        until=t0 + 5 * 86400,
                        code="provider_quota_reached",
                        observed_at=t0 - 60,
                    ),
                    store,
                )
                view = self._router_view(
                    pool="gemini",
                    total=1 if case == "single_account" else 3,
                    usable=0 if case == "usable_zero" else (1 if case == "single_account" else 2),
                )
                caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
                queued = convs.create_conversation(
                    host_id=host,
                    agent_id=agent,
                    model_override=MODEL,
                    workspace="/opt/work/project",
                    labels={
                        SLOT_LABEL: f"queued@{host}@gemini",
                        CHOICE_LABEL: json.dumps(
                            {
                                "agent": agent,
                                "model": MODEL,
                                "meter": "gemini",
                                "pool": "gemini",
                                "poolRoute": route,
                                "work_type": "work",
                            }
                        ),
                    },
                )
                req = ChoiceRequest(
                    owner,
                    host,
                    products={agent: "antigravity"},
                    harnesses={agent: "ag-acp"},
                    host_routes=ag_routes,
                    pool_admission_ready={"gemini": ready_until},
                )

                async def _ctx(*_a, **_kw):
                    return replace(req, preview=bool(_kw.get("preview", False)))

                async def _auth(_a, r):
                    return r

                with (
                    patch("omnigent.server.session_choice_runtime.time.time", lambda: clock[0]),
                    patch("omnigent.usage.route_holds.time.time", lambda: clock[0]),
                    patch("omnigent.server.session_collab.collab_owner_for", return_value=owner),
                    patch(
                        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
                        return_value="ag-acp",
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime.session_identity",
                        lambda _a, s, *_args, **_kw: RunningIdentity(
                            s.id, agent, host, MODEL, product="antigravity"
                        ),
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
                        return_value=(settings, SimpleNamespace(revision="rev-1", locks={})),
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime.choice_settings",
                        return_value=settings,
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime.read_provider_groups",
                        return_value={},
                    ),
                    patch("omnigent.server.session_choice_runtime.context_request", _ctx),
                    patch("omnigent.server.session_choice_runtime.authorize_agents", _auth),
                    patch(
                        "omnigent.server.session_choice_runtime._pool_readings",
                        return_value={"gemini": view},
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime.inputs",
                        return_value=({"gemini": view}, {}, {}),
                    ),
                ):
                    notices = DispatchAvailabilityNotices(convs)
                    watch = _DispatchWatch(
                        owner=owner,
                        parent_id=caller.id,
                        host_id=host,
                        work_type="work",
                        pools=frozenset({"gemini"}),
                        routes=frozenset({route}),
                        created_at=t0,
                        expires_at=t0 + 600,
                    )
                    if case == "healthy":
                        async with admit_create(
                            app, _Body(parent_session_id=caller.id), caller, owner
                        ) as chosen:
                            self.assertIsNotNone(chosen)
                            assert (
                                chosen is not None and chosen._commit_route_admission is not None
                            )
                            self.assertFalse(await chosen._commit_route_admission(True))
                        plan = await plan_release_choice(app, queued, host)
                        self.assertEqual(plan.action, "admit")
                        assert plan.commit_route is not None
                        self.assertEqual(await plan.commit_route(), "admitted")
                        ready, picked_pool, _dl = await notices._probe_routing_ready(
                            app, caller, watch, t0
                        )
                        self.assertTrue(ready)
                        self.assertEqual(picked_pool, "gemini")
                    elif case == "replaced_billing":
                        with self.assertRaises(HTTPException) as ctx:
                            async with admit_create(
                                app, _Body(parent_session_id=caller.id), caller, owner
                            ) as chosen:
                                assert (
                                    chosen is not None
                                    and chosen._commit_route_admission is not None
                                )
                                store.upsert(
                                    owner,
                                    RouteHold(
                                        route=route,
                                        state="stopped",
                                        code="billing_disabled",
                                        observed_at=t0 + 1,
                                    ).storage_key(),
                                    lambda _old: RouteHold(
                                        route=route,
                                        state="stopped",
                                        code="billing_disabled",
                                        observed_at=t0 + 1,
                                    ).model_dump(),
                                )
                        self.assertEqual(ctx.exception.status_code, 409)
                        ready, _picked, _dl = await notices._probe_routing_ready(
                            app, caller, watch, t0
                        )
                        self.assertFalse(ready)
                    elif case == "expired_before_commit":
                        plan = await plan_release_choice(app, queued, host)
                        self.assertEqual(plan.action, "admit")
                        assert plan.commit_route is not None
                        clock[0] = ready_until + 5.0
                        self.assertEqual(await plan.commit_route(), "blocked")
                    elif case == "revoked_unavailable_before_commit":
                        plan = await plan_release_choice(app, queued, host)
                        self.assertEqual(plan.action, "admit")
                        assert plan.commit_route is not None
                        with self.assertRaises(HTTPException) as ctx:
                            async with admit_create(
                                app, _Body(parent_session_id=caller.id), caller, owner
                            ):
                                state.pool_admission.record(
                                    owner,
                                    (
                                        PoolAdmissionObservation.model_validate(
                                            {
                                                "host": host,
                                                "pool": "gemini",
                                                "admission": "unavailable",
                                                "reason": "agrouter_exhausted",
                                                "observedAt": datetime.fromtimestamp(
                                                    t0 + 1, tz=UTC
                                                ).isoformat(),
                                                "validUntil": datetime.fromtimestamp(
                                                    ready_until + 60, tz=UTC
                                                ).isoformat(),
                                                "retryAt": None,
                                            }
                                        ),
                                    ),
                                    t0 + 1,
                                )
                        self.assertEqual(ctx.exception.status_code, 409)
                        self.assertEqual(await plan.commit_route(), "blocked")
                    else:
                        # single_account / usable_zero stay held at all 3 entry points.
                        with self.assertRaises(HTTPException) as ctx:
                            async with admit_create(
                                app, _Body(parent_session_id=caller.id), caller, owner
                            ):
                                pass
                        self.assertEqual(ctx.exception.status_code, 409)
                        plan = await plan_release_choice(app, queued, host)
                        self.assertNotEqual(plan.action, "admit")
                        ready, _picked, _dl = await notices._probe_routing_ready(
                            app, caller, watch, t0
                        )
                        self.assertFalse(ready)

        for case in (
            "healthy",
            "replaced_billing",
            "expired_before_commit",
            "revoked_unavailable_before_commit",
            "single_account",
            "usable_zero",
        ):
            with self.subTest(case=case):
                asyncio.run(_run_case(case))

    def test_unlabeled_ordinary_session_quota_bypass_and_strict_read_failures(self):
        from datetime import UTC, datetime

        from fastapi import HTTPException

        from omnigent.server.session_choice import state_for
        from omnigent.server.session_choice_runtime import (
            ProviderRouteLimited,
            admit_ordinary_route,
        )
        from omnigent.usage.contract import PoolAdmissionObservation
        from omnigent.usage.route_holds import RouteHold
        from omnigent.usage.routes import HarnessRoutes
        from tests.server.test_route_admission import _make_recovery_env

        owner = "owner@example.test"
        host = "a" * 32
        agent = "c" * 32
        t0 = time.time()
        ag_routes = {
            "antigravity": HarnessRoutes(
                default_provider="launcher",
                providers={},
                launcher=True,
                official=False,
            )
        }
        route = json.dumps([host, agent, "launcher"])

        async def _run(mode: str) -> None:
            with TemporaryDirectory() as tmpdir:
                db_uri = f"sqlite:///{Path(tmpdir) / f'{mode}.db'}"
                app, _service, store, convs, prefs, _settings, _rm = _make_recovery_env(
                    db_uri,
                    mode="meter",
                    host_routes=ag_routes,
                    agent=agent,
                    model=MODEL,
                )
                settings = SessionChoice.model_validate(
                    {
                        "schemaVersion": 1,
                        "enabled": True,
                        "workTypes": [{"id": "work", "label": "Work"}],
                        "hosts": {
                            host: {
                                "work": [
                                    [
                                        {
                                            "links": [
                                                {
                                                    "agent": agent,
                                                    "model": MODEL,
                                                    "meter": "gemini",
                                                }
                                            ]
                                        }
                                    ]
                                ]
                            }
                        },
                    }
                )
                prefs.replace_session_choice(
                    owner,
                    settings.model_dump(mode="json", by_alias=True, exclude_none=True),
                    prefs.session_choice(owner)["revision"],
                )
                conv = convs.create_conversation(
                    host_id=host,
                    agent_id=agent,
                    model_override=MODEL,
                    harness_override="ag-acp",
                    workspace="/opt/work/project",
                    labels={},
                )
                state = state_for(app)
                state.route_holds.record(
                    owner,
                    RouteHold(
                        route=route,
                        state="limited",
                        until=t0 + 5 * 86400,
                        code="provider_quota_reached",
                        observed_at=t0 - 60,
                    ),
                    store,
                )
                state.pool_admission.record(
                    owner,
                    (
                        PoolAdmissionObservation.model_validate(
                            {
                                "host": host,
                                "pool": "gemini",
                                "admission": "ready",
                                "reason": None,
                                "observedAt": datetime.fromtimestamp(t0, tz=UTC).isoformat(),
                                "validUntil": datetime.fromtimestamp(t0 + 120, tz=UTC).isoformat(),
                                "retryAt": None,
                            }
                        ),
                    ),
                    t0,
                )
                view = self._router_view(pool="gemini", total=3, usable=2)
                with (
                    patch("omnigent.server.session_collab.collab_owner_for", return_value=owner),
                    patch(
                        "omnigent.server.session_choice_runtime._session_admission_route",
                        return_value=route,
                    ),
                    patch(
                        "omnigent.server.session_choice_runtime._pool_readings",
                        return_value={"gemini": view},
                    ),
                    patch(
                        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
                        return_value="ag-acp",
                    ),
                ):
                    if mode == "healthy_unlabeled":
                        await admit_ordinary_route(app, conv, host)
                    elif mode == "strict_alias_error":
                        with patch.object(prefs, "get", side_effect=RuntimeError("prefs down")):
                            with self.assertRaises(ProviderRouteLimited):
                                await admit_ordinary_route(app, conv, host)
                    else:
                        with patch(
                            "omnigent.server.session_choice_runtime.choice_settings",
                            side_effect=HTTPException(503, "settings unavailable"),
                        ):
                            with self.assertRaises(ProviderRouteLimited):
                                await admit_ordinary_route(app, conv, host)

        for mode in ("healthy_unlabeled", "strict_alias_error", "settings_error"):
            with self.subTest(mode=mode):
                asyncio.run(_run(mode))


if __name__ == "__main__":
    unittest.main()
