"""Behaviour tests for two FIX27 items: the adchoices receipt is not counted in the
report, and the Windows NUL device is not a terminal."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from brokerrights import db, receipts, report, safety

from . import helpers


class TestReportDoesNotCountAdchoices(unittest.TestCase):
    def test_adchoices_receipt_is_not_counted_but_stays_in_the_chain(self):
        with helpers.clean_env():
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["BR_HOME"] = str(Path(tmp) / "home")
                conn = db.connect()
                db.migrate(conn)
                before = report._receipts_block(conn)
                receipts.store(conn, "adchoices_optout", b"x", {"mode": "guided"})
                after = report._receipts_block(conn)
                self.assertEqual(after["rows"], before["rows"])
                self.assertEqual(after["chain_rows"], before["chain_rows"] + 1)
                self.assertNotEqual(after["head"], before["head"])
                conn.close()


@unittest.skipUnless(os.name == "nt", "the NUL device exists as a terminal-looking handle on Windows only")
class TestNulIsNotATerminal(unittest.TestCase):
    def test_nul_stdin_and_stdout_are_not_a_person(self):
        with open(os.devnull, "r") as stdin, open(os.devnull, "w") as stdout:
            with helpers.clean_env():
                self.assertFalse(safety.person_possible(stdin=stdin, stdout=stdout))


if __name__ == "__main__":
    unittest.main()
