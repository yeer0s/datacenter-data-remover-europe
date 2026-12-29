"""WP22: whole-repo verification tools (run as subprocesses)."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"


def run_tool(name: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / name), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )


class TestLeakcheck(unittest.TestCase):
    def test_repo_clean_and_planted_address_caught(self):
        repo = run_tool("leakcheck.py")
        self.assertEqual(repo.returncode, 0, repo.stdout + repo.stderr)

        # Built at runtime so the repo itself stays clean for leakcheck.
        bad = "someone" + "@" + "mail" + "provider" + ".com"
        with tempfile.TemporaryDirectory() as tmp:
            planted = Path(tmp) / "note.txt"
            planted.write_text(f"first line\ncontact {bad} here\n", encoding="utf-8")
            res = run_tool("leakcheck.py", tmp)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("note.txt:2", res.stdout)
            self.assertNotIn(bad, res.stdout)

            # An allowlisted address in the same folder is not a hit.
            planted.write_text("contact person@example.org\n", encoding="utf-8")
            self.assertEqual(run_tool("leakcheck.py", tmp).returncode, 0)

            # A forbidden-list string is a hit, even on an allowed domain.
            forbidden = Path(tmp) / "forbidden.txt"
            forbidden.write_text("Pessoa Exemplo\n", encoding="utf-8")
            planted.write_text("Name: Pessoa Exemplo\n", encoding="utf-8")
            res = run_tool("leakcheck.py", "--forbidden", str(forbidden),
                           str(planted))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)


class TestSkillLint(unittest.TestCase):
    def test_repo_passes_and_broken_skill_copies_fail(self):
        res = run_tool("skill_lint.py")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("- `db check`\n", text)
        self.assertIn("- `brokers import`\n", text)
        with tempfile.TemporaryDirectory() as tmp:
            # E2: a registered command missing from every list.
            missing = Path(tmp) / "missing.md"
            missing.write_text(text.replace("- `db check`\n", "", 1), encoding="utf-8")
            res = run_tool("skill_lint.py", "--skill", str(missing))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("db check", res.stdout)

            # E2: a command in two lists.
            twice = Path(tmp) / "twice.md"
            twice.write_text(
                text.replace("- `auto` (dry run only", "- `brokers import`\n- `auto` (dry run only", 1),
                encoding="utf-8")
            res = run_tool("skill_lint.py", "--skill", str(twice))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("brokers import", res.stdout)

    def test_legal_register_is_generated_and_checked(self):
        real = ROOT / "reference" / "LEGAL.md"
        original = real.read_bytes()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        legal = Path(tmp.name) / "LEGAL.md"
        legal.write_bytes(original)
        head = original.decode("utf-8").split("\n")[:15]
        self.assertTrue(any(line.startswith("## Contents") for line in head))
        self.assertIn("UNVERIFIED - needs primary source", original.decode("utf-8"))

        legal.write_bytes(original + b"hand edit\n")
        res = run_tool("skill_lint.py", "--legal", str(legal))
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("LEGAL.md", res.stdout)

        self.assertEqual(
            run_tool("skill_lint.py", "--legal", str(legal), "--write-legal").returncode, 0)
        self.assertEqual(legal.read_bytes(), original)
        self.assertEqual(run_tool("skill_lint.py", "--legal", str(legal)).returncode, 0)
        self.assertEqual(real.read_bytes(), original)


class TestE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_result = run_tool("e2e_dryrun.py")

    def test_dry_run_exits_zero(self):
        res = self.run_result
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("FAIL", res.stdout)

    def test_dry_run_covers_every_day_of_the_scenario(self):
        out = self.run_result.stdout
        for needle in (
            "auto --send under BR_AGENT=1 exits 30",
            "day 1: 4 messages at the fake server",
            "day 2: id_wall_reply to de-adr",
            # R44b: the ID demand paused de-adr's date, so under the owner's ruling a person confirms it before the reminder
            "day 2b: the person confirms the date shown (tasks done --outcome confirmed)",
            "day 3: reminder to uk-search",
            "day 4: 2 complaint packs under complaints/",
            "re-run: no new message",
            "stopped: auto exits 20",
            "receipts verify ok",
            "leakcheck over reports/ is clean",
        ):
            self.assertIn("PASS  " + needle, out)

    def test_dry_run_summary_counts_every_check_as_passed(self):
        match = re.search(r"^(\d+) of (\d+) checks passed$", self.run_result.stdout, re.M)
        self.assertIsNotNone(match, self.run_result.stdout)
        passed, total = int(match.group(1)), int(match.group(2))
        self.assertEqual(passed, total)
        self.assertGreaterEqual(total, 30)  # a run that skipped the scenario would be short
        self.assertNotIn("Pessoa Exemplo", self.run_result.stdout)


if __name__ == "__main__":
    unittest.main()
