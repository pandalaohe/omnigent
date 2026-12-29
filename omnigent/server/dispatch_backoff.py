"""Bounded exponential backoff with jitter for dispatch retries."""

from __future__ import annotations

import math
import random
from typing import Literal


def backoff_with_jitter(
    attempt: int,
    *,
    base_s: float = 5.0,
    cap_s: float = 300.0,
    mode: Literal["full", "equal"] = "full",
    rng: random.Random | None = None,
) -> float:
    """Return a finite, non-negative jittered retry delay in seconds.

    :param attempt: 1-based retry attempt count (values below 1 are clamped to 1).
    :param base_s: Base delay for the first retry.
    :param cap_s: Upper bound for the delay ceiling.
    :param mode: ``"full"`` samples ``[0, ceiling]``; ``"equal"`` samples
        ``[ceiling / 2, ceiling]``.
    :param rng: Optional random generator for deterministic tests.
    """
    if not math.isfinite(base_s) or base_s < 0:
        raise ValueError("base_s must be a finite non-negative number")
    if not math.isfinite(cap_s) or cap_s < 0:
        raise ValueError("cap_s must be a finite non-negative number")
    clamped_attempt = max(1, int(attempt))
    exponent = min(clamped_attempt - 1, 20)
    ceiling = min(cap_s, base_s * (2.0**exponent))
    if ceiling == 0.0:
        return 0.0
    sample = rng.uniform if rng is not None else random.uniform
    if mode == "equal":
        half = ceiling / 2.0
        return half + sample(0.0, half)
    return sample(0.0, ceiling)
