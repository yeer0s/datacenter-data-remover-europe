"""Tests for WP09: the ``auto`` routine and the run report.

WP09a builds ``report.py`` (``TestReport``).  WP09b adds ``routine.py`` and
extends this file with ``TestRoutine``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import smtplib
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
    scheduler,
    subjects,
    util,
)

from tools.fakesmtp import FakeSMTP

from .helpers import clean_env, make_send_ready, person_at_terminal


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "brokers.fixture.jsonl"


@contextlib.contextmanager
def temp_home(**env):
    """A fresh home folder and a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home), **env), person_at_terminal():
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
                    data["receipts"],
                    {"rows": 0, "chain_rows": 0, "head": receipts.GENESIS},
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

            # FIX43: a dry run works in a throwaway copy of the database, so what it
            # planned is read from its report; the real database stays as it was.
            plan = _newest_report(home)["steps"]["plan_new"]
            self.assertEqual(plan["form_tasks"], 1)
            self.assertEqual(plan["cases"], 6)
            planned = {item["broker_id"]: item for item in plan["planned"]}
            self.assertEqual(
                set(planned),
                {
                    "d-pt-people-example",
                    "d-es-lists-example",
                    "d-de-adr-example",
                    "d-fr-mkt-example",
                    "d-bounce-broker-example",
                    "d-uk-search-example",
                },
            )
            self.assertEqual(len(plan["planned"]), 6)
            # The form broker waits for a person; every other one is a planned access request.
            self.assertEqual(planned["d-fr-mkt-example"]["state"], "form_pending")
            self.assertEqual(planned["d-fr-mkt-example"]["kind"], "access")
            for broker_id, item in planned.items():
                self.assertEqual(item["kind"], "access", broker_id)
                if broker_id != "d-fr-mkt-example":
                    self.assertEqual(item["state"], "planned", broker_id)
            # Out of scope, unknown scope and the shared-address alias get no case.
            for absent in ("d-us-people-example", "d-unknown-example", "d-pt-alias-example"):
                self.assertNotIn(absent, planned)
            self.assertEqual(
                [item["broker_id"] for item in plan["shared_address_skips"]],
                ["d-pt-alias-example"],
            )
            with database() as conn:
                for table in ("cases", "requests", "human_tasks", "messages"):
                    self.assertEqual(
                        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                        0, table)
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
                case_count = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]

            # FIX43: the dry run leaves no state, so a second one plans the same again
            # (new letters in the dry outbox) and the database is still untouched.
            self.assertEqual(routine.run(send=False), 10)

            with database() as conn:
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

    def test_fix143_a_first_letter_the_scope_cancelled_is_planned_again_when_the_broker_is_back(self):
        """I11: the first request of a case that never sent a letter is cancelled at send time while its broker is out
        of scope; nothing planned it again, so the case sat in ``new`` for good."""
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            self.assertEqual(routine.run(send=True, offline=True), 10)
            self.assertEqual(len(server.messages), 4)
            broker = "d-es-lists-example"  # not the pt-people address, which the alias broker shares
            with database() as conn:  # the state the send-time scope check leaves: first request cancelled, case in new
                request = conn.execute("SELECT * FROM requests WHERE broker_id = ?", (broker,)).fetchone()
                for table in ("deadlines", "messages", "actions"):
                    conn.execute(f"DELETE FROM {table} WHERE request_id = ?", (request["id"],))
                conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ?, sent_at = NULL, "
                             "receipt_date = NULL WHERE id = ?", (routine.SCOPE_CANCELLED, request["id"]))
                conn.execute("UPDATE cases SET stage = 'new' WHERE id = ?", (request["case_id"],))
                conn.commit()
            self.assertEqual(routine.run(send=True, offline=True), 10)
            with database() as conn:
                after = conn.execute("SELECT state, state_reason FROM requests WHERE broker_id = ?", (broker,)).fetchone()
                stage = conn.execute("SELECT stage FROM cases WHERE broker_id = ?", (broker,)).fetchone()[0]
            self.assertEqual(tuple(after), ("sent", None))
            self.assertEqual(stage, "access_sent")
            self.assertEqual(len(server.messages), 5)

    def test_fix143_a_first_letter_the_person_cancelled_is_not_planned_again(self):
        with temp_home() as home:
            server = self._fake_server()
            self._prepare(server=server)
            self.assertEqual(routine.run(send=True, offline=True), 10)
            broker = "d-es-lists-example"  # not the pt-people address, which the alias broker shares
            with database() as conn:
                request = conn.execute("SELECT * FROM requests WHERE broker_id = ?", (broker,)).fetchone()
                for table in ("deadlines", "messages", "actions"):
                    conn.execute(f"DELETE FROM {table} WHERE request_id = ?", (request["id"],))
                conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ?, sent_at = NULL, "
                             "receipt_date = NULL WHERE id = ?", ("cancelled by a person (cases cancel-pending)", request["id"]))
                conn.execute("UPDATE cases SET stage = 'new' WHERE id = ?", (request["case_id"],))
                conn.commit()
            self.assertEqual(routine.run(send=True, offline=True), 10)
            with database() as conn:
                state = conn.execute("SELECT state FROM requests WHERE broker_id = ?", (broker,)).fetchone()[0]
            self.assertEqual(state, "cancelled")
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

    def test_17b_auto_lists_unclassified_brokers_and_the_classify_command(self):
        with temp_home():
            self._prepare()
            with database() as conn:
                conn.execute(
                    "INSERT INTO brokers (id, name, domains_json, country, scope, "
                    "scope_reason, categories_json, enabled, first_seen, updated_at) "
                    "VALUES ('d-nocountry-example', 'No Country', '[\"nocountry.example\"]', "
                    "NULL, 'in_scope', 'test row', '[]', 1, '2026-01-01T00:00:00Z', "
                    "'2026-01-01T00:00:00Z')"
                )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["auto", "--offline"])
            text = out.getvalue()
            self.assertIn("d-nocountry-example", text)
            self.assertIn(
                "python -m brokerrights brokers include <id> --country <CC>", text
            )

    # -- review fix FIX12: a bad [scope] only id stops preflight --------------

    def test_18_a_bad_only_id_skips_only_that_broker_not_the_run(self):
        for label, only, text in (
            ("unknown", ["no-such-broker"], "unknown broker id"),
            ("excluded", ["d-us-people-example"], "not eligible"),
        ):
            with self.subTest(case=label):
                with temp_home() as home:
                    server = self._fake_server()
                    self._prepare(server=server)
                    _write_config(home, scope={"only": only + ["d-fr-mkt-example"]})

                    code = routine.run(send=False, offline=True)
                    self.assertNotEqual(code, 2)
                    data = _newest_report(home)
                    self.assertNotIn("error", data["steps"]["preflight"])
                    self.assertIn("plan_new", data["steps"])
                    # The bad id is reported by name ...
                    self.assertTrue(
                        any(text in item and only[0] in item for item in data["warnings"]),
                        data["warnings"],
                    )
                    # ... and the valid broker beside it still proceeds.
                    # FIX43: read what the dry run planned from its report, not the database.
                    plan = data["steps"]["plan_new"]
                    self.assertEqual(plan["cases"], 1)
                    self.assertEqual(
                        plan["planned"],
                        [{"broker_id": "d-fr-mkt-example", "kind": "access",
                          "state": "form_pending"}],
                    )
                    self.assertEqual(plan["form_tasks"], 1)

    def test_19_a_valid_only_passes_preflight(self):
        with temp_home() as home:
            self._prepare()
            _write_config(home, scope={"only": ["d-fr-mkt-example"]})
            code = routine.run(send=False, offline=True)
            self.assertIn(code, (0, 10))
            data = _newest_report(home)
            self.assertNotIn("error", data["steps"]["preflight"])


