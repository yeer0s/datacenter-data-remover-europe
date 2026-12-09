"""Tests for the ``scheduler-setup`` command (FIX28).

Every test uses a temporary ``BR_HOME``; nothing is registered, nothing
touches the network, and no mailbox is involved.
"""

from __future__ import annotations

import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from brokerrights import cli, errors, scheduler, util
from tests.helpers import clean_env

PHRASE = "INSTALL SCHEDULER"


class _TtyIn(io.StringIO):
    def isatty(self) -> bool:
        return True


class _TtyOut(io.StringIO):
    def isatty(self) -> bool:
        return True


def _run(argv, typed: str | None = None, *, tty: bool = True):
    """Run ``cli.main`` in-process; return ``(exit_code, stdout, stderr)``."""
    out = _TtyOut() if tty else io.StringIO()
    err = io.StringIO()
    stdin = _TtyIn(typed or "") if tty else io.StringIO(typed or "")
    saved = sys.stdin, sys.stdout, sys.stderr
    sys.stdin, sys.stdout, sys.stderr = stdin, out, err
    try:
        code = cli.main(argv)
    finally:
        sys.stdin, sys.stdout, sys.stderr = saved
    return code, out.getvalue(), err.getvalue()


class SchedulerSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        stack = contextlib.ExitStack()
        stack.enter_context(clean_env(BR_HOME=str(self.home)))
        self.addCleanup(stack.close)
        self.token_file = self.home / scheduler.TOKEN_NAME
        self.hash_file = self.home / scheduler.HASH_NAME

    def _files(self) -> list[str]:
        # The CLI's own log folder is not a scheduler file.
        return sorted(p.name for p in self.home.iterdir() if p.name != "reports")

    def test_agent_mode_refuses_and_writes_nothing(self):
        os.environ["BR_AGENT"] = "1"
        code, out, err = _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(code, errors.NOT_READY)
        self.assertEqual(out, "")
        self.assertNotIn("BR_SCHEDULER_TOKEN_FILE", out + err)
        self.assertNotIn(str(self.home), out + err)
        self.assertEqual(self._files(), [])

    def test_no_terminal_refuses_and_writes_nothing(self):
        code, out, err = _run(["scheduler-setup", "--json"], PHRASE + "\n", tty=False)
        self.assertEqual(code, errors.NOT_READY)
        self.assertNotIn("BR_SCHEDULER_TOKEN_FILE", out + err)
        self.assertEqual(self._files(), [])

    def test_right_phrase_writes_token_and_hash(self):
        code, out, _ = _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(code, errors.OK)
        token = self.token_file.read_text(encoding="ascii")
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(self.hash_file.read_text(encoding="ascii").strip(),
                         util.sha256_hex(token.encode("ascii")))
        self.assertIn("does not register anything", out)

    def test_wrong_phrase_writes_nothing(self):
        code, _, _ = _run(["scheduler-setup"], "install scheduler\n")
        self.assertEqual(code, errors.NOT_READY)
        self.assertEqual(self._files(), [])

    def test_second_run_replaces_token_and_hash(self):
        _run(["scheduler-setup"], PHRASE + "\n")
        first = self.token_file.read_text(encoding="ascii")
        first_hash = self.hash_file.read_text(encoding="ascii")
        code, _, _ = _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(code, errors.OK)
        second = self.token_file.read_text(encoding="ascii")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first_hash, self.hash_file.read_text(encoding="ascii"))
        self.assertEqual(self.hash_file.read_text(encoding="ascii").strip(),
                         util.sha256_hex(second.encode("ascii")))

    @unittest.skipIf(os.name == "nt", "Windows does not enforce the file mode")
    def test_token_file_mode_is_0600(self):
        _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.token_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.hash_file).st_mode), 0o600)

    def test_printed_line_has_the_path_but_never_the_token(self):
        code, out, err = _run(["scheduler-setup"], PHRASE + "\n")
        token = self.token_file.read_text(encoding="ascii")
        self.assertEqual(code, errors.OK)
        self.assertIn(f"BR_SCHEDULER_TOKEN_FILE={self.token_file}", out)
        self.assertNotIn(token, out + err)
        self.assertNotIn(util.sha256_hex(token.encode("ascii")), out + err)

    def test_json_output_has_neither_token_nor_path(self):
        code, out, err = _run(["scheduler-setup", "--json"], PHRASE + "\n")
        token = self.token_file.read_text(encoding="ascii")
        self.assertEqual(code, errors.OK)
        self.assertNotIn(token, out)
        self.assertNotIn(scheduler.TOKEN_NAME, out)
        self.assertNotIn(token, err)

    def test_agent_visible_output_never_shows_token_or_path(self):
        _run(["scheduler-setup"], PHRASE + "\n")
        token = self.token_file.read_text(encoding="ascii")
        os.environ["BR_AGENT"] = "1"
        for argv in (["status"], ["status", "--json"], ["version"],
                     ["scheduler-setup"], ["scheduler-setup", "--json"]):
            _, out, err = _run(argv, "", tty=False)
            text = out + err
            self.assertNotIn(token, text, argv)
            self.assertNotIn(scheduler.TOKEN_NAME, text, argv)
            self.assertNotIn("BR_SCHEDULER_TOKEN_FILE", text, argv)

    def test_command_is_listed_as_human_only(self):
        skill = Path(cli.__file__).resolve().parent.parent / "SKILL.md"
        body = skill.read_text(encoding="utf-8")
        self.assertIn("- `scheduler-setup`", body)
        never = body.split("## Never", 1)[1].split("\n## ", 1)[0]
        for word in ("scheduler-setup", "scheduler.token", "BR_SCHEDULER_TOKEN_FILE"):
            self.assertIn(word, never)


if __name__ == "__main__":
    unittest.main()
