"""Tests for the ``adchoices`` command (FIX14, Feature C).

No test contacts the live hub or opens a real browser: ``webbrowser.open`` is
replaced, the browser library is replaced by a small fake, and the parsing is
run on a hand-written fixture served from 127.0.0.1.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from brokerrights import adchoices, cli, db, errors, receipts, safety, util
from tests import helpers
from tests.helpers import FakeHTTP

PACKAGE = Path(cli.__file__).resolve().parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "adchoices_iframe.html"
MIGRATIONS = PACKAGE / "migrations"


class _Terminal:
    """A fake stdin for ``safety.require_human``: a terminal that types *line*."""

    def __init__(self, line: str) -> None:
        self._line = line

    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        return self._line


class _FakeFrame:
    def __init__(self, html: str) -> None:
        self.html = html
        self.clicked: list[str] = []
        self.url = adchoices.PAGE_URL

    def wait_for_selector(self, selector, timeout=None):
        return object()

    def click(self, selector):
        self.clicked.append(selector)

    def content(self):
        return self.html

    def is_visible(self, selector):
        return False


class _FakePage:
    def __init__(self, frame: _FakeFrame, *, captcha: bool = False) -> None:
        self.frame = frame
        self.captcha = captcha
        self.visited: list[str] = []
        self.frames = [mock.Mock(url="https://www.google.com/recaptcha/api2/anchor")] if captcha \
            else [mock.Mock(url=adchoices.PAGE_URL)]

    def goto(self, url, wait_until=None):
        self.visited.append(url)

    def locator(self, selector):
        return mock.Mock(count=lambda: 0)

    def inner_text(self, selector):
        return "page text"

    def wait_for_selector(self, selector, timeout=None):
        return mock.Mock(content_frame=lambda: self.frame)


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


def _fake_library(page: _FakePage):
    """An ``import_module`` stand-in whose Playwright serves *page*."""
    context = _FakeContext(page)
    launched: list[tuple] = []

    class _Playwright:
        class chromium:
            @staticmethod
            def launch_persistent_context(directory, **options):
                launched.append((directory, options))
                return context

    class _Manager:
        def __enter__(self):
            return _Playwright()

        def __exit__(self, *exc):
            return False

    module = mock.Mock(sync_playwright=lambda: _Manager())

    def import_module(name):
        if name != "playwright.sync_api":
            raise ImportError(name)
        return module

    import_module.launched = launched
    import_module.context = context
    return import_module


def _all_off_html() -> str:
    html = FIXTURE.read_text(encoding="utf-8")
    for old, new in (
        ("<b>Activado</b> Nao desactivou a publicidade comportamental e tem um cookie activo desta empresa.",
         "<b>Desactivado</b>. Desactivou esta empresa."),
        ("<b>Nenhum cookie encontrado</b> Nao desactivou e nao tem um cookie desta empresa.",
         "<b>Desactivado</b>. Desactivou esta empresa."),
        ("<b>Impossível ligar</b>", "<b>Desactivado</b>. Desactivou esta empresa."),
        ("Loading...", "<b>Desactivado</b>. Desactivou esta empresa."),
    ):
        assert old in html, old
        html = html.replace(old, new)
    return html


class _Base(unittest.TestCase):
    def setUp(self):
        self._env = helpers.clean_env()
        self._env.__enter__()
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        os.environ["BR_HOME"] = str(self.home)
        self.assertEqual(self._run(["init"])[0], 0)

    def tearDown(self):
        self._env.__exit__(None, None, None)
        self._tmp.cleanup()

    def _run(self, argv, stdin=None, terminal=True):
        out, err = io.StringIO(), io.StringIO()
        stack = contextlib.ExitStack()
        with stack:
            if terminal:  # FIX20: the command refuses first when no person can be at a terminal
                stack.enter_context(helpers.person_at_terminal())
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            if stdin is not None:
                stack.enter_context(mock.patch.object(sys, "stdin", stdin))
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _conn(self):
        conn = db.connect()
        db.migrate(conn)
        return conn

    def _rows(self, kind=adchoices.KIND):
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT seq, meta_json FROM receipts WHERE kind = ? ORDER BY seq", (kind,)
            ).fetchall()
        finally:
            conn.close()


class TestAdchoicesPure(unittest.TestCase):
    """The classifier and the page parsing: plain data in, plain data out."""

    def test_classifier_off_still_on_problem(self):
        def fact(text, out_checked=None):
            return {"id": "1", "name": "X", "status_text": text, "out_checked": out_checked}

        self.assertEqual(adchoices.classify(fact("Desactivado. Desactivou esta empresa.")), "off")
        self.assertEqual(adchoices.classify(fact("Opt-out Cookie Found. You have opted out")), "off")
        self.assertEqual(adchoices.classify(fact("", out_checked=True)), "problem")  # no status read
        self.assertEqual(adchoices.classify(fact("?", out_checked=True)), "off")
        self.assertEqual(adchoices.classify(fact("Activado Nao desactivou ...")), "still_on")
        self.assertEqual(adchoices.classify(fact("Nenhum cookie encontrado")), "still_on")
        self.assertEqual(adchoices.classify(fact("Active Cookie Found. You have not opted out")),
                         "still_on")
        self.assertEqual(adchoices.classify(fact("Impossível ligar")), "problem")
        self.assertEqual(adchoices.classify(fact("Unable to connect")), "problem")
        self.assertEqual(adchoices.classify(fact("Loading...")), "problem")
        self.assertEqual(adchoices.classify(fact("something new")), "problem")
        # A failure wins over the word "Desactivado" in the same text.
        self.assertEqual(adchoices.classify(fact("Desactivado, falha ao ligar")), "problem")

    def test_local_fixture_page_is_parsed_and_summarised(self):
        body = FIXTURE.read_bytes()
        with FakeHTTP({"/opt_out_interface_v2": body}) as server:
            with urllib.request.urlopen(server.url("/opt_out_interface_v2"), timeout=5) as reply:
                html = reply.read().decode("utf-8")
            self.assertEqual([path for path, _, _ in server.requests], ["/opt_out_interface_v2"])

        facts = adchoices.facts_from_html(html)
        self.assertEqual([f["name"] for f in facts],
                         ["Alfa Ads Example", "Beta Media Example", "Gama Network Example",
                          "Delta Tech Example", "Epsilon Data Example"])
        self.assertEqual([adchoices.classify(f) for f in facts],
                         ["still_on", "off", "still_on", "problem", "problem"])
        self.assertEqual([f["out_checked"] for f in facts], [False, True, False, False, False])
        self.assertEqual(adchoices.summarise(facts), {
            "total": 5, "off": 1, "still_on": 2, "problem": 2,
            "attention": ["Alfa Ads Example", "Delta Tech Example", "Epsilon Data Example",
                          "Gama Network Example"]})
        summary = adchoices.summarise(adchoices.facts_from_html(_all_off_html()))
        self.assertEqual((summary["total"], summary["off"], summary["attention"]), (5, 5, []))

    def test_wait_for_results_waits_until_all_off_or_time_is_up(self):
        pages = [FIXTURE.read_text(encoding="utf-8"), _all_off_html()]
        reads, sleeps = [], []

        def read():
            reads.append(1)
            return pages[min(len(reads) - 1, 1)]

        facts = adchoices.wait_for_results(read, sleep=sleeps.append, clock=lambda: 0.0)
        self.assertEqual(len(reads), 2)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(adchoices.summarise(facts)["off"], 5)

        # Never settles: the clock ends the wait, and what was read is returned.
        ticks = iter([0.0, 10.0, 70.0])
        stuck = adchoices.wait_for_results(lambda: pages[0], sleep=lambda s: None,
                                           clock=lambda: next(ticks))
        self.assertEqual(adchoices.summarise(stuck)["off"], 1)

    def test_wait_for_results_keeps_waiting_while_a_company_is_loading(self):
        # FIX27: "loading" is a problem for classify() but not a final state.
        loading = _all_off_html().replace("<b>Desactivado</b>. Desactivou esta empresa.",
                                          "Loading...", 1)
        self.assertEqual(adchoices.summarise(adchoices.facts_from_html(loading))["problem"], 1)
        pages = [loading, loading, _all_off_html()]
        reads = []

        def read():
            reads.append(1)
            return pages[min(len(reads) - 1, 2)]

        facts = adchoices.wait_for_results(read, sleep=lambda s: None, clock=lambda: 0.0)
        self.assertEqual(len(reads), 3)
        self.assertEqual(adchoices.summarise(facts)["off"], 5)

        # A real failure is final: no further wait.
        failed = _all_off_html().replace("<b>Desactivado</b>. Desactivou esta empresa.",
                                         "<b>Impossível ligar</b>", 1)
        reads.clear()
        facts = adchoices.wait_for_results(lambda: (reads.append(1), failed)[1],
                                           sleep=lambda s: None, clock=lambda: 0.0)
        self.assertEqual(len(reads), 1)
        self.assertEqual(adchoices.summarise(facts)["problem"], 1)

    def test_captcha_markers(self):
        self.assertTrue(adchoices.captcha_detected(["https://www.google.com/recaptcha/api2/x"], ""))
        self.assertTrue(adchoices.captcha_detected(["https://newassets.hcaptcha.com/c"], ""))
        self.assertTrue(adchoices.captcha_detected([], "Please verify you are human"))
        self.assertFalse(adchoices.captcha_detected([adchoices.PAGE_URL], "Desactivar todas as empresas"))

    def test_add_months_clamps_to_month_end(self):
        import datetime as dt
        self.assertEqual(util.add_months(dt.date(2026, 1, 31), 6), dt.date(2026, 7, 31))
        self.assertEqual(util.add_months(dt.date(2026, 8, 31), 6), dt.date(2027, 2, 28))
        self.assertEqual(util.add_months(dt.date(2026, 7, 15), 6), dt.date(2027, 1, 15))
        self.assertEqual(util.add_months(dt.date(2026, 12, 1), 1), dt.date(2027, 1, 1))


class TestAdchoicesRuns(_Base):
    """The command: gates, modes, receipts."""

    def test_guided_stores_receipt_only_after_the_typed_phrase(self):
        with mock.patch.object(adchoices.webbrowser, "open") as opened:
            code, _, _ = self._run(["adchoices"], stdin=_Terminal("wrong phrase\n"))
        self.assertEqual(code, errors.NOT_READY)
        opened.assert_called_once_with(adchoices.PAGE_URL)
        self.assertEqual(self._rows(), [])

        with mock.patch.object(adchoices.webbrowser, "open") as opened:
            code, out, _ = self._run(["adchoices", "--json"], stdin=_Terminal("OPT-OUT DONE\n"))
        self.assertEqual(code, 0)
        opened.assert_called_once_with(adchoices.PAGE_URL)
        # The gate prompt has no newline, so the envelope follows it on one line.
        envelope = json.loads(out[out.index("{"):])
        self.assertEqual((envelope["command"], envelope["data"]["mode"]), ("adchoices", "guided"))
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        meta = json.loads(rows[0][1])
        self.assertEqual(meta["mode"], "guided")
        self.assertEqual(meta["note"], "done by the person, not checked")
        self.assertNotIn("outcome", meta)
        self.assertEqual(envelope["data"]["receipt_seq"], rows[0][0])
        self.assertEqual(envelope["data"]["limits"], list(adchoices.LIMITS))

    def test_automated_needs_the_typed_phrase_before_any_browser_work(self):
        with mock.patch.object(adchoices, "run_automated") as driven, \
                mock.patch.object(adchoices.webbrowser, "open") as opened:
            code, _, _ = self._run(["adchoices", "--automated"],
                                   stdin=_Terminal("wrong phrase\n"))
        self.assertEqual(code, errors.NOT_READY)
        driven.assert_not_called()
        opened.assert_not_called()
        self.assertEqual(self._rows(), [])

    def test_limits_are_printed_on_every_run(self):
        with mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            code, out, _ = self._run(["adchoices"])
        self.assertEqual(code, 0)
        for line in adchoices.LIMITS:
            self.assertIn(line, out)
        self.assertIn("Desactivar todas as empresas", out)

    def test_refused_under_agent_before_any_browser_or_receipt(self):
        os.environ["BR_AGENT"] = "1"
        for argv in (["adchoices"], ["adchoices", "--automated", "--profile-dir", self._tmp.name]):
            with mock.patch.object(adchoices.webbrowser, "open") as opened, \
                    mock.patch.object(adchoices, "run_automated") as automated:
                code, _, _ = self._run(argv)
            self.assertEqual(code, errors.NOT_READY, argv)
            opened.assert_not_called()
            automated.assert_not_called()
        self.assertEqual(self._rows(), [])

    def test_refused_without_a_terminal_before_any_browser_or_receipt(self):
        self.assertNotIn("BR_AGENT", os.environ)
        for argv in (["adchoices"], ["adchoices", "--automated", "--profile-dir", self._tmp.name]):
            with mock.patch.object(adchoices.webbrowser, "open") as opened, \
                    mock.patch.object(adchoices, "run_automated") as automated:
                code, out, err = self._run(argv, stdin=io.StringIO(""), terminal=False)
            self.assertEqual(code, errors.NOT_READY, argv)
            opened.assert_not_called()
            automated.assert_not_called()
            self.assertIn("do not retry", out + err)
            self.assertNotIn("unset BR_AGENT", out + err)
        self.assertEqual(self._rows(), [])

    def test_automated_without_the_library_falls_back_to_guided(self):
        profile = Path(self._tmp.name) / "profile"
        profile.mkdir()
        blocked = {"playwright": None, "playwright.sync_api": None}  # a missing import
        with mock.patch.dict(sys.modules, blocked), \
                mock.patch.object(adchoices.webbrowser, "open") as opened, \
                helpers.human_gate_passes():
            code, out, err = self._run(
                ["adchoices", "--automated", "--profile-dir", str(profile)])
        self.assertEqual(code, 0)
        self.assertIn("playwright", out)
        self.assertIn("never installs", out)
        self.assertIn("Falling back to guided", out)
        opened.assert_called_once_with(adchoices.PAGE_URL)
        meta = json.loads(self._rows()[0][1])
        self.assertEqual(meta["mode"], "guided")
        self.assertIn("playwright", meta["fallback_reason"])
        self.assertEqual(meta["note"], "done by the person, not checked")

    def test_automated_names_a_missing_profile_folder_and_flag(self):
        fake = _fake_library(_FakePage(_FakeFrame(_all_off_html())))
        with self.assertRaises(adchoices.Fallback) as caught:
            adchoices.run_automated(None, "chrome", import_module=fake)
        self.assertIn("--profile-dir", str(caught.exception))
        with self.assertRaises(adchoices.Fallback) as caught:
            adchoices.run_automated(str(Path(self._tmp.name) / "nope"), "edge", import_module=fake)
        self.assertIn("does not exist", str(caught.exception))
        self.assertEqual(fake.launched, [])

    def test_automated_one_load_one_click_and_a_chained_receipt(self):
        profile = Path(self._tmp.name) / "profile"
        profile.mkdir()
        frame = _FakeFrame(FIXTURE.read_text(encoding="utf-8"))  # three never turn off
        page = _FakePage(frame)
        fake = _fake_library(page)
        real = adchoices.run_automated
        with mock.patch.object(adchoices, "run_automated",
                               side_effect=lambda p, b: real(p, b, import_module=fake,
                                                             timeout_s=0.0)), \
                mock.patch.object(adchoices.webbrowser, "open") as opened, \
                helpers.human_gate_passes():
            code, out, _ = self._run(["adchoices", "--automated", "--profile-dir", str(profile),
                                      "--browser", "edge", "--json"])
        self.assertEqual(code, 0, out)
        opened.assert_not_called()
        self.assertEqual(page.visited, [adchoices.PAGE_URL])  # one page load
        self.assertEqual(frame.clicked, [adchoices.OPT_OUT_ALL_SELECTOR])  # one click, no retry
        self.assertTrue(fake.context.closed)
        (directory, options), = fake.launched
        self.assertEqual(directory, str(profile))
        self.assertEqual(options["channel"], "msedge")
        self.assertFalse(options.get("executable_path"))

        meta = json.loads(self._rows()[0][1])
        self.assertEqual((meta["mode"], meta["browser"]), ("automated", "edge"))
        self.assertEqual({k: meta["outcome"][k] for k in ("total", "off", "still_on", "problem")},
                         {"total": 5, "off": 1, "still_on": 2, "problem": 2})
        self.assertEqual(meta["outcome"]["attention"],
                         ["Alfa Ads Example", "Delta Tech Example", "Epsilon Data Example",
                          "Gama Network Example"])
        self.assertNotIn("note", meta)
        conn = self._conn()
        try:
            self.assertTrue(receipts.verify(conn)["ok"])
        finally:
            conn.close()

    def test_captcha_stops_the_automated_run_and_falls_back(self):
        profile = Path(self._tmp.name) / "profile"
        profile.mkdir()
        frame = _FakeFrame(_all_off_html())
        fake = _fake_library(_FakePage(frame, captcha=True))
        real = adchoices.run_automated
        with mock.patch.object(adchoices, "run_automated",
                               side_effect=lambda p, b: real(p, b, import_module=fake)), \
                mock.patch.object(adchoices.webbrowser, "open") as opened, \
                helpers.human_gate_passes():
            code, out, _ = self._run(["adchoices", "--automated", "--profile-dir", str(profile)])
        self.assertEqual(code, 0)
        self.assertEqual(frame.clicked, [])  # nothing was pressed
        self.assertTrue(fake.context.closed)
        self.assertIn("CAPTCHA", out)
        opened.assert_called_once_with(adchoices.PAGE_URL)
        meta = json.loads(self._rows()[0][1])
        self.assertEqual(meta["mode"], "guided")
        self.assertIn("CAPTCHA", meta["fallback_reason"])

    def test_a_run_adds_one_receipt_and_no_request_or_statistics(self):
        tables = ("requests", "cases", "messages", "human_tasks", "brokers", "runs", "actions")
        conn = self._conn()
        try:
            before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
            receipts_before = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        finally:
            conn.close()
        with mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            self.assertEqual(self._run(["adchoices"])[0], 0)
        conn = self._conn()
        try:
            after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
            self.assertEqual(after, before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],
                             receipts_before + 1)
            self.assertTrue(receipts.verify(conn)["ok"])
            self.assertEqual(
                conn.execute("SELECT kind FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()[0],
                "adchoices_optout")
        finally:
            conn.close()


class TestAdchoicesReminder(_Base):
    """``adchoices status`` and health code H021."""

    def _run_on(self, day: str):
        os.environ["BR_TODAY"] = day
        with mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            self.assertEqual(self._run(["adchoices"])[0], 0)

    def _health(self, day: str) -> dict:
        os.environ["BR_TODAY"] = day
        code, out, _ = self._run(["health", "--json"])
        self.assertEqual(code, 0, out)
        return {f["code"]: f for f in json.loads(out)["data"]["findings"]}

    def test_reminder_only_when_a_receipt_is_older_than_six_months(self):
        helpers.enable_test_mode(self.home)
        self.assertNotIn("H021", self._health("2030-01-01"))  # never run: no nag
        code, out, _ = self._run(["adchoices", "status", "--json"])
        data = json.loads(out)["data"]
        self.assertEqual((code, data["last"], data["due"]), (0, None, False))

        self._run_on("2026-01-31")
        self.assertNotIn("H021", self._health("2026-07-31"))  # exactly six months: not yet
        found = self._health("2026-08-01")
        self.assertEqual(found["H021"]["level"], "warn")
        self.assertIn("advertising opt-out is older than 6 months", found["H021"]["message"])
        self.assertIn("run `adchoices` again", found["H021"]["message"])

        os.environ["BR_TODAY"] = "2026-08-01"
        code, out, _ = self._run(["adchoices", "status", "--json"])
        data = json.loads(out)["data"]
        self.assertEqual((data["last"]["date"], data["last"]["mode"], data["next_due"], data["due"]),
                         ("2026-01-31", "guided", "2026-07-31", True))
        code, text, _ = self._run(["adchoices", "status"])
        self.assertIn("2026-07-31", text)
        self.assertIn("guided", text)

        self._run_on("2026-08-02")  # run again: the reminder goes away
        self.assertNotIn("H021", self._health("2026-08-03"))

    def test_status_is_allowed_for_an_agent(self):
        os.environ["BR_AGENT"] = "1"
        self.assertEqual(self._run(["adchoices", "status"])[0], 0)

    def test_status_marks_page_company_names_as_untrusted(self):
        # FIX27: names come from the page, so status shows them inside the markers.
        profile = Path(self._tmp.name) / "profile"
        profile.mkdir()
        page = _FakePage(_FakeFrame(FIXTURE.read_text(encoding="utf-8")))
        fake = _fake_library(page)
        real = adchoices.run_automated
        with mock.patch.object(adchoices, "run_automated",
                               side_effect=lambda p, b: real(p, b, import_module=fake,
                                                             timeout_s=0.0)), \
                mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            self.assertEqual(self._run(["adchoices", "--automated", "--profile-dir",
                                        str(profile)])[0], 0)
        code, text, _ = self._run(["adchoices", "status"])
        self.assertEqual(code, 0)
        self.assertIn("<<UNTRUSTED broker text>> Alfa Ads Example <<END UNTRUSTED>>", text)
        self.assertIn("<<UNTRUSTED broker text>> Gama Network Example <<END UNTRUSTED>>", text)
        data = json.loads(self._run(["adchoices", "status", "--json"])[1])["data"]
        self.assertTrue(all(n.startswith("<<UNTRUSTED") for n in data["last"]["outcome"]["attention"]))

    def test_status_shows_an_agent_no_page_company_names(self):
        # FIX34 (D2): an agent gets counts only; the names are for the person.
        profile = Path(self._tmp.name) / "profile"
        profile.mkdir()
        page = _FakePage(_FakeFrame(FIXTURE.read_text(encoding="utf-8")))
        fake = _fake_library(page)
        real = adchoices.run_automated
        with mock.patch.object(adchoices, "run_automated",
                               side_effect=lambda p, b: real(p, b, import_module=fake,
                                                             timeout_s=0.0)), \
                mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            self.assertEqual(self._run(["adchoices", "--automated", "--profile-dir",
                                        str(profile)])[0], 0)
        person = self._run(["adchoices", "status", "--json"])[1]
        self.assertIn("Alfa Ads Example", person)
        for agent in ("BR_AGENT", "no terminal"):
            with self.subTest(agent):
                if agent == "BR_AGENT":
                    os.environ["BR_AGENT"] = "1"
                code, out, _ = self._run(["adchoices", "status"], terminal=agent == "BR_AGENT")
                code_json, raw, _ = self._run(["adchoices", "status", "--json"],
                                              terminal=agent == "BR_AGENT")
                os.environ.pop("BR_AGENT", None)
                self.assertEqual((code, code_json), (0, 0))
                for text in (out, raw):
                    self.assertNotIn("Alfa Ads Example", text)
                    self.assertNotIn("Gama Network Example", text)
                outcome = json.loads(raw)["data"]["last"]["outcome"]
                self.assertEqual(outcome["attention"], [])
                self.assertGreater(outcome["attention_count"], 0)

    def test_the_receipt_is_not_counted_in_the_report_statistics(self):
        from brokerrights import report
        with mock.patch.object(adchoices.webbrowser, "open"), helpers.human_gate_passes():
            self.assertEqual(self._run(["adchoices"])[0], 0)
        conn = self._conn()
        try:
            block = report._receipts_block(conn)
            self.assertEqual(block["rows"], 0)
            self.assertEqual(block["chain_rows"], 1)  # the whole chain, which `head` belongs to
            self.assertNotEqual(block["head"], receipts.GENESIS)  # the chain still has it
        finally:
            conn.close()


class TestTerminalDetection(unittest.TestCase):
    """FIX27: on Windows the NUL device answers ``isatty()`` True; it is not a console."""

    def test_a_fake_stream_with_no_handle_keeps_its_isatty_answer(self):
        self.assertTrue(safety._is_terminal(_Terminal("")))

        class _NotTerminal(_Terminal):
            def isatty(self):
                return False

        self.assertFalse(safety._is_terminal(_NotTerminal("")))

    @unittest.skipUnless(os.name == "nt", "the NUL device is a Windows case")
    def test_nul_is_not_a_terminal_on_windows(self):
        with open(os.devnull, "r") as nul_in, open(os.devnull, "w") as nul_out:
            self.assertTrue(nul_in.isatty())  # the trap: isatty() alone says yes
            self.assertFalse(safety._is_terminal(nul_in))
            self.assertFalse(safety.person_possible(nul_in, nul_out))


class TestAdchoicesIsolation(unittest.TestCase):
    """Nothing but a person starts it; nothing else imports it."""

    def test_no_other_module_imports_adchoices(self):
        scanned = 0
        for source in sorted(PACKAGE.glob("*.py")):
            if source.name == "adchoices.py":
                continue
            scanned += 1
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [alias.name for alias in node.names]
                elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "import_module":
                    names = [ast.unparse(arg) for arg in node.args]
                self.assertFalse([n for n in names if "adchoices" in n], (source.name, names))
        self.assertGreater(scanned, 20)
        # The only mention outside its own file is the command table (a string).
        self.assertEqual(cli.COMMAND_MODULES["adchoices"], "brokerrights.adchoices")
        self.assertNotIn("adchoices", (PACKAGE / "routine.py").read_text(encoding="utf-8"))

    def test_no_refusal_text_tells_anyone_to_unset_br_agent(self):
        found = []
        for source in sorted(PACKAGE.glob("*.py")):
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            found += [(source.name, node.value) for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)
                      and "unset br_agent" in node.value.lower()]
        root = PACKAGE.parent
        for doc in sorted((root / "reference").glob("*.md")) + [root / "SKILL.md"]:
            if "unset br_agent" in doc.read_text(encoding="utf-8").lower():
                found.append((doc.name, "unset BR_AGENT"))
        self.assertEqual(found, [])

    def test_adchoices_module_calls_no_network_and_uses_the_gate_attribute(self):
        text = (PACKAGE / "adchoices.py").read_text(encoding="utf-8")
        tree = ast.parse(text)
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
                    for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree)
                     if isinstance(n, ast.ImportFrom) and not n.level}
        self.assertFalse(imported & {"socket", "urllib", "http", "smtplib", "imaplib",
                                     "playwright", "selenium", "requests"})
        self.assertIn("safety.require_human(", text)
        self.assertNotIn("import require_human", text)


class TestReceiptKindMigration(unittest.TestCase):
    """Migration 0004 adds the kind and keeps every existing row and link."""

    def test_rows_hashes_and_message_links_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            old = Path(tmp) / "old"
            old.mkdir()
            for path in sorted(MIGRATIONS.glob("000[123]_*.sql")):
                (old / path.name).write_bytes(path.read_bytes())
            with helpers.clean_env(BR_HOME=str(home)):
                conn = db.connect()
                try:
                    self.assertEqual(db.migrate(conn, migrations_dir=old), [1, 2, 3])
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            "INSERT INTO receipts (kind, content_sha256, meta_json, created_at, "
                            "prev_hash, row_hash) VALUES ('adchoices_optout', 'x', '{}', 't', 'p', 'h')")
                    first = receipts.store(conn, "consent", b"proof", {"n": 1}, ext="txt")
                    second = receipts.store(conn, "human_decision", None, {"n": 2})
                    conn.execute(
                        "INSERT INTO messages (direction, message_id_hdr, received_at, size_bytes, "
                        "eml_receipt_seq, created_at) VALUES ('in', '<m@example.net>', 't', 1, ?, 't')",
                        (second,))
                    rows_before = conn.execute(
                        "SELECT * FROM receipts ORDER BY seq").fetchall()

                    self.assertEqual(db.migrate(conn), [4, 5, 6, 7, 8, 9, 10, 11, 12, 13])  # R42: 0011; R43: 0012; R44: 0013
                    self.assertEqual(conn.execute("SELECT * FROM receipts ORDER BY seq").fetchall(),
                                     rows_before)
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(
                        conn.execute("SELECT eml_receipt_seq FROM messages").fetchone()[0], second)
                    self.assertTrue(receipts.verify(conn)["ok"])
                    third = receipts.store(conn, adchoices.KIND, None, {"mode": "guided"})
                    self.assertEqual((first, second, third), (1, 2, 3))
                    self.assertTrue(receipts.verify(conn)["ok"])
                    with self.assertRaises(sqlite3.IntegrityError):  # the list is still closed
                        conn.execute(
                            "INSERT INTO receipts (kind, content_sha256, meta_json, created_at, "
                            "prev_hash, row_hash) VALUES ('other', 'x', '{}', 't', 'p', 'h2')")
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
