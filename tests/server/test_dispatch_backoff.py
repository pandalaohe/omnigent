"""Unit tests for bounded exponential backoff with jitter."""

from __future__ import annotations

import math
import random

import pytest

from omnigent.server.dispatch_backoff import backoff_with_jitter


def test_backoff_bounds_and_cap_monotonicity() -> None:
    rng = random.Random(42)
    for attempt in range(1, 30):
        expected_cap = min(300.0, 5.0 * (2.0 ** min(attempt - 1, 20)))
        full = backoff_with_jitter(attempt, base_s=5.0, cap_s=300.0, mode="full", rng=rng)
        equal = backoff_with_jitter(attempt, base_s=5.0, cap_s=300.0, mode="equal", rng=rng)
        assert math.isfinite(full) and 0.0 <= full <= expected_cap
        assert math.isfinite(equal) and (expected_cap / 2.0) <= equal <= expected_cap


def test_backoff_clamps_non_positive_attempts_and_zero_base() -> None:
    rng = random.Random(7)
    val = backoff_with_jitter(0, base_s=10.0, cap_s=60.0, mode="equal", rng=rng)
    assert 5.0 <= val <= 10.0
    assert backoff_with_jitter(5, base_s=0.0, cap_s=60.0, mode="full", rng=rng) == 0.0


def test_backoff_rejects_invalid_bounds() -> None:
    with pytest.raises(ValueError, match="base_s"):
        backoff_with_jitter(1, base_s=-1.0)
    with pytest.raises(ValueError, match="cap_s"):
        backoff_with_jitter(1, cap_s=math.inf)
