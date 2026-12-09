"""Tests for WP09: the ``auto`` routine and the run report.

WP09a builds ``report.py`` (``TestReport``).  WP09b adds ``routine.py`` and
extends this file with ``TestRoutine``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from brokerrights import (
    brokers,
    cli,
    config,
    db,
    mailer,
    paths,
    receipts,
    report,
    routine,
    safety,
    subjects,
    util,
)

from tools.fakesmtp import FakeSMTP

from .helpers import clean_env, make_send_ready


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "brokers.fixture.jsonl"


@contextlib.contextmanager
def temp_home(**env):
    """A fresh home folder and a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home), **env):
            yield home


@contextlib.contextmanager
def database():
    """Open and migrate a database for the current ``$BR_HOME``."""
    conn = db.connect()
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


def _initialise_home():
    """Write the shipped safety rules into the current home (config is default)."""
    home = Path(os.environ["BR_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    safety.write_default_safety()
    return home


def _init_home() -> None:
    """Run ``init`` (the CLI command), swallowing its human output."""
    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main(["init"])
    if code != 0:  # pragma: no cover - a failure here breaks every test
        raise AssertionError(f"init exited {code}")


def _reset_brokers(conn) -> None:
    """Drop the packaged seed so a test's fixture list is the only broker set."""
    conn.execute("DELETE FROM list_health_events")
    conn.execute("DELETE FROM broker_sources")
    conn.execute("DELETE FROM broker_contacts")
    conn.execute("DELETE FROM brokers")


def _seed_fixture(conn) -> None:
    _reset_brokers(conn)
    brokers.import_seed(conn, path=FIXTURE)
    # The fixture holds a GB broker (uk-search); the international group is optional.
    _write_config(Path(os.environ["BR_HOME"]), scope={"international": True})


def _add_subject(conn, label="me", emails=None) -> int:
    return subjects.add(
        conn,
        label,
        "Pessoa Exemplo",
        "PT",
        emails or ["person@example.org"],
    )


def _newest_report(home) -> dict:
    files = sorted((Path(home) / "reports").glob("run-*.json"))
    if not files:
        raise AssertionError("no run report was written")
    return json.loads(files[-1].read_text(encoding="utf-8"))


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _write_config(home, **overrides) -> None:
    """Merge *overrides* (section -> values) into the home's ``config.toml``."""
    path = Path(home) / "config.toml"
    base = tomllib.loads(config.DEFAULTS_PATH.read_text(encoding="utf-8"))
    merged = {section: dict(base.get(section, {})) for section in ("mail", "routine", "scope")}
    if path.is_file():
        current = tomllib.loads(path.read_text(encoding="utf-8"))
        for section in merged:
            merged[section].update(current.get(section, {}))
    for section, values in overrides.items():
        merged.setdefault(section, {}).update(values)

    lines: list[str] = []
    for section in ("mail", "routine", "scope"):
        lines.append(f"[{section}]")
        for key, value in merged[section].items():
            lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _boom(_ctx):
    raise RuntimeError("boom")


class TestReport(unittest.TestCase):
    """WP09a: ``report.write`` works on any object with the RunContext fields."""

    def test_write_on_a_minimal_context_writes_both_files(self):
        # PLAN.md WP09 test 13: an empty DB, one subject label, every JSON
        # field present and every count zero.
        with temp_home() as home:
            _initialise_home()
            with database() as conn:
                subjects.add(
                    conn,
                    "me",
                    "Pessoa Exemplo",
                    "PT",
                    ["person@example.org"],
                )
                ctx = SimpleNamespace(
                    conn=conn,
                    cfg=config.load_config(),
                    safety=safety.load_safety(),
                    send=False,
                    network=False,
                    today=util.today_local(),
                    run_id=1,
                    results={},
                    warnings=[],
                    stop_reason=None,
                )

                path = report.write(ctx)

                self.assertIsInstance(path, Path)
                self.assertEqual(path.parent, home / "reports")
                self.assertTrue(path.name.startswith("run-"))
                self.assertEqual(path.suffix, ".json")
                self.assertTrue(path.is_file())

                text_path = path.with_suffix(".txt")
                self.assertTrue(text_path.is_file())

                data = json.loads(path.read_text(encoding="utf-8"))
                for key in (
                    "run_id",
                    "mode",
                    "started_at",
                    "finished_at",
                    "exit_code",
                    "steps",
                    "letters",
                    "replies",
                    "cases",
                    "human_tasks",
                    "deadlines_next_7_days",
                    "incidents_new",
                    "health",
                    "receipts",
                    "warnings",
                ):
                    self.assertIn(key, data)

                self.assertEqual(data["run_id"], 1)
                self.assertEqual(data["mode"], "dry")
                self.assertEqual(data["exit_code"], 0)
                self.assertEqual(data["steps"], {})
                self.assertEqual(
                    data["letters"],
                    {
                        "planned": 0,
                        "drafted": 0,
                        "sent": 0,
                        "dry_written": 0,
                        "bounced": 0,
                        "unknown": 0,
                    },
                )
                self.assertEqual(data["replies"], {"by_class": {}})
                self.assertEqual(data["cases"], {"by_stage": {}})
                self.assertEqual(data["human_tasks"], {"by_kind": {}})
                self.assertEqual(data["deadlines_next_7_days"], 0)
                self.assertEqual(data["incidents_new"], {"by_kind": {}})
                self.assertEqual(data["health"], {"warnings": []})
                self.assertEqual(
                    data["receipts"], {"rows": 0, "head": receipts.GENESIS}
                )
                self.assertEqual(data["warnings"], [])
                self.assertTrue(data["started_at"])
                self.assertTrue(data["finished_at"])

                text = text_path.read_text(encoding="utf-8")
                self.assertIn("brokerrights run report", text)
                self.assertIn("run_id: 1", text)
                self.assertIn("exit_code: 0", text)
                self.assertIn("receipts: rows=0", text)

                # Subjects are never written into a report (only labels may be).
                self.assertNotIn("Pessoa Exemplo", path.read_text(encoding="utf-8"))
                self.assertNotIn("person@example.org", path.read_text(encoding="utf-8"))
                self.assertNotIn("Pessoa Exemplo", text)
                self.assertNotIn("person@example.org", text)


class TestRoutine(unittest.TestCase):
    """WP09b: the ``auto`` routine against the fixture brokers."""

    # -- helpers -----------------------------------------------------------

    def _prepare(self, *, server=None):
        """init, seed the fixture, add one subject; return the subject id."""
        _init_home()
        conn = db.connect()
        try:
            db.migrate(conn)
            _seed_fixture(conn)
            subject_id = _add_subject(conn)
            if server is not None:
                make_send_ready(conn, Path(os.environ["BR_HOME"]), server.port, lock=False)
        finally:
            conn.close()
        return subject_id

    def _fake_server(self) -> FakeSMTP:
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        return server

    # -- test 1 ------------------------------------------------------------

    def test_01_end_to_end_dry_run(self):
        with temp_home() as home:
            subject_id = self._prepare()
            code = routine.run(send=False)
            self.assertEqual(code, 10)

            emls = sorted((home / "outbox").glob("*.eml"))
            self.assertEqual(len(emls), 5, [item.name for item in emls])

            with database() as conn:
                tasks = conn.execute(
                    "SELECT * FROM human_tasks WHERE kind = 'web_form' "
                    "AND status = 'open'"
                ).fetchall()
                self.assertEqual(len(tasks), 1)
                payload = json.loads(tasks[0]["payload_json"])
                self.assertEqual(payload["broker_id"], "d-fr-mkt-example")
                request = conn.execute(
                    "SELECT * FROM requests WHERE id = ?",
                    (payload["request_id"],),
                ).fetchone()
                self.assertIsNotNone(request)
                self.assertEqual(request["state"], "form_pending")
                self.assertEqual(request["kind"], "access")

                for broker_id in (
                    "d-us-people-example",
                    "d-unknown-example",
                    "d-pt-alias-example",
                ):
                    row = conn.execute(
                        "SELECT COUNT(*) FROM cases WHERE subject_id = ? "
                        "AND broker_id = ?",
                        (subject_id, broker_id),
                    ).fetchone()
                    self.assertEqual(row[0], 0, broker_id)

                self.assertTrue(receipts.verify(conn)["ok"])

            data = _newest_report(home)
            self.assertEqual(data["letters"]["dry_written"], 5)
            self.assertEqual(data["steps"]["plan_new"]["shared_address"], 1)

    # -- test 2 ------------------------------------------------------------

    def test_02_a_second_run_changes_nothing(self):
        with temp_home() as home:
            self._prepare()
            self.assertEqual(routine.run(send=False), 10)

            with database() as conn:
                eml_count = len(list((home / "outbox").glob("*.eml")))
                case_count = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]

            self.assertEqual(routine.run(send=False), 10)

            with database() as conn:
                self.assertEqual(
                    len(list((home / "outbox").glob("*.eml"))), eml_count
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0],
                    case_count,
                )

    # -- test 3 ------------------------------------------------------------

    def test_03_end_to_end_send_against_fake_smtp(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)

            self.assertEqual(routine.run(send=True, offline=True), 10)
            self.assertEqual(len(server.messages), 4)

            with database() as conn:
                bounce = conn.execute(
                    "SELECT state FROM requests WHERE broker_id = "
                    "'d-bounce-broker-example'"
                ).fetchone()
                self.assertIsNotNone(bounce)
                self.assertEqual(bounce["state"], "bounced")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM deadlines").fetchone()[0], 4
                )

            self.assertEqual(routine.run(send=True, offline=True), 10)
            self.assertEqual(len(server.messages), 4)

    # -- test 4 ------------------------------------------------------------

    def test_04_kill_switch_stops_the_run_and_still_reports(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            util.atomic_write(home / paths.KILL_NAME, b"test stop\n")

            self.assertEqual(routine.run(send=True, offline=True), 20)
            self.assertEqual(server.messages, [])
            self.assertTrue(
                list((home / "reports").glob("run-*.json")),
                "a report must be written even when KILL is present",
            )

    # -- test 5 ------------------------------------------------------------

    def test_05_a_live_lock_is_not_ready(self):
        with temp_home() as home:
            _init_home()
            util.atomic_write(
                home / paths.LOCK_NAME,
                f"{os.getpid()}\n{util.utcnow_iso()}\n".encode("utf-8"),
            )
            self.assertEqual(routine.run(send=False), 30)

    # -- test 6 ------------------------------------------------------------

    def test_06_editing_safety_after_consent_invalidates_it(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)

            safety_path = home / paths.SAFETY_NAME
            util.atomic_write(safety_path, safety_path.read_bytes() + b"\n# edited\n")

            self.assertEqual(routine.run(send=True, offline=True), 30)
            self.assertEqual(server.messages, [])

    # -- test 7 ------------------------------------------------------------

    def test_07_report_never_contains_subject_personal_data(self):
        with temp_home() as home:
            self._prepare()
            self.assertEqual(routine.run(send=False), 10)

            reports = sorted((home / "reports").glob("run-*.json"))
            self.assertTrue(reports)
            for path in reports:
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("person@example.org", text)
                self.assertNotIn("Pessoa Exemplo", text)
                self.assertNotIn(
                    "Pessoa Exemplo",
                    path.with_suffix(".txt").read_text(encoding="utf-8"),
                )
                self.assertNotIn(
                    "person@example.org",
                    path.with_suffix(".txt").read_text(encoding="utf-8"),
                )

    # -- test 8 ------------------------------------------------------------

    def test_08_a_failed_blocking_step_stops_sending(self):
        for step in ("followup", "ingest"):
            with self.subTest(step=step):
                with temp_home() as home:
                    server = self._fake_server()
                    self._prepare(server=server)

                    with mock.patch.dict(routine.STEP_IMPL, {step: _boom}):
                        code = routine.run(send=True, offline=True)

                    self.assertEqual(code, 50)
                    self.assertEqual(server.messages, [])
                    data = _newest_report(home)
                    self.assertEqual(
                        data["steps"]["send"],
                        {"skipped": f"earlier step failed: {step}"},
                    )

        # ``pages`` is after ``send``: the letters leave, the run still fails.
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)

            with mock.patch.dict(routine.STEP_IMPL, {"pages": _boom}):
                code = routine.run(send=True, offline=True)

            self.assertEqual(code, 50)
            self.assertEqual(len(server.messages), 4)
            self.assertTrue(list((home / "reports").glob("run-*.json")))

    # -- test 9 ------------------------------------------------------------

    def test_09_an_agent_cannot_send_but_can_dry_run(self):
        with temp_home():
            server = self._fake_server()
            self._prepare(server=server)

            with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    code = cli.main(["auto", "--send", "--offline", "--json"])
                self.assertEqual(code, 30)
                self.assertEqual(server.messages, [])
                envelope = json.loads(buffer.getvalue().strip().splitlines()[-1])
                self.assertFalse(envelope["ok"])
                self.assertEqual(envelope["exit_code"], 30)
                self.assertIn("steps", envelope["data"])

                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    code = cli.main(["auto", "--offline", "--json"])
                self.assertEqual(code, 10)
                envelope = json.loads(buffer.getvalue().strip().splitlines()[-1])
                self.assertEqual(envelope["exit_code"], 10)

    # -- test 10 -----------------------------------------------------------

    def test_10_crash_leftovers_become_send_unknown(self):
        with temp_home():
            server = self._fake_server()
            subject_id = self._prepare(server=server)

            with database() as conn:
                broker_row = conn.execute(
                    "SELECT * FROM brokers WHERE id = 'd-es-lists-example'"
                ).fetchone()
                contact = brokers.pick_contact(conn, "d-es-lists-example")
                case_row = routine._insert_case(
                    conn, subject_id, "d-es-lists-example", stage="new"
                )
                with db.transaction(conn):
                    request_id = routine.insert_planned(
                        conn,
                        case_row=case_row,
                        broker_row=broker_row,
                        kind="access",
                        parent_ref="",
                        contact_id=int(contact["id"]),
                        dry=False,
                    )
                now = util.utcnow_iso()
                conn.execute(
                    "UPDATE requests SET state = 'sending', updated_at = ? "
                    "WHERE id = ?",
                    (now, request_id),
                )
                conn.execute(
                    "INSERT INTO actions (action_key, kind, request_id, state, "
                    "created_at, updated_at) VALUES (?, 'send', ?, 'claimed', ?, ?)",
                    ("crash-key", request_id, now, now),
                )
                request_ref = conn.execute(
                    "SELECT ref FROM requests WHERE id = ?", (request_id,)
                ).fetchone()[0]

            self.assertEqual(routine.run(send=True, offline=True), 50)

            with database() as conn:
                state = conn.execute(
                    "SELECT state FROM requests WHERE id = ?", (request_id,)
                ).fetchone()[0]
                self.assertEqual(state, "send_unknown")
                task = conn.execute(
                    "SELECT 1 FROM human_tasks WHERE kind = 'unknown_outcome' "
                    "AND task_key = ?",
                    (request_ref,),
                ).fetchone()
                self.assertIsNotNone(task)
            self.assertFalse(
                any(request_ref.encode("utf-8") in item["data_bytes"]
                    for item in server.messages)
            )

    # -- test 11 -----------------------------------------------------------

    def test_11_test_mode_with_a_real_transport_refuses_without_a_connection(self):
        with temp_home():
            server = self._fake_server()
            self._prepare(server=server)
            _write_config(
                Path(os.environ["BR_HOME"]),
                mail={"smtp_security": "starttls", "smtp_host": "smtp.example.org"},
            )

            spy = mock.Mock(side_effect=AssertionError("transport built"))
            with mock.patch.object(mailer, "_make_transport", spy):
                self.assertEqual(routine.run(send=True, offline=True), 40)
            self.assertFalse(spy.called)
            self.assertEqual(server.messages, [])

    # -- test 12 -----------------------------------------------------------

    def test_12_a_config_change_after_consent_invalidates_it(self):
        with temp_home():
            server = self._fake_server()
            self._prepare(server=server)
            _write_config(Path(os.environ["BR_HOME"]), scope={"include_unknown": True})

            self.assertEqual(routine.run(send=True, offline=True), 30)
            self.assertEqual(server.messages, [])


    # -- review fix T5 -------------------------------------------------------

    def test_13_a_step_that_cannot_be_imported_is_skipped_not_built(self):
        with temp_home() as home:
            self._prepare()
            with mock.patch.dict(
                routine.STEP_IMPL, {"pages": "brokerrights_no_such_module:step"}
            ):
                routine.run(send=False, offline=True)

            data = _newest_report(home)
            self.assertEqual(data["steps"]["pages"], {"skipped": "not built"})

    def test_14_a_non_br_error_in_preflight_is_recorded_and_fails_the_run(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            with mock.patch.dict(routine.STEP_IMPL, {"preflight": _boom}):
                code = routine.run(send=True, offline=True)

            self.assertEqual(code, 50)
            data = _newest_report(home)
            self.assertEqual(data["steps"]["preflight"], {"error": "boom"})

    # -- review fixes F4 + F8 ------------------------------------------------

    def test_15_a_blocking_step_that_cannot_be_imported_blocks_sending(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            with mock.patch.dict(
                routine.STEP_IMPL, {"ingest": "brokerrights_no_such_module:step"}
            ):
                code = routine.run(send=True, offline=True)

            self.assertEqual(code, 50)
            self.assertEqual(server.messages, [])
            data = _newest_report(home)
            self.assertIn("failed to import", data["steps"]["ingest"]["error"])
            self.assertEqual(
                data["steps"]["send"],
                {"skipped": "earlier step failed: ingest"},
            )

    def test_16_a_non_br_error_in_preflight_stops_the_run(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            with mock.patch.dict(routine.STEP_IMPL, {"preflight": _boom}):
                routine.run(send=True, offline=True)

            self.assertEqual(server.messages, [])
            data = _newest_report(home)
            self.assertEqual(data["steps"]["preflight"], {"error": "boom"})
            self.assertNotIn("send", data["steps"])
            self.assertNotIn("ingest", data["steps"])

    def test_17_auto_prints_the_scope_summary_and_reports_it(self):
        with temp_home() as home:
            self._prepare()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["auto", "--offline"])
            self.assertIn(code, (0, 10))
            self.assertIn("scope: eu=", out.getvalue())
            self.assertIn("international=", out.getvalue())

            scope = _newest_report(home)["scope"]
            self.assertEqual(scope["international"], "on")
            self.assertEqual(scope["groups"]["international"], 1)
            self.assertEqual(scope["excluded"]["scope"], 2)

    # -- review fix FIX12: a bad [scope] only id stops preflight --------------

    def test_18_a_bad_only_id_stops_preflight_for_dry_and_send_runs(self):
        for label, only, text in (
            ("unknown", ["no-such-broker"], "unknown broker id"),
            ("excluded", ["d-us-people-example"], "not eligible"),
        ):
            with self.subTest(case=label):
                with temp_home() as home:
                    server = self._fake_server()
                    self._prepare(server=server)
                    _write_config(home, scope={"only": only})

                    code = routine.run(send=False, offline=True)
                    self.assertEqual(code, 2)
                    self.assertEqual(list((home / "outbox").glob("*.eml")), [])

                    code = routine.run(send=True, offline=True)
                    self.assertEqual(code, 2)
                    self.assertEqual(server.messages, [])
                    data = _newest_report(home)
                    self.assertIn(text, data["steps"]["preflight"]["error"])
                    self.assertNotIn("plan_new", data["steps"])

    def test_19_a_valid_only_passes_preflight(self):
        with temp_home() as home:
            self._prepare()
            _write_config(home, scope={"only": ["d-fr-mkt-example"]})
            code = routine.run(send=False, offline=True)
            self.assertIn(code, (0, 10))
            data = _newest_report(home)
            self.assertNotIn("error", data["steps"]["preflight"])


if __name__ == "__main__":  # pragma: no cover - convenience
    unittest.main()
