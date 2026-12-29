"""Focused offline tests for the ``collab.cx-completion/1`` consumer boundary."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, cast

from omnigent.entities import Conversation
from omnigent.host.cxrouter_completion_observations import (
    COMPLETION_OBSERVATIONS_MAX_BYTES,
    COMPLETION_OBSERVATIONS_SCHEMA,
    COMPLETION_OBSERVATIONS_TTL,
    CompletionObservationIndex,
    completion_observations_enabled,
    parse_completion_observations,
    parse_completion_observations_snapshot,
    read_completion_observations,
)
from omnigent.host.frames import (
    CAP_CODEX_COMPLETION_OBSERVATIONS,
    HostHarnessAdmissionFrame,
    HostHelloFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.agent_quota import AgentQuotaService
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostRegistry
from omnigent.server.user_preferences_store import SESSION_COLLAB_NAMESPACE
from omnigent.usage.contract import UsageReportV2

NOW = 1_800_000_060.0
NOW_INT = int(NOW)
HOST_ID = "11111111111111111111111111111111"
OTHER_HOST_ID = "22222222222222222222222222222222"
THREAD_A = "11111111-1111-4111-8111-111111111111"
THREAD_B = "22222222-2222-4222-8222-222222222222"
POLICY_REV = "a" * 64
PUB_REV = f"{'f' * 64}.{'1' * 32}"
IDGEN_TR = f"idgen_{'a' * 24}"
IDGEN_KR = f"idgen_{'b' * 24}"


def _sha(thread_id: str) -> str:
    return hashlib.sha256(thread_id.encode("utf-8")).hexdigest()


def _snapshot(
    *,
    host: str | None = "ALPHA",
    sequence: int = 1,
    primary_count: int = 3,
    rows: list[dict[str, Any]] | None = None,
    route_identities: dict[str, str | None] | None = None,
    policy_revision: str = POLICY_REV,
    publication_revision: str = PUB_REV,
) -> dict[str, Any]:
    identities = (
        route_identities
        if route_identities is not None
        else (
            {"alpha": IDGEN_TR}
            if primary_count == 1
            else {"alpha": IDGEN_TR, "beta": IDGEN_KR, "official": None}
        )
    )
    resolved_rows = rows if rows is not None else []
    attempt_seq = max((int(r["attempt_order"]) for r in resolved_rows), default=0)
    return {
        "schema": COMPLETION_OBSERVATIONS_SCHEMA,
        "version": 1,
        "host": host,
        "policy_revision": policy_revision,
        "publication_revision": publication_revision,
        "configured_primary_count": len(identities),
        "sequence": sequence,
        "attempt_sequence": attempt_seq,
        "route_identities": identities,
        "rows": resolved_rows,
    }


def _row(
    thread_id: str,
    *,
    provider_id: str = "alpha",
    pool_id: str | None = "pool-alpha",
    served_model: str | None = "upstream-m1",
    canonical_model: str | None = "model-m1",
    identity_generation: str | None = IDGEN_TR,
    attribution_state: str = "verified",
    unknown_reason: str | None = None,
    attempt_order: int = 1,
    request_order: int = 1,
    accepted_at: int = NOW_INT - 10,
    sequence: int = 1,
    policy_revision: str = POLICY_REV,
    publication_revision: str = PUB_REV,
) -> dict[str, Any]:
    return {
        "thread_key": _sha(thread_id),
        "provider_id": provider_id,
        "pool_id": pool_id,
        "served_model": served_model,
        "canonical_model": canonical_model,
        "identity_generation": identity_generation,
        "policy_revision": policy_revision,
        "publication_revision": publication_revision,
        "attribution_state": attribution_state,
        "unknown_reason": unknown_reason,
        "attempt_order": attempt_order,
        "request_order": request_order,
        "accepted_at": accepted_at,
        "expires_at": accepted_at + COMPLETION_OBSERVATIONS_TTL,
        "sequence": sequence,
    }


class _MemPrefs:
    def __init__(self, route_pools: dict[str, str] | None = None) -> None:
        self._route_pools = route_pools or {"alpha": "pool-alpha", "beta": "pool-beta"}

    def get(self, owner: str) -> dict[str, Any]:
        return {
            "settings": {
                SESSION_COLLAB_NAMESPACE: {
                    "sessionChoice": {"codexRoutePools": dict(self._route_pools)}
                }
            }
        }


class _MemConvs:
    def __init__(self, rows: dict[str, Conversation]) -> None:
        self._rows = rows

    def get_conversation(self, cid: str) -> Conversation | None:
        return self._rows.get(cid)


class _DummyWs:
    async def send_text(self, data: str) -> None:
        return None


def _make_conv(
    cid: str,
    thread_id: str,
    *,
    harness: str = "codex-native",
    host_id: str = HOST_ID,
    model: str = "cxrouter/model-m1",
) -> Conversation:
    return Conversation(
        id=cid,
        created_at=1,
        updated_at=1,
        root_conversation_id=cid,
        host_id=host_id,
        harness_override=harness,
        external_session_id=thread_id,
        model_override=model,
        reported_model="model-m1",
    )


def _index(doc: dict[str, Any], *, received: float | None = None) -> CompletionObservationIndex:
    parsed = parse_completion_observations_snapshot(doc)
    assert parsed is not None
    return CompletionObservationIndex(parsed, time.monotonic() if received is None else received)


def test_read_completion_observations_security_and_absent(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert read_completion_observations(missing) is None

    target = tmp_path / "completion-observations.json"
    doc = _snapshot(rows=[_row(THREAD_A)])
    target.write_text(json.dumps(doc), encoding="utf-8")
    os.chmod(target, 0o600)
    assert parse_completion_observations(read_completion_observations(target)) == doc

    if os.name != "nt":
        os.chmod(target, 0o644)
        assert read_completion_observations(target) == {}
        os.chmod(target, 0o600)

    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert read_completion_observations(link) == {}

    oversized = tmp_path / "big.json"
    oversized.write_bytes(b" " * (COMPLETION_OBSERVATIONS_MAX_BYTES + 1))
    os.chmod(oversized, 0o600)
    assert read_completion_observations(oversized) == {}

    dup = tmp_path / "dup.json"
    dup.write_text('{"schema":"collab.cx-completion/1","schema":"x"}', encoding="utf-8")
    os.chmod(dup, 0o600)
    assert read_completion_observations(dup) == {}


def test_frame_roundtrip_and_invalid_sentinel() -> None:
    plain = HostHarnessAdmissionFrame({}, None)
    encoded_plain = encode_host_frame(plain)
    assert "completion_observations" not in json.loads(encoded_plain)
    decoded_plain = decode_host_frame(encoded_plain)
    assert isinstance(decoded_plain, HostHarnessAdmissionFrame)
    assert decoded_plain.completion_observations is None

    bad_payload = json.dumps(
        {"kind": "host.harness_admission", "admission": {}, "completion_observations": {"bad": 1}}
    )
    decoded_bad = decode_host_frame(bad_payload)
    assert isinstance(decoded_bad, HostHarnessAdmissionFrame)
    assert decoded_bad.completion_observations == {}

    good = _snapshot(rows=[_row(THREAD_A)])
    dup_wire = (
        '{"kind":"host.harness_admission","admission":{},'
        f'"completion_observations":{json.dumps(good)[:-1]},"sequence":9}}}}'
    )
    decoded_dup = decode_host_frame(dup_wire)
    assert isinstance(decoded_dup, HostHarnessAdmissionFrame)
    assert decoded_dup.completion_observations == {}

    decoded_good = decode_host_frame(encode_host_frame(HostHarnessAdmissionFrame({}, None, good)))
    assert isinstance(decoded_good, HostHarnessAdmissionFrame)
    assert decoded_good.completion_observations == good


def test_opt_in_routes_toml_and_reconnect_without_capability(tmp_path: Path) -> None:
    routes = tmp_path / "routes.toml"
    assert completion_observations_enabled(routes) is False
    routes.write_text("completion_observations = false\n", encoding="utf-8")
    assert completion_observations_enabled(routes) is False
    routes.write_text('completion_observations = "true"\n', encoding="utf-8")
    assert completion_observations_enabled(routes) is False
    routes.write_text("completion_observations = true\n", encoding="utf-8")
    assert completion_observations_enabled(routes) is True
    hardlink = tmp_path / "routes-hardlink.toml"
    os.link(routes, hardlink)
    assert completion_observations_enabled(routes) is False

    registry = HostRegistry()
    cap_hello = HostHelloFrame(
        version="1.0.0",
        frame_protocol_version=1,
        name="host-alpha",
        capabilities=[CAP_CODEX_COMPLETION_OBSERVATIONS],
    )
    conn = registry.register(HOST_ID, cast(Any, _DummyWs()), cap_hello, RESERVED_USER_LOCAL)
    snap = _snapshot(sequence=1, rows=[_row(THREAD_A, sequence=1)])
    assert registry.record_completion_observations(conn, snap, 10.0) is True
    # Reconnect omitting capability still fails closed for a previously enrolled host.
    bare_hello = HostHelloFrame(
        version="1.0.0",
        frame_protocol_version=1,
        name="host-alpha",
        capabilities=[],
    )
    conn2 = registry.register(HOST_ID, cast(Any, _DummyWs()), bare_hello, RESERVED_USER_LOCAL)
    assert conn2.completion_observations is not None
    assert conn2.completion_observations.sequence == 0


def test_host_registry_monotonic_sequence_and_reconnect() -> None:
    registry = HostRegistry()
    hello = HostHelloFrame(
        version="1.0.0",
        frame_protocol_version=1,
        name="host-alpha",
        capabilities=[CAP_CODEX_COMPLETION_OBSERVATIONS],
    )
    conn = registry.register(HOST_ID, cast(Any, _DummyWs()), hello, RESERVED_USER_LOCAL)
    assert conn.completion_observations is not None
    assert conn.completion_observations.sequence == 0

    snap5 = _snapshot(sequence=5, rows=[_row(THREAD_A, sequence=5)])
    snap4 = _snapshot(sequence=4, rows=[_row(THREAD_B, sequence=4)])
    assert registry.record_completion_observations(conn, snap5, 10.0) is True
    assert registry.record_completion_observations(conn, snap4, 11.0) is False
    assert conn.completion_observations.sequence == 5
    # Same-connection identical keepalive refreshes receipt timestamp.
    assert registry.record_completion_observations(conn, snap5, 25.0) is True
    assert conn.completion_observations.received == 25.0
    # Corrupt payload clears fail-closed and equal seq 5 cannot restore it.
    assert registry.record_completion_observations(conn, {}, 30.0) is False
    assert conn.completion_observations.sequence == 0
    assert registry.record_completion_observations(conn, snap5, 31.0) is False
    assert conn.completion_observations.sequence == 0
    # Reconnect also cannot replay seq 5; seq 6 recovers.
    conn2 = registry.register(HOST_ID, cast(Any, _DummyWs()), hello, RESERVED_USER_LOCAL)
    assert registry.record_completion_observations(conn2, snap5, 32.0) is False
    snap6 = _snapshot(sequence=6, rows=[_row(THREAD_A, sequence=6)])
    assert registry.record_completion_observations(conn2, snap6, 33.0) is True
    assert conn2.completion_observations is not None
    assert conn2.completion_observations.sequence == 6


def test_lookup_expiry_and_model_checks() -> None:
    expired = _index(
        _snapshot(rows=[_row(THREAD_A, accepted_at=NOW_INT - COMPLETION_OBSERVATIONS_TTL)])
    )
    assert expired.lookup(
        THREAD_A,
        now=NOW,
        expected_host="ALPHA",
        expected_canonical_model="model-m1",
    ) == (None, "expired_or_future")

    valid = _index(_snapshot(rows=[_row(THREAD_A, canonical_model="rogue-model")]))
    assert valid.lookup(
        THREAD_A,
        now=NOW,
        expected_host="ALPHA",
        expected_canonical_model="model-m1",
    ) == (None, "model_mismatch")
    assert (
        valid.lookup(
            THREAD_A,
            now=NOW,
            expected_host="ALPHA",
            expected_canonical_model="rogue-model",
        )[1]
        is None
    )


def test_native_sdk_boundary_and_real_zero() -> None:
    conv_a = _make_conv("c_a", THREAD_A, harness="codex-native")
    conv_b = _make_conv("c_b", THREAD_B, harness="codex-native")
    conv_sdk = _make_conv("c_sdk", THREAD_A, harness="codex")
    svc = AgentQuotaService(
        conversation_store=cast(Any, _MemConvs({"c_a": conv_a, "c_b": conv_b, "c_sdk": conv_sdk})),
        permission_store=None,
        preferences_store=cast(Any, _MemPrefs()),
        host_registry=None,
        host_store=None,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "pool-alpha",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "display_name": "Internal Alpha Label",
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 600,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "label": "5h",
                        "percent_used": 0,
                        "window_minutes": 300,
                        "resets_at": NOW_INT + 3600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "pool-beta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "display_name": "Internal Beta Label",
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 600,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "label": "5h",
                        "percent_used": 42,
                        "window_minutes": 300,
                        "resets_at": NOW_INT + 3600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    obs = _index(
        _snapshot(
            rows=[
                _row(
                    THREAD_B,
                    provider_id="beta",
                    pool_id="pool-beta",
                    identity_generation=IDGEN_KR,
                    attempt_order=2,
                    request_order=2,
                ),
                _row(
                    THREAD_A,
                    provider_id="alpha",
                    pool_id="pool-alpha",
                    identity_generation=IDGEN_TR,
                    attempt_order=1,
                    request_order=1,
                ),
            ]
        )
    )
    res_a = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv_a,
        model="cxrouter/model-m1",
        completion_observations=obs,
        expected_host="ALPHA",
        now=NOW,
    )
    res_b = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv_b,
        model="cxrouter/model-m1",
        completion_observations=obs,
        expected_host="ALPHA",
        now=NOW,
    )
    res_sdk = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv_sdk,
        model="cxrouter/model-m1",
        completion_observations=obs,
        expected_host="ALPHA",
        now=NOW,
    )
    assert res_a["session_provider"] == "alpha"
    assert res_a["pool"] == "pool-alpha"
    assert res_a["provider_usage_limits"]["scope"] == "alpha"
    assert res_a["provider_usage_limits"]["windows"][0]["used_percent"] == 0.0
    assert res_b["session_provider"] == "beta"
    assert res_b["provider_usage_limits"]["windows"][0]["used_percent"] == 42.0
    assert res_sdk == {
        "rate_limits": None,
        "provider_usage_limits": None,
        "pool": None,
        "session_provider": None,
    }


def test_single_primary_and_group_host_pick_strictness() -> None:
    conv = _make_conv("c_a", THREAD_A, harness="codex-native")
    svc = AgentQuotaService(
        conversation_store=cast(Any, _MemConvs({"c_a": conv})),
        permission_store=None,
        preferences_store=cast(Any, _MemPrefs({"alpha": "group-alpha"})),
        host_registry=None,
        host_store=None,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "group-alpha",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 600,
                "account_group": {
                    "hosts": [HOST_ID, OTHER_HOST_ID],
                    "pick": "member-1",
                    "host_picks": {OTHER_HOST_ID: "member-1"},
                    "members": [
                        {
                            "inline_id": "member-1",
                            "label": "M1",
                            "windows": [
                                {
                                    "id": "5h",
                                    "kind": "session",
                                    "label": "5h",
                                    "percent_used": 17,
                                    "window_minutes": 300,
                                    "resets_at": NOW_INT + 3600,
                                }
                            ],
                        }
                    ],
                },
            }
        ),
        now=NOW,
    )
    single_obs = _index(
        _snapshot(
            primary_count=1,
            rows=[_row(THREAD_A, provider_id="alpha", pool_id="group-alpha")],
        )
    )
    res = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv,
        model="cxrouter/model-m1",
        completion_observations=single_obs,
        expected_host="ALPHA",
        now=NOW,
    )
    assert res["session_provider"] is None
    assert res["provider_usage_limits"] is None
    assert res["pool"] is None


def test_enrolled_host_offline_and_subsecond_deadline() -> None:
    registry = HostRegistry()
    # Never-enrolled host stays None when offline (legacy path untouched).
    assert registry.completion_observations_for(HOST_ID, RESERVED_USER_LOCAL) is None

    cap_hello = HostHelloFrame(
        version="1.0.0",
        frame_protocol_version=1,
        name="host-alpha",
        capabilities=[CAP_CODEX_COMPLETION_OBSERVATIONS],
    )
    bare_hello = HostHelloFrame(
        version="1.0.0",
        frame_protocol_version=1,
        name="host-alpha",
        capabilities=[],
    )
    # Capability-only enroll (before sequence >= 1) survives reconnect and disconnect.
    conn = registry.register(HOST_ID, cast(Any, _DummyWs()), cap_hello, RESERVED_USER_LOCAL)
    registry.deregister(HOST_ID, conn=conn)
    offline_idx = registry.completion_observations_for(HOST_ID, RESERVED_USER_LOCAL)
    assert offline_idx is not None
    assert offline_idx.sequence == 0
    conn2 = registry.register(HOST_ID, cast(Any, _DummyWs()), bare_hello, RESERVED_USER_LOCAL)
    assert conn2.completion_observations is not None
    assert conn2.completion_observations.sequence == 0

    # Mid-connection sentinel ({}) also enrolls the host across disconnect.
    conn3 = registry.register(
        OTHER_HOST_ID, cast(Any, _DummyWs()), bare_hello, RESERVED_USER_LOCAL
    )
    assert registry.record_completion_observations(conn3, {}, 10.0) is False
    registry.deregister(OTHER_HOST_ID, conn=conn3)
    other_offline = registry.completion_observations_for(OTHER_HOST_ID, RESERVED_USER_LOCAL)
    assert other_offline is not None
    assert other_offline.sequence == 0

    # Sub-second remaining deadlines must not truncate below now.
    conv = _make_conv("c_sub", THREAD_A, harness="codex-native")
    svc = AgentQuotaService(
        conversation_store=cast(Any, _MemConvs({"c_sub": conv})),
        permission_store=None,
        preferences_store=cast(Any, _MemPrefs()),
        host_registry=None,
        host_store=None,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "pool-alpha",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW + 0.5,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "label": "5h",
                        "percent_used": 12,
                        "window_minutes": 300,
                        "resets_at": NOW + 0.5,
                    }
                ],
            }
        ),
        now=NOW,
    )
    obs = _index(_snapshot(rows=[_row(THREAD_A, provider_id="alpha", pool_id="pool-alpha")]))
    res = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv,
        model="cxrouter/model-m1",
        completion_observations=obs,
        expected_host="ALPHA",
        now=NOW,
    )
    win = res["provider_usage_limits"]["windows"][0]
    assert win["fresh_until"] == NOW + 0.5
    assert win["resets_at"] == NOW + 0.5


def test_group_chain_caps_leaf_fresh_until() -> None:
    conv = _make_conv("c_grp", THREAD_A, harness="codex-native")
    svc = AgentQuotaService(
        conversation_store=cast(Any, _MemConvs({"c_grp": conv})),
        permission_store=None,
        preferences_store=cast(Any, _MemPrefs({"alpha": "group-outer"})),
        host_registry=None,
        host_store=None,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "leaf-long",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 600,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "label": "5h",
                        "percent_used": 11,
                        "window_minutes": 300,
                        "resets_at": NOW_INT + 3600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "group-inner",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 25,
                "account_group": {
                    "hosts": [HOST_ID],
                    "pick": "leaf-long",
                    "host_picks": {HOST_ID: "leaf-long"},
                    "members": [{"account_id": "leaf-long", "label": "Leaf"}],
                },
            }
        ),
        now=NOW,
    )
    svc.report_account(
        RESERVED_USER_LOCAL,
        "group-outer",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "product": "codex",
                "host_id": HOST_ID,
                "observed_at": NOW_INT - 20,
                "fresh_until": NOW_INT + 10,
                "account_group": {
                    "hosts": [HOST_ID],
                    "pick": "group-inner",
                    "host_picks": {HOST_ID: "group-inner"},
                    "members": [{"account_id": "group-inner", "label": "Inner"}],
                },
            }
        ),
        now=NOW,
    )
    obs = _index(_snapshot(rows=[_row(THREAD_A, provider_id="alpha", pool_id="group-outer")]))
    res = svc.codex_rate_limits_for_session(
        owner_id=RESERVED_USER_LOCAL,
        host_id=HOST_ID,
        conversation=conv,
        model="cxrouter/model-m1",
        completion_observations=obs,
        expected_host="ALPHA",
        now=NOW,
    )
    assert res["provider_usage_limits"]["windows"][0]["fresh_until"] == NOW_INT + 10
