"""Real database proof of check ordering and the dispatch admission fence."""

from __future__ import annotations

import datetime as dt
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_READ
from omnigent.server.check_handback_models import Arrangement, CheckObservation, stable_id
from omnigent.stores.check_handback_store import CheckHandbackStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


@pytest.fixture
def checks(db_uri: str) -> tuple[CheckHandbackStore, str]:
    project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project, "Checks", None)
    return CheckHandbackStore(db_uri), project


def _receipt(sequence: int, **changes: object) -> CheckObservation:
    return CheckObservation.model_validate(
        {
            "original_session_id": "a" * 32,
            "check_key": "test",
            "attempt": "1",
            "sequence": sequence,
            "revision": "e" * 40,
            "outcome": "failed",
            "title": "Test",
            **changes,
        }
    )


def _observe(store: CheckHandbackStore, project: str, observation: CheckObservation, now: int):
    return store.observe(
        project, None, "ci", stable_id("source"), stable_id("checkout"), observation, now
    )


def test_latest_sequence_and_green_rerun_win(checks: tuple[CheckHandbackStore, str]) -> None:
    store, project = checks
    case = _observe(store, project, _receipt(10), 100)
    assert case is not None and case["status"] == "pending"
    assert _observe(store, project, _receipt(10), 112) == case
    assert store.due_deliveries(175) == []
    _observe(store, project, _receipt(12), 117)
    assert _observe(store, project, _receipt(11, attempt="stale"), 118) is None
    _observe(store, project, _receipt(14, attempt="retry", outcome="passed"), 120)
    assert _observe(store, project, _receipt(13), 124) is None
    assert [item["status"] for item in store.inbox(project, None)["checks"]] == ["superseded"]


def test_rearrangement_revokes_an_unadmitted_claim(checks: tuple[CheckHandbackStore, str]) -> None:
    store, project = checks
    case = _observe(store, project, _receipt(1), 100)
    assert case is not None
    route = Arrangement(mode="now", target="original")
    scheduled = store.arrange(project, None, case["id"], case["version"], route, False, 101)
    ((_, _, _, key),) = store.due_deliveries(101)
    claim = store.claim(project, None, key, 101)
    assert claim is not None
    store.arrange(project, None, case["id"], scheduled["version"], None, False, 102)
    assert not store.admit(claim, 102)
    store.finish(claim, "held", "changed", None, 102)
    assert store.inbox(project, None)["checks"][0]["status"] == "pending"
    with pytest.raises(OmnigentError, match="changed"):
        store.arrange(project, None, case["id"], scheduled["version"], route, False, 102)


def test_daily_group_claims_once_and_leaves_overflow(
    checks: tuple[CheckHandbackStore, str],
) -> None:
    store, project = checks
    start = int(dt.datetime(2026, 1, 3, 8, tzinfo=dt.UTC).timestamp())
    route = Arrangement(mode="daily", target="new_session", local_time="09:00", timezone="UTC")
    store.set_default(project, None, "ci", route)
    for index in range(7):
        _observe(store, project, _receipt(1, check_key=f"job-{index}"), start + index)
    due = start + 3600
    assert store.due_deliveries(due - 1) == []
    ((_, _, _, key),) = store.due_deliveries(due)
    with ThreadPoolExecutor(max_workers=2) as threads:
        claims = list(threads.map(lambda _: store.claim(project, None, key, due), range(2)))
    (claim,) = [claim for claim in claims if claim is not None]
    assert len(claim.checks) == 5
    ids = [row["id"] for row in claim.checks]
    assert ids == sorted(ids)
    assert store.admit(claim, due)
    assert not store.admit(claim, due)
    recovered = store.claim(project, None, key, due + 121)
    assert recovered is not None and recovered.recovering and recovered.id == claim.id
    assert [row["id"] for row in recovered.checks] == ids
    assert not store.admit(claim, due + 121)
    store.finish(recovered, "delivered", None, "f" * 32, due + 122)
    rows = store.inbox(project, None)["checks"]
    assert len([row for row in rows if row["status"] == "delivered"]) == 5
    assert {row["due_at"] for row in rows if row["status"] == "scheduled"} == {due + 86400}


