"""Tests for the ``scheduler-setup`` command (FIX28).

Every test uses a temporary ``BR_HOME``; nothing is registered, nothing
touches the network, and no mailbox is involved.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from brokerrights import (
    cli, config, db, errors, health, mailer, paths, receipts, report, safety, scheduler, util,
)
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
        self.assertEqual(scheduler.latest_setup()["token_sha256"],
                         util.sha256_hex(token.encode("ascii")))
        self.assertIn("does not register anything", out)

    def test_wrong_phrase_writes_nothing(self):
        code, _, _ = _run(["scheduler-setup"], "install scheduler\n")
        self.assertEqual(code, errors.NOT_READY)
        self.assertEqual(self._files(), [])

    def test_second_run_replaces_token_and_hash(self):
        _run(["scheduler-setup"], PHRASE + "\n")
        first = self.token_file.read_text(encoding="ascii")
        first_hash = scheduler.latest_setup()["token_sha256"]
        code, _, _ = _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(code, errors.OK)
        second = self.token_file.read_text(encoding="ascii")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first_hash, scheduler.latest_setup()["token_sha256"])
        self.assertEqual(scheduler.latest_setup()["token_sha256"],
                         util.sha256_hex(second.encode("ascii")))

    @unittest.skipIf(os.name == "nt", "Windows does not enforce the file mode")
    def test_token_file_mode_is_0600(self):
        _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.token_file).st_mode), 0o600)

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

    def test_skill_and_task_lines_both_carry_the_token_file(self):
        skill = Path(cli.__file__).resolve().parent.parent / "SKILL.md"
        body = skill.read_text(encoding="utf-8")
        lines = [ln for ln in body.splitlines()
                 if "python -m brokerrights auto --send" in ln]
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            self.assertIn("BR_SCHEDULER_TOKEN_FILE", line)
        made = [ln for ln in scheduler.task_lines(self.token_file)
                if "python -m brokerrights auto --send" in ln]
        self.assertEqual(len(made), 2, made)
        for line in made:
            self.assertIn("BR_SCHEDULER_TOKEN_FILE", line)


class SchedulerProofReceiptTests(unittest.TestCase):
    """FIX35: the proof is the latest ``scheduler_setup`` receipt, not a plain file."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        stack = contextlib.ExitStack()
        stack.enter_context(clean_env(BR_HOME=str(self.home)))
        stack.enter_context(mock.patch.object(safety, "person_possible", return_value=False))
        self.addCleanup(stack.close)
        self.token_file = self.home / scheduler.TOKEN_NAME

    def _setup(self) -> str:
        with mock.patch.object(safety, "person_possible", return_value=True):
            code, _, _ = _run(["scheduler-setup"], PHRASE + "\n")
        self.assertEqual(code, errors.OK)
        return self.token_file.read_text(encoding="ascii")

    def _proof(self, token_file) -> str:
        with mock.patch.dict(os.environ, {"BR_SCHEDULER_TOKEN_FILE": str(token_file)}):
            return scheduler.send_proof()

    def test_forged_token_and_hash_without_a_receipt_is_none(self):
        self.token_file.write_bytes(b"forged-token")
        (self.home / "scheduler.token.sha256").write_text(
            util.sha256_hex(b"forged-token") + "\n", encoding="ascii")
        self.assertEqual(self._proof(self.token_file), "none")
        conn = db.connect()
        try:
            db.migrate(conn)
        finally:
            conn.close()
        self.assertEqual(self._proof(self.token_file), "none")
        self.assertEqual(scheduler.setup_text(), "scheduler proof never set up")

    def test_forged_token_after_a_real_setup_is_none(self):
        self._setup()
        forged = self.home / "other.token"
        forged.write_bytes(b"forged-token")
        (self.home / "scheduler.token.sha256").write_text(
            util.sha256_hex(b"forged-token") + "\n", encoding="ascii")
        self.assertEqual(self._proof(forged), "none")

    def test_token_from_the_latest_setup_is_scheduler_and_the_old_one_is_none(self):
        first = self._setup()
        kept = self.home / "old.token"
        kept.write_text(first, encoding="ascii")
        self.assertEqual(self._proof(self.token_file), "scheduler")
        second = self._setup()
        self.assertNotEqual(first, second)
        self.assertEqual(self._proof(self.token_file), "scheduler")
        self.assertEqual(self._proof(kept), "none")

    def test_status_and_report_show_the_setup_date(self):
        _, out, _ = _run(["status"], "", tty=False)
        self.assertIn("scheduler proof never set up", out)
        self._setup()
        _, out, _ = _run(["status", "--json"], "", tty=False)
        today = util.today_local().isoformat()
        self.assertIn(f"scheduler proof set up on {today}", out)

        class Ctx:
            pass

        conn = db.connect()
        try:
            ctx = Ctx()
            ctx.conn = conn
            data = report.snapshot(ctx)
        finally:
            conn.close()
        self.assertEqual(data["scheduler_setup"], f"scheduler proof set up on {today}")
        self.assertIn(f"scheduler proof set up on {today}", report._text(data))

    def test_receipt_failure_leaves_the_old_pair_and_no_staging_file(self):
        old = self._setup()
        conn = db.connect()
        try:
            with mock.patch.object(receipts, "store", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    scheduler.install_token(conn, "brand-new-token")
        finally:
            conn.close()
        self.assertEqual(self.token_file.read_text(encoding="ascii"), old)
        self.assertEqual(self._proof(self.token_file), "scheduler")
        self.assertFalse((self.home / scheduler.STAGING_NAME).exists())

    def test_first_setup_receipt_failure_leaves_nothing(self):
        conn = db.connect()
        try:
            db.migrate(conn)
            with mock.patch.object(receipts, "store", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    scheduler.install_token(conn, "brand-new-token")
        finally:
            conn.close()
        self.assertFalse(self.token_file.exists())
        self.assertFalse((self.home / scheduler.STAGING_NAME).exists())
        self.assertIsNone(scheduler.latest_setup())

    def test_rename_failure_restores_the_old_pair(self):
        self._setup()
        before = self.token_file.read_bytes()
        conn = db.connect()
        try:
            with mock.patch.object(scheduler.os, "replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    scheduler.install_token(conn, "brand-new-token")
        finally:
            conn.close()
        self.assertEqual(self.token_file.read_bytes(), before)
        self.assertEqual(self._proof(self.token_file), "scheduler")
        self.assertFalse((self.home / scheduler.STAGING_NAME).exists())

    def test_short_task_lines_carry_home_and_token_file_on_one_line(self):
        with mock.patch.object(paths, "home", return_value=Path("/h")):
            lines = scheduler.task_lines(Path("/h/scheduler.token"))
        self.assertIn("BR_HOME=", lines[1])
        self.assertIn("BR_SCHEDULER_TOKEN_FILE=", lines[1])
        schtasks = [ln for ln in lines if "schtasks" in ln]
        self.assertEqual(len(schtasks), 1)
        self.assertIn("BR_HOME=", schtasks[0])
        self.assertIn("BR_SCHEDULER_TOKEN_FILE=", schtasks[0])
        self.assertNotIn(".cmd", "\n".join(lines))

    def test_long_paths_print_a_wrapper_script_under_the_261_limit(self):
        long_home = Path("C:/" + "very-long-folder-name/" * 8 + "home")
        with mock.patch.object(paths, "home", return_value=long_home):
            lines = scheduler.task_lines(long_home / "scheduler.token")
        text = "\n".join(lines)
        self.assertIn("brokerrights-auto.cmd", text)
        self.assertIn("@echo off", text)
        self.assertIn(f"set BR_HOME={long_home}", text)
        self.assertIn("set BR_SCHEDULER_TOKEN_FILE=", text)
        task = [ln for ln in lines if "schtasks" in ln][0]
        value = task.split('/TR "', 1)[1].rstrip('"')
        self.assertLessEqual(len(value), scheduler.SCHTASKS_TR_LIMIT)

    def test_a_refused_scheduled_send_shows_in_health_on_the_next_run(self):
        conn = db.connect()
        try:
            db.migrate(conn)
            cfg = config.load_config()
            self.assertNotIn("H022", [f["code"] for f in health.check(conn, cfg)])
            with self.assertRaises(mailer.NotReady):
                mailer.send_gate(conn, cfg, safety)
            found = [f for f in health.check(conn, cfg) if f["code"] == "H022"]
            self.assertEqual(len(found), 1)
            self.assertIn("refused: no valid scheduler proof", found[0]["message"])
            self.assertIn("scheduler-setup", found[0]["fix"])
            scheduler.note_send_result(conn, "scheduler")
            self.assertNotIn("H022", [f["code"] for f in health.check(conn, cfg)])
        finally:
            conn.close()

    def test_an_agent_refusal_is_not_recorded_as_a_scheduled_refusal(self):
        conn = db.connect()
        try:
            db.migrate(conn)
            with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
                with self.assertRaises(mailer.NotReady):
                    mailer.send_gate(conn, config.load_config(), safety)
            self.assertIsNone(db.meta_get(conn, scheduler.REFUSED_KEY))
        finally:
            conn.close()


class TaskLineQuotingTests(unittest.TestCase):
    """FIX42: spaces in paths, escaped inner quotes, the real length, a quoted cron line."""

    SPACED = Path("/h/Ana Silva/home")

    def _lines(self, home=None, project="/proj", profile=None):
        home = home or self.SPACED
        env = {"USERPROFILE": profile} if profile else {}
        with mock.patch.object(paths, "home", return_value=home), \
                mock.patch.object(scheduler, "_project_dir", return_value=Path(project)), \
                mock.patch.dict(os.environ, env):
            return scheduler.task_lines(home / "scheduler.token")

    @staticmethod
    def _tr_value(line):
        return line.split('/TR "', 1)[1][:-1]

    def test_inner_quotes_in_the_tr_value_are_escaped(self):
        lines = self._lines()
        task = [ln for ln in lines if "schtasks" in ln][0]
        value = self._tr_value(task)
        self.assertIn(f'set \\"BR_HOME={self.SPACED}\\"', value)
        self.assertIsNone(re.search(r'(?<!\\)"', value), value)

    def test_the_cron_line_is_quoted_for_a_path_with_a_space(self):
        cron = self._lines()[1]
        self.assertIn(f"BR_HOME={shlex.quote(str(self.SPACED))} ", cron)
        self.assertIn("BR_HOME='", cron)
        self.assertIn(f"cd {shlex.quote(str(Path('/proj')))} ", cron)
        self.assertIn(f">> {shlex.quote(str(self.SPACED / 'reports' / 'cron.log'))} ", cron)

    def test_the_length_check_measures_the_real_project_folder(self):
        short = "\n".join(self._lines(home=Path("/h"), project="/p"))
        self.assertNotIn(".cmd", short)
        deep = "\n".join(self._lines(home=Path("/h"), project="/" + "deep-folder/" * 20))
        self.assertIn("brokerrights-auto.cmd", deep)

    def test_every_one_line_value_stays_within_the_limit(self):
        for size in range(0, 120, 6):
            home = Path("/h/a b/" + "y" * size)
            task = [ln for ln in self._lines(home=home, project="/p") if "schtasks" in ln][0]
            if ".cmd" not in task:
                self.assertLessEqual(len(self._tr_value(task)), scheduler.SCHTASKS_TR_LIMIT)

    def test_the_wrapper_path_and_its_lines_are_quoted(self):
        home = Path("/very long folder/" + "name with space/" * 12 + "home")
        text = "\n".join(self._lines(home=home, profile="C:\\Users\\Ana Silva"))
        task = [ln for ln in text.splitlines() if "schtasks" in ln][0]
        self.assertEqual(self._tr_value(task), '\\"%USERPROFILE%\\brokerrights-auto.cmd\\"')
        self.assertIn(f'    set "BR_HOME={home}"', text)
        self.assertIn('    cd /d "', text)

    def test_a_wrapper_path_that_is_too_long_when_expanded_is_flagged(self):
        home = Path("/h/" + "n" * 300)
        text = "\n".join(self._lines(home=home, profile="C:\\Users\\" + "u" * 300))
        self.assertIn("Even the wrapper path passes", text)
        ok = "\n".join(self._lines(home=home, profile="C:\\Users\\ana"))
        self.assertNotIn("Even the wrapper path passes", ok)


if __name__ == "__main__":
    unittest.main()
