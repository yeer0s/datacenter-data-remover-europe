"""Tests for WP06: the legal register and the statutory clock.

``TestClock`` covers the WP06a module ``clock.py``.  The later build step adds
``TestLegal`` for ``legal.py`` and ``data/laws/eu-gdpr.json`` to this file.
"""

from __future__ import annotations

import contextlib
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

from brokerrights import clock, legal

from .helpers import clean_env


class TestClock(unittest.TestCase):
    """WP06a: deadline arithmetic against EDPB examples E03/E04 (tests 1-7)."""

    def test_response_due_keeps_the_same_day_number(self):
        # PLAN.md WP06 test 1; E03 Example 32.
        self.assertEqual(clock.response_due(date(2027, 3, 5)), date(2027, 4, 5))

    def test_response_due_uses_last_day_of_a_shorter_month(self):
        # PLAN.md WP06 test 2; E03 Example 33.
        self.assertEqual(clock.response_due(date(2026, 8, 31)), date(2026, 9, 30))

    def test_response_due_rolls_a_sunday_to_monday(self):
        # PLAN.md WP06 test 3: 28 February 2027 is a Sunday.
        self.assertEqual(clock.response_due(date(2027, 1, 31)), date(2027, 3, 1))

    def test_extended_due_takes_the_later_reading(self):
        # PLAN.md WP06 test 4; L03/E05 and B01.
        self.assertEqual(clock.extended_due(date(2027, 1, 31)), date(2027, 4, 30))

    def test_response_due_crosses_the_year_boundary(self):
        # PLAN.md WP06 test 5.
        self.assertEqual(clock.response_due(date(2026, 12, 5)), date(2027, 1, 5))

    def test_response_due_adds_paused_days_before_the_weekend_roll(self):
        # PLAN.md WP06 test 6.
        self.assertEqual(
            clock.response_due(date(2027, 3, 5), paused_days=10),
            date(2027, 4, 15),
        )

    def test_extension_is_valid_only_within_the_first_month(self):
        # PLAN.md WP06 test 7; L03: "within one month of receipt".
        self.assertFalse(
            clock.extension_valid(date(2027, 3, 5), date(2027, 4, 6))
        )
        self.assertTrue(
            clock.extension_valid(date(2027, 3, 5), date(2027, 4, 5))
        )


# ---------------------------------------------------------------------------
# WP06b: the legal register
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _clean_home():
    """A fresh ``$BR_HOME`` with every Brokerrights variable cleared."""
    with tempfile.TemporaryDirectory() as tmp:
        with clean_env(BR_HOME=str(Path(tmp) / "home")):
            yield


def _plan_lines() -> list[str]:
    """Return PLAN.md's lines from the repo root (or ``.plan/PLAN.md``)."""
    root = Path(__file__).resolve().parents[1]
    for path in (root / "PLAN.md", root / ".plan" / "PLAN.md"):
        if path.is_file():
            return path.read_text(encoding="utf-8").splitlines()
    raise unittest.SkipTest(
        "PLAN.md is not in this checkout (it is not in git); this test needs it "
        "at the repo root or .plan/PLAN.md"
    )


def _plan_present() -> bool:
    """True when the build plan is next to the tests (not in the public repo)."""
    root = Path(__file__).resolve().parents[1]
    return any(p.is_file() for p in (root / "PLAN.md", root / ".plan" / "PLAN.md"))


def _table_cells(line: str) -> list[str]:
    """Split one markdown table row into stripped cells."""
    text = line.strip()
    if not (text.startswith("|") and text.endswith("|")):
        return []
    return [cell.strip() for cell in text[1:-1].split("|")]


def _appendix_a_rows(lines: list[str]) -> dict[str, str]:
    """Map each L/E/C id in Appendix A to its last table cell."""
    rows: dict[str, str] = {}
    in_appendix_a = False
    for line in lines:
        if line.startswith("## Appendix A"):
            in_appendix_a = True
            continue
        if in_appendix_a and line.startswith("## Appendix B"):
            break
        if not in_appendix_a:
            continue
        cells = _table_cells(line)
        if len(cells) < 3:
            continue
        if re.match(r"^[LEC]\d\d$", cells[0]):
            rows[cells[0]] = cells[-1]
    return rows


class TestLegal(unittest.TestCase):
    """WP06b: ``legal.py`` and ``data/laws/eu-gdpr.json`` (tests 8-11)."""

    def test_every_appendix_a_id_is_present_with_a_quote(self):
        # PLAN.md WP06 test 8: 19 L, 18 E and 2 C ids, each with a quote.
        expected = (
            [f"L{n:02d}" for n in range(1, 20)]
            + [f"E{n:02d}" for n in range(1, 19)]
            + ["C01", "C02"]
        )
        with _clean_home():
            provisions = legal.load()["provisions"]
        self.assertEqual([item for item in expected if item not in provisions], [])
        for provision_id in expected:
            self.assertTrue(
                provisions[provision_id]["quote"].strip(),
                f"{provision_id} has an empty quote",
            )

    def test_quote_raises_key_error_for_an_unknown_id(self):
        # PLAN.md WP06 test 9.
        with _clean_home():
            with self.assertRaises(KeyError):
                legal.quote("L99")

    def test_unverified_holds_every_appendix_b_entry(self):
        # PLAN.md WP06 test 10: B01-B20, each with the UNVERIFIED prefix.
        expected = [f"B{n:02d}" for n in range(1, 21)]
        with _clean_home():
            unverified = legal.load()["unverified"]
        self.assertEqual(sorted(unverified), expected)
        for item in expected:
            self.assertTrue(
                unverified[item].startswith("UNVERIFIED - needs primary source"),
                f"{item} does not start with the UNVERIFIED prefix",
            )

    @unittest.skipUnless(_plan_present(), "PLAN.md is not part of the public repository")
    def test_register_is_pinned_to_appendix_a(self):
        # PLAN.md WP06 test 11 (L5): every Appendix A row's last cell is the
        # stored quote, character for character, and no extra id is stored.
        appendix = _appendix_a_rows(_plan_lines())
        self.assertTrue(appendix, "Appendix A rows were not found in PLAN.md")
        with _clean_home():
            provisions = legal.load()["provisions"]
        for provision_id, last_cell in appendix.items():
            self.assertIn(provision_id, provisions)
            self.assertEqual(provisions[provision_id]["quote"], last_cell)
        self.assertEqual(sorted(set(provisions) - set(appendix)), [])


if __name__ == "__main__":
    unittest.main()