class TestSendProof(unittest.TestCase):
    """FIX29: a real send needs a person at a terminal or the scheduler token."""

    TOKEN = "scheduler-token-value-for-tests"

    def setUp(self):
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        tmp = self._stack.enter_context(tempfile.TemporaryDirectory())
        self.home = Path(tmp) / "home"
        self._stack.enter_context(clean_env(BR_HOME=str(self.home)))
        self.server = FakeSMTP()
        self.server.start()
        self.addCleanup(self.server.stop)
        _init_home()
        conn = db.connect()
        try:
            db.migrate(conn)
            _seed_fixture(conn)
            _add_subject(conn)
            make_send_ready(conn, self.home, self.server.port, lock=False)
            scheduler.install_token(conn, self.TOKEN)
        finally:
            conn.close()
        self.token_file = self.home / "scheduler.token"

    def _auto_send(self, **env):
        """Run ``auto --send`` with no terminal; return (code, smtp connection count)."""
        with mock.patch.dict(os.environ, env):
            with mock.patch("smtplib.SMTP", wraps=smtplib.SMTP) as plain, \
                    mock.patch("smtplib.SMTP_SSL", wraps=smtplib.SMTP_SSL) as secure, \
                    contextlib.redirect_stdout(io.StringIO()):
                code = routine.run(send=True, offline=True)
        return code, plain.call_count + secure.call_count

    def _status(self, **env):
        with mock.patch.dict(os.environ, env):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                cli.main(["status", "--json"])
        return buffer.getvalue()

    def test_01_no_terminal_and_no_token_is_refused_before_smtp(self):
        code, connections = self._auto_send()
        self.assertEqual(code, 30)
        self.assertEqual(connections, 0)
        self.assertEqual(self.server.messages, [])
        text = self._status()
        self.assertEqual(json.loads(text)["data"]["send_proof"], "none")

    def test_02_a_wrong_token_is_refused(self):
        self.token_file.write_bytes(b"not-the-installed-token")
        code, connections = self._auto_send(BR_SCHEDULER_TOKEN_FILE=str(self.token_file))
        self.assertEqual(code, 30)
        self.assertEqual(connections, 0)
        self.assertEqual(self.server.messages, [])

    def test_03_the_right_token_sends(self):
        env = {"BR_SCHEDULER_TOKEN_FILE": str(self.token_file)}
        code, connections = self._auto_send(**env)
        self.assertEqual(code, 10)
        self.assertGreater(connections, 0)
        self.assertEqual(len(self.server.messages), 4)
        text = self._status(**env)
        self.assertEqual(json.loads(text)["data"]["send_proof"], "scheduler")
        self.assertNotIn(self.TOKEN, text)
        self.assertNotIn(str(self.token_file), text)

    def test_04_a_valid_token_under_br_agent_is_refused(self):
        env = {"BR_SCHEDULER_TOKEN_FILE": str(self.token_file), "BR_AGENT": "1"}
        code, connections = self._auto_send(**env)
        self.assertEqual(code, 30)
        self.assertEqual(connections, 0)
        self.assertEqual(self.server.messages, [])
        self.assertEqual(json.loads(self._status(**env))["data"]["send_proof"], "none")

    def test_05_a_person_at_a_terminal_sends_without_a_token(self):
        with person_at_terminal():
            code, connections = self._auto_send()
            text = self._status()
        self.assertEqual(code, 10)
        self.assertGreater(connections, 0)
        self.assertEqual(len(self.server.messages), 4)
        self.assertEqual(json.loads(text)["data"]["send_proof"], "person")

    def test_06_a_missing_token_file_is_refused(self):
        missing = self.home / "gone.token"
        code, connections = self._auto_send(BR_SCHEDULER_TOKEN_FILE=str(missing))
        self.assertEqual(code, 30)
        self.assertEqual(connections, 0)
        self.assertEqual(self.server.messages, [])
        text = self._status(BR_SCHEDULER_TOKEN_FILE=str(missing))
        self.assertEqual(json.loads(text)["data"]["send_proof"], "none")
        self.assertNotIn(str(missing), text)


if __name__ == "__main__":  # pragma: no cover - convenience
    unittest.main()