def test_cold_consent_is_exact_and_never_a_default(checks: tuple[CheckHandbackStore, str]) -> None:
    store, project = checks
    case = _observe(store, project, _receipt(1), 100)
    assert case is not None
    store.arrange(
        project,
        None,
        case["id"],
        case["version"],
        Arrangement(mode="now", target="original"),
        True,
        101,
    )
    ((_, _, _, key),) = store.due_deliveries(101)
    claim = store.claim(project, None, key, 101)
    assert claim is not None and claim.checks[0]["allow_cold"] is False
    store.finish(claim, "held", "cold_original", None, 101)
    held = store.inbox(project, None)["checks"][0]
    wake = store.arrange(project, None, held["id"], held["version"], None, False, 102, wake=True)
    assert wake["allow_cold"] is True
    with pytest.raises(OmnigentError, match="changed"):
        store.arrange(project, None, held["id"], held["version"], None, False, 102, wake=True)
    subsequent = _observe(store, project, _receipt(1, check_key="another"), 103)
    assert (
        subsequent is not None
        and subsequent["status"] == "scheduled"
        and not subsequent["allow_cold"]
    )


def test_share_committed_after_preflight_blocks_final_admission(db_uri: str) -> None:
    project_id, owner = uuid.uuid4().hex, "owner@example.test"
    projects = SqlAlchemyProjectStore(db_uri)
    projects.create(project_id, "Checks", owner)
    project = projects.get(project_id, user_id=owner)
    assert project is not None
    shares = SqlProjectShareProvider(db_uri)
    store = CheckHandbackStore(db_uri)
    case = store.observe(
        project_id, owner, "ci", stable_id("source"), stable_id("checkout"), _receipt(1), 100
    )
    assert case is not None
    store.arrange(
        project_id,
        owner,
        case["id"],
        case["version"],
        Arrangement(mode="now", target="original"),
        False,
        101,
    )
    ((_, _, _, key),) = store.due_deliveries(101)
    claim = store.claim(project_id, owner, key, 101)
    assert claim is not None
    assert not shares.grants(project, after=None, limit=1).items
    shares.grant(project, "reader@example.test", LEVEL_READ, actor=owner)
    assert not store.admit(claim, 103)


def test_admitted_snapshot_and_receipt_survive_new_observations(
    checks: tuple[CheckHandbackStore, str],
) -> None:
    store, project = checks
    case = _observe(store, project, _receipt(1), 100)
    assert case is not None
    store.arrange(
        project,
        None,
        case["id"],
        case["version"],
        Arrangement(mode="now", target="original"),
        False,
        101,
    )
    ((_, _, _, key),) = store.due_deliveries(101)
    claim = store.claim(project, None, key, 101)
    assert claim is not None and store.admit(claim, 101)
    _observe(store, project, _receipt(2, outcome="timed_out", title="Later evidence"), 102)
    recovery = store.claim(project, None, key, 222)
    assert recovery is not None and recovery.recovering and recovery.checks == claim.checks
    store.finish(recovery, "delivered", None, "f" * 32, 223)
    _observe(store, project, _receipt(3, outcome="passed"), 224)
    for index in range(31):
        _observe(store, project, _receipt(1, check_key=f"green-{index}", outcome="passed"), 225)
    (receipt,) = store.inbox(project, None)["checks"]
    assert (receipt["status"], receipt["target_session_id"]) == ("delivered", "f" * 32)


@pytest.mark.parametrize(
    ("observation", "state"),
    [
        (_receipt(2, outcome="passed"), "resolved"),
        (_receipt(2, attempt="rerun", outcome="running"), "superseded"),
    ],
)
def test_busy_after_admission_preserves_a_concurrent_source_settlement(
    checks: tuple[CheckHandbackStore, str], observation: CheckObservation, state: str
) -> None:
    store, project = checks
    case = _observe(store, project, _receipt(1), 100)
    assert case is not None
    store.arrange(
        project,
        None,
        case["id"],
        case["version"],
        Arrangement(mode="now", target="original"),
        False,
        101,
    )
    ((_, _, _, key),) = store.due_deliveries(101)
    claim = store.claim(project, None, key, 101)
    assert claim is not None and store.admit(claim, 101)
    _observe(store, project, observation, 102)
    store.finish(claim, "retry", "busy", None, 103)
    assert store.claim(project, None, key, 134) is None
    (history,) = store.inbox(project, None)["checks"]
    assert history["status"] == state
