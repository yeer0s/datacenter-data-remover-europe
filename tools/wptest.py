#!/usr/bin/env python3
"""Run a named test module or class and require a minimum number of tests.

``python -m unittest`` exits 0 when no test ran (for example an empty or
mis-named test class).  This guard loads a specific name with
``unittest.defaultTestLoader.loadTestsFromName``, runs it, and exits 1 if any
test fails or errors or if fewer than the expected number of tests ran.

Usage:
    python tools/wptest.py <module or module.Class> <N>
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# When run as a script, sys.path[0] is tools/, not the repository root.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print(
            "usage: python tools/wptest.py <module or module.Class> <N>",
            file=sys.stderr,
        )
        return 2

    name, count_text = args
    try:
        expected = int(count_text)
    except ValueError:
        print(f"wptest: N must be an integer, got {count_text!r}", file=sys.stderr)
        return 2

    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(name)
    except Exception as exc:  # ImportError, AttributeError, ...
        print(f"wptest: cannot load {name}: {exc}", file=sys.stderr)
        return 1

    result = unittest.TextTestRunner(verbosity=2).run(suite)
    ran = result.testsRun

    if result.failures or result.errors:
        return 1
    if ran < expected:
        print(
            f"wptest: expected at least {expected} test(s) from {name}, "
            f"but only {ran} ran",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
