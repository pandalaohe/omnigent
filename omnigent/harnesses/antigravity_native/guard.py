"""Neutral hook stub for Antigravity native sessions after 26PRM-015.

This module exists only so hook entries referencing an absolute path to
``omnigent/harnesses/antigravity_native/guard.py`` written by releases before
26PRM-015 keep receiving an empty ``{}`` response and exit code ``0`` until
:func:`omnigent.harnesses.antigravity_native.bridge.apply_agy_permission_tier`
strips the legacy ``omnigent-guard`` entry from ``hooks.json``.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Drain stdin, emit ``{}``, and exit 0 for legacy hook entries."""
    del argv
    with contextlib.suppress(OSError):
        sys.stdin.read()
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
