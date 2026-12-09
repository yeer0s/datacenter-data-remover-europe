"""Tests for WP13: the follow-up engine (WP13a: ``handle_messages`` and the effect table)."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from brokerrights import (classify, cli, config, db, drafting, followup, inbound, paths, routine,
                          safety, subjects, tasks, util)
from brokerrights.errors import UsageError
from tools.fakesmtp import FakeSMTP
from tests import helpers

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replies"
RECEIPT = "2027-03-05"
MID_DAY = "T12:00:00Z"


class _FollowupBase(unittest.TestCase):
    """One home, one broker, one case with a sent access request and its deadline."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        person = helpers.person_at_terminal()
        person.__enter__()
        self.addCleanup(person.__exit__, None, None, None)
        paths.ensure_home()
        helpers.enable_test_mode(self.home)
        os.environ["BR_TODAY"] = "2027-04-10"
        safety.write_default_safety()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.cfg = config.load_config()
        self.cfg["mail"]["trusted_authserv_id"] = "mx.example.org"
        self.subject_id = subjects.add(
            self.conn, "me", "Pessoa Exemplo", "PT", ["person@example.org"])
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, language, "
            "first_seen, updated_at) VALUES ('d-pt-people-example', 'PT People', "
            "'[\"pt-people.example\"]', 'in_scope', 'test', 'en', ?, ?)", (now, now))
        self.old_contact = self._contact("dpo@pt-people.example", "dpo_email")
        self.case = self._case("BR-ABCDEFGH")
        self.request = self._request(self.case, "access", "BR-ABCDEFGH-01", "")
        self.deadline = self._deadline(self.case, self.request, "2027-04-05")
        self.out_mid = "<out1.BR-ABCDEFGH-01@example.org>"
        self.conn.execute(
            "INSERT INTO messages (direction, request_id, case_id, broker_id, message_id_hdr, "
            "received_at, size_bytes, created_at) VALUES ('out', ?, ?, 'd-pt-people-example', "
            "?, ?, 100, ?)", (self.request["id"], self.case["id"], self.out_mid, now, now))
        self.n = 0

    # -- builders -----------------------------------------------------------
    def _contact(self, value, kind):
        now = util.utcnow_iso()
        cur = self.conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, "
            "created_at, updated_at) VALUES ('d-pt-people-example', ?, ?, 'active', 'test', "
            "'own', ?, ?)", (kind, value, now, now))
        return cur.lastrowid

    def _case(self, ref, rnd=1):
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO cases (ref, subject_id, broker_id, round, stage, opened_at, "
            "updated_at) VALUES (?, ?, 'd-pt-people-example', ?, 'access_sent', ?, ?)",
            (ref, self.subject_id, rnd, now, now))
        return self.conn.execute("SELECT * FROM cases WHERE ref = ?", (ref,)).fetchone()

    def _request(self, case, kind, ref, parent, receipt=RECEIPT, rnd=1):
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, "
            "parent_ref, contact_id, language, template_id, template_sha256, state, sent_at, "
            "receipt_date, created_at, updated_at) VALUES (?, ?, ?, 'd-pt-people-example', ?, "
            "?, ?, ?, 'en', ?, 'x', 'sent', ?, ?, ?, ?)",
            (ref, case["id"], self.subject_id, kind, rnd, parent, self.old_contact,
             f"en/{kind}", now, receipt, now, now))
        return self.conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()

    def _deadline(self, case, request, due):
        now = util.utcnow_iso()
        cur = self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'statutory_response', ?, ?, "
            "'L03;E03', 'open', ?, ?)", (case["id"], request["id"], RECEIPT, due, now, now))
        return cur.lastrowid

    def _msg(self, cls, *, day="2027-04-01", needs_review=0, links=None, excerpt="excerpt"):
        self.n += 1
        now = util.utcnow_iso()
        cur = self.conn.execute(
            "INSERT INTO messages (direction, request_id, case_id, broker_id, message_id_hdr, "
            "received_at, size_bytes, match_method, classification, confidence, needs_review, "
            "excerpt, links_json, attachments_json, created_at) VALUES ('in', ?, ?, "
            "'d-pt-people-example', ?, ?, 100, 'in_reply_to', ?, 0.9, ?, ?, ?, '[]', ?)",
            (self.request["id"], self.case["id"], f"<in{self.n}@pt-people.example>",
             day + MID_DAY, cls, needs_review, excerpt, json.dumps(links or []), now))
        return cur.lastrowid

    def _ctx(self):
        return SimpleNamespace(
            conn=self.conn, cfg=self.cfg, safety=None, send=False,
            today=util.today_local(), run_id=None, results={}, warnings=[], network=False)

    def _rows(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def _requests(self, kind):
        return self._rows("SELECT * FROM requests WHERE kind = ? ORDER BY id", kind)

    def _case_now(self, case=None):
        case = case or self.case
        return self.conn.execute("SELECT * FROM cases WHERE id = ?", (case["id"],)).fetchone()

    def _tasks(self, kind, status="open"):
        return self._rows(
            "SELECT * FROM human_tasks WHERE kind = ? AND status = ? ORDER BY id", kind, status)

    def _ingest(self, raw):
        pk = inbound.ingest_raw(self.conn, self.cfg, raw, "test")
        self.assertIsNotNone(pk)
        classify.step(self._ctx())
        return pk

    def _reply_fixture(self, name, *replacements):
        raw = (FIXTURES / f"{name}.eml").read_bytes()
        for old, new in replacements:
            self.assertIn(old, raw)
            raw = raw.replace(old, new)
        return helpers.link_fixture(raw, self.out_mid, self.case["ref"])


class TestMessages(_FollowupBase):
    """WP13a: ``handle_messages`` (tests 3, 5, 6, 7, 8 and 13 of the plan)."""

    # -- test 3 ---------------------------------------------------------------
    def test_03_id_request_gets_one_reply_then_a_human(self):
        first = self._msg("id_request", day="2027-04-02")
        result = followup.handle_messages(self._ctx())
        self.assertEqual(result["applied"], 1)
        letters = self._requests("id_wall_reply")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["parent_ref"], "BR-ABCDEFGH-01")
        self.assertEqual(letters[0]["state"], "planned")
        self.assertEqual(letters[0]["contact_id"], self.old_contact)
        deadline = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(deadline["paused_from"], "2027-04-02")
        self.assertEqual(deadline["status"], "open")
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'id_demand'")), 1)
        self.assertIsNotNone(self._rows("SELECT handled_at FROM messages WHERE id = ?", first)[0][0])
        self.assertEqual(self._tasks("id_request"), [])

        self._msg("id_request", day="2027-04-05")
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._requests("id_wall_reply")), 1)
        self.assertEqual(len(self._tasks("id_request")), 1)
        case = self._case_now()
        self.assertEqual(case["stage"], "escalation_ready")
        self.assertEqual(case["stage_reason"], "id_wall")
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'id_demand'")), 2)

    # -- test 5 ---------------------------------------------------------------
    def test_05_data_provided_to_access_queues_one_erasure_objection(self):
        self._msg("data_provided")
        followup.handle_messages(self._ctx())
        letters = self._requests("erasure_objection")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["parent_ref"], "BR-ABCDEFGH-01")
        self.assertEqual(letters[0]["state"], "planned")
        case = self._case_now()
        self.assertEqual(case["stage"], "erasure_queued")
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'data_held'")), 1)
        self.assertEqual(
            self._rows("SELECT status FROM deadlines WHERE id = ?", self.deadline)[0][0], "met")

        # A second run has nothing to handle ...
        self.assertEqual(followup.handle_messages(self._ctx())["messages"], 0)
        # ... and even a forced re-handle hits the UNIQUE constraint, not a second letter.
        self.conn.execute("UPDATE messages SET handled_at = NULL")
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._requests("erasure_objection")), 1)

        # The domains a reply names, minus ours and the broker's, minus file names.
        names = followup.named_controllers(
            "We received it from data@other-broker.example and https://third.example/x; "
            "see export.csv or mail pt-people.example and person@example.org",
            exclude={"pt-people.example", "example.org"})
        self.assertEqual(names, ["other-broker.example", "third.example"])

    # -- test 6 ---------------------------------------------------------------
    def test_06_moved_same_domain_readdresses_other_domain_asks_a_human(self):
        # Other domain first: a task, no letter, the old address stays.
        other = self._reply_fixture(
            "moved_other_domain_en", (b"privacy@new-owner.example", b"privacy@other.example"))
        pk = self._ingest(other)
        row = self._rows("SELECT * FROM messages WHERE id = ?", pk)[0]
        self.assertEqual((row["classification"], row["needs_review"]), ("moved", 0))
        followup.handle_messages(self._ctx())
        self.assertEqual(self._requests("readdress"), [])
        tasks = self._tasks("new_address")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_key"], "BR-ABCDEFGH-01")
        self.assertEqual(
            self._rows("SELECT status FROM broker_contacts WHERE id = ?", self.old_contact)[0][0],
            "active")

        same = self._reply_fixture(
            "moved_same_domain_en",
            (b"From: Privacy Team <privacy@pt-people.example>",
             b"From: Privacy Team <noreply@pt-people.example>"),
            (b"dpo@pt-people.example", b"privacy@pt-people.example"))
        pk = self._ingest(same)
        row = self._rows("SELECT * FROM messages WHERE id = ?", pk)[0]
        self.assertEqual((row["classification"], row["needs_review"]), ("moved", 0))
        followup.handle_messages(self._ctx())
        letters = self._requests("readdress")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["parent_ref"], "BR-ABCDEFGH-01")
        new = self._rows(
            "SELECT * FROM broker_contacts WHERE value = 'privacy@pt-people.example'")[0]
        self.assertEqual((new["status"], new["source"], new["offdomain"]),
                         ("active", "reply:moved", 0))
        self.assertEqual(letters[0]["contact_id"], new["id"])
        self.assertEqual(
            self._rows("SELECT status FROM broker_contacts WHERE id = ?", self.old_contact)[0][0],
            "replaced")
        self.assertEqual(len(self._rows("SELECT 1 FROM list_health_events WHERE kind = 'moved'")), 1)

    # -- test 7 ---------------------------------------------------------------
    def test_07_extension_moves_the_deadline_only_when_in_time(self):
        self._msg("extension", day="2027-04-06")  # one day late: due 2027-04-05
        followup.handle_messages(self._ctx())
        deadline = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual((deadline["status"], deadline["due_date"]), ("open", "2027-04-05"))
        self.assertEqual(self._rows("SELECT 1 FROM deadlines WHERE kind = 'extended_response'"), [])
        self.assertEqual(self._case_now()["stage_reason"], "extension notice late")

        self._msg("extension", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self.assertEqual(
            self._rows("SELECT status FROM deadlines WHERE id = ?", self.deadline)[0][0],
            "cancelled")
        extended = self._rows("SELECT * FROM deadlines WHERE kind = 'extended_response'")
        self.assertEqual(len(extended), 1)
        self.assertEqual(extended[0]["due_date"], "2027-06-07")
        self.assertEqual(extended[0]["basis"], "L03;E05")
        self.assertEqual(extended[0]["status"], "open")
        self.assertEqual(extended[0]["request_id"], self.request["id"])

    # -- test 8 ---------------------------------------------------------------
    def test_08_review_then_effect(self):
        pk = self._msg("data_provided", needs_review=1)
        for _ in range(2):
            followup.handle_messages(self._ctx())
        tasks = self._tasks("review_reply")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_key"], str(pk))
        payload = json.loads(tasks[0]["payload_json"])
        self.assertEqual(
            (payload["message_id"], payload["class"], payload["confidence"]), (pk, "data_provided", 0.9))
        self.assertIn("excerpt", payload)
        self.assertIsNone(self._rows("SELECT handled_at FROM messages WHERE id = ?", pk)[0][0])
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._case_now()["stage"], "access_sent")

        with helpers.human_gate_passes():
            classify.cmd_set(SimpleNamespace(message_id=pk, cls="data_provided"))
        self.assertIsNone(self._rows("SELECT handled_at FROM messages WHERE id = ?", pk)[0][0])
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._requests("erasure_objection")), 1)
        self.assertIsNotNone(self._rows("SELECT handled_at FROM messages WHERE id = ?", pk)[0][0])
        self.assertEqual(self._tasks("review_reply"), [])
        done = self._tasks("review_reply", "done")
        self.assertEqual(len(done), 1)
        self.assertEqual(json.loads(done[0]["decision_json"]),
                         {"closed_by": "followup", "class": "data_provided"})

        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._requests("erasure_objection")), 1)
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'data_held'")), 1)

        # Two messages under review in one case are two open tasks.
        first = self._msg("no_data", needs_review=1)
        second = self._msg("refused", needs_review=1)
        followup.handle_messages(self._ctx())
        keys = sorted(t["task_key"] for t in self._tasks("review_reply"))
        self.assertEqual(keys, sorted([str(first), str(second)]))
        self.assertEqual(self._case_now()["stage"], "erasure_queued")

    # -- test 13 --------------------------------------------------------------
    def test_13_use_form_reply_payload(self):
        links = [
            {"url_defanged": "hxxps://pt-people[.]example/form", "host": "pt-people.example",
             "verdict": "same_site"},
            {"url_defanged": "hxxps://evil[.]example/x", "host": "evil.example",
             "verdict": "unsafe"},
        ]
        self._msg("use_form", links=links)
        followup.handle_messages(self._ctx())
        tasks = self._tasks("web_form")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_key"], "BR-ABCDEFGH-01")
        payload = json.loads(tasks[0]["payload_json"])
        self.assertEqual(payload["request_id"], self.request["id"])
        self.assertEqual(payload["kind"], "access")
        self.assertEqual(payload["origin"], "reply_redirect")
        self.assertEqual(payload["request_ref"], "BR-ABCDEFGH-01")
        self.assertEqual(payload["broker_id"], "d-pt-people-example")
        self.assertEqual([l["host"] for l in payload["links"]], ["pt-people.example"])
        self.assertEqual(len(payload["unsafe_links"]), 1)
        self.assertIn("warning", payload["unsafe_links"][0])
        self.assertNotIn("evil.example", json.dumps(payload["links"]))
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self.assertEqual(self._rows("SELECT 1 FROM requests WHERE kind <> 'access'"), [])


ACCESS_REF = "BR-ABCDEFGH-01"


class TestTime(_FollowupBase):
    """WP13b: ``handle_time`` and ``step`` (tests 1, 2, 4, 9, 10, 11 and 12 of the plan)."""

    def _today(self, day):
        os.environ["BR_TODAY"] = day

    def _step(self, day):
        self._today(day)
        return followup.step(self._ctx())

    def _window(self, reminder, start, due):
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'reminder_window', ?, ?, 'D13', "
            "'open', ?, ?)", (reminder["case_id"], reminder["id"], start, due, now, now))

    def _sent_reminder(self, parent_ref, receipt, due):
        reminder = self._request(self.case, "reminder", f"BR-ABCDEFGH-{9:02d}", parent_ref,
                                 receipt=receipt)
        self._window(reminder, receipt, due)
        return reminder

    def _deadline_row(self, kind):
        return self._rows("SELECT * FROM deadlines WHERE kind = ? ORDER BY id", kind)

    # -- test 1 ---------------------------------------------------------------
    def test_01_reminder_only_after_the_two_day_grace(self):
        self._step("2027-04-07")  # due 2027-04-05 + 2 days: not yet "after"
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE id = ?",
                                    self.deadline)[0][0], "open")

        result = self._step("2027-04-08")
        self.assertEqual(result["time"]["reminders"], 1)
        letters = self._requests("reminder")
        self.assertEqual(len(letters), 1)
        self.assertEqual((letters[0]["parent_ref"], letters[0]["state"]), (ACCESS_REF, "planned"))
        self.assertEqual(letters[0]["contact_id"], self.old_contact)
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE id = ?",
                                    self.deadline)[0][0], "missed")

        self._step("2027-04-09")
        self.assertEqual(len(self._requests("reminder")), 1)

    # -- test 2 ---------------------------------------------------------------
    def test_02_silence_after_the_reminder_escalates_and_queues_erasure(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self._step("2027-04-22")  # not past the window yet
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self.assertEqual(self._requests("erasure_objection"), [])

        self._step("2027-04-23")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]),
                         ("escalation_ready", "silence_access"))
        letters = self._requests("erasure_objection")
        self.assertEqual(len(letters), 1)
        self.assertEqual((letters[0]["parent_ref"], letters[0]["state"]), (ACCESS_REF, "planned"))
        silence = self._rows("SELECT * FROM incidents WHERE kind = 'silence'")
        self.assertEqual(len(silence), 1)
        self.assertEqual(silence[0]["source"], "deadline")

        self._step("2027-04-24")  # a second run changes nothing
        self.assertEqual(len(self._requests("erasure_objection")), 1)
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'silence'")), 1)

    # -- test 4 ---------------------------------------------------------------
    def test_04_no_data_closes_and_a_rescan_opens_round_two(self):
        self._msg("no_data", day="2027-04-02")
        self._step("2027-04-10")
        case = self._case_now()
        self.assertEqual(case["stage"], "closed_no_data")
        self.assertIsNotNone(case["closed_at"])
        rescan = self._deadline_row("rescan_due")
        self.assertEqual(len(rescan), 1)
        self.assertEqual(rescan[0]["due_date"], "2028-04-10")
        self.assertEqual(rescan[0]["status"], "open")

        self._step("2028-04-09")
        self.assertEqual(self._rows("SELECT 1 FROM cases WHERE round = 2"), [])

        result = self._step("2028-04-10")
        self.assertEqual(result["time"]["rescans"], 1)
        new = self._rows("SELECT * FROM cases WHERE round = 2")
        self.assertEqual(len(new), 1)
        self.assertEqual((new[0]["stage"], new[0]["broker_id"], new[0]["subject_id"]),
                         ("new", "d-pt-people-example", self.subject_id))
        access = self._rows("SELECT * FROM requests WHERE case_id = ?", new[0]["id"])
        self.assertEqual(len(access), 1)
        self.assertEqual((access[0]["kind"], access[0]["state"], access[0]["round"]),
                         ("access", "planned", 2))
        self.assertEqual(self._deadline_row("rescan_due")[0]["status"], "met")

        self._step("2028-04-11")
        self.assertEqual(len(self._rows("SELECT 1 FROM cases WHERE round = 2")), 1)

    def test_04b_rescan_skips_an_address_another_broker_already_has(self):
        self._msg("no_data", day="2027-04-02")
        self._step("2027-04-10")
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, language, "
            "first_seen, updated_at) VALUES ('d-twin-example', 'Twin', "
            "'[\"pt-people.example\"]', 'in_scope', 'test', 'en', ?, ?)", (now, now))
        twin = self.conn.execute(
            "INSERT INTO cases (ref, subject_id, broker_id, round, stage, opened_at, updated_at) "
            "VALUES ('BR-TWINTWIN', ?, 'd-twin-example', 1, 'access_sent', ?, ?)",
            (self.subject_id, now, now)).lastrowid
        self.conn.execute(
            "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, parent_ref, "
            "contact_id, language, template_id, template_sha256, state, created_at, updated_at) "
            "VALUES ('BR-TWINTWIN-01', ?, ?, 'd-twin-example', 'access', 1, '', ?, 'en', "
            "'en/access', 'x', 'sent', ?, ?)", (twin, self.subject_id, self.old_contact, now, now))
        self._step("2028-04-10")
        self.assertEqual(self._rows("SELECT 1 FROM cases WHERE round = 2"), [])
        self.assertEqual(self._deadline_row("rescan_due")[0]["status"], "cancelled")
        self.assertEqual(self._case_now()["stage_reason"],
                         "rescan skipped: shared address with d-twin-example")

    # -- test 9 ---------------------------------------------------------------
    def test_09_automatic_letters_are_exactly_the_listed_kinds(self):
        source = (Path(followup.__file__)).read_text(encoding="utf-8")
        self.assertNotIn("INSERT INTO requests", source)
        tree = ast.parse(source)
        kinds, calls = set(), 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name != "insert_planned":
                continue
            calls += 1
            keyword = [k for k in node.keywords if k.arg == "kind"]
            self.assertEqual(len(keyword), 1, "insert_planned must pass kind=")
            self.assertIsInstance(keyword[0].value, ast.Constant)
            self.assertIsInstance(keyword[0].value.value, str)
            kinds.add(keyword[0].value.value)
        self.assertGreater(calls, 0)
        self.assertEqual(
            kinds, {"erasure_objection", "reminder", "id_wall_reply", "readdress", "access"})

    # -- test 10 --------------------------------------------------------------
    def test_10_silence_after_an_extension_counts_from_the_extended_date(self):
        self._msg("extension", day="2027-04-01")
        self._step("2027-04-10")
        extended = self._deadline_row("extended_response")
        self.assertEqual((extended[0]["due_date"], extended[0]["status"]),
                         ("2027-06-07", "open"))

        self._step("2027-06-09")
        self.assertEqual(self._requests("reminder"), [])
        self._step("2027-06-10")
        letters = self._requests("reminder")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["parent_ref"], ACCESS_REF)
        missed = self._deadline_row("extended_response")[0]
        self.assertEqual((missed["status"], missed["due_date"]), ("missed", "2027-06-07"))

        # The reminder goes out on 2027-06-10; its 14-day window ends 2027-06-24.
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-06-10' "
                          "WHERE kind = 'reminder'")
        reminder = self._requests("reminder")[0]
        self._window(reminder, "2027-06-10", "2027-06-24")
        self._step("2027-06-24")
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self._step("2027-06-25")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]),
                         ("escalation_ready", "silence_access"))
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    # -- test 11 --------------------------------------------------------------
    def test_11_a_reply_under_review_does_not_hold_back_the_reminder(self):
        self._msg("no_data", day="2027-03-20", needs_review=1)
        self._step("2027-04-08")
        reminders = self._requests("reminder")
        self.assertEqual([r["parent_ref"] for r in reminders], [ACCESS_REF])
        self.assertEqual(len(self._tasks("review_reply")), 1)
        self.assertEqual(self._case_now()["stage"], "access_sent")

        # The same reply, already reviewed (a second round so the case is free to build).
        case2 = self._case("BR-BBBBBBBB", rnd=2)
        request2 = self._request(case2, "access", "BR-BBBBBBBB-01", "", rnd=2)
        self._deadline(case2, request2, "2027-04-05")
        self.case, self.request = case2, request2
        self._msg("no_data", day="2027-03-20", needs_review=0)
        self._step("2027-04-08")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [ACCESS_REF])
        self.assertEqual(self._case_now(case2)["stage"], "closed_no_data")

    # -- F3 ---------------------------------------------------------------------
    def test_13_a_reply_before_the_request_left_does_not_answer_it(self):
        self.conn.execute("UPDATE deadlines SET status = 'met'")
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF,
                                receipt="2027-03-06")
        # The access reply arrived on the day the erasure letter left, but before it.
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z' WHERE id = ?",
                          (erasure["id"],))
        self._msg("data_provided", day="2027-03-06")  # 2027-03-06T12:00:00Z
        self._deadline(self.case, erasure, "2027-04-06")
        self._step("2027-04-09")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")],
                         ["BR-ABCDEFGH-02"])
        # A reply after the letter left does answer it.
        self.conn.execute("UPDATE messages SET received_at = '2027-03-06T16:00:00Z'")
        erasure = self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                    (erasure["id"],)).fetchone()
        self.assertTrue(followup._substantive_reply(self.conn, int(self.case["id"]), erasure))

    # -- test 12 --------------------------------------------------------------
    def test_12_silence_after_an_erasure_reminder_escalates_without_a_new_letter(self):
        self.conn.execute("UPDATE deadlines SET status = 'met'")
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF,
                                receipt="2027-03-06")
        self._sent_reminder(erasure["ref"], "2027-04-09", "2027-04-23")
        self._step("2027-04-23")
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self._step("2027-04-24")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]),
                         ("escalation_ready", "silence_erasure"))
        self.assertEqual([r["ref"] for r in self._requests("erasure_objection")],
                         ["BR-ABCDEFGH-02"])
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'silence'")), 1)


class TestTimeResume(_FollowupBase):
    """Pause and resume of the response deadline (WP13b step 1)."""

    def test_id_wall_reply_sent_resumes_the_deadline_with_the_paused_days(self):
        self._msg("id_request", day="2027-04-02")
        os.environ["BR_TODAY"] = "2027-04-03"
        followup.step(self._ctx())
        letter = self._requests("id_wall_reply")[0]
        paused = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(paused["paused_from"], "2027-04-02")

        followup.step(self._ctx())  # not sent yet: still paused
        self.assertEqual(
            self._rows("SELECT paused_from FROM deadlines WHERE id = ?", self.deadline)[0][0],
            "2027-04-02")
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-06' "
                          "WHERE id = ?", (letter["id"],))
        followup.step(self._ctx())
        resumed = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual((resumed["paused_from"], resumed["paused_days"]), (None, 4))
        self.assertEqual(resumed["due_date"], "2027-04-09")  # 04-05 + 4 days, a Friday


class TestEraseDraft(_FollowupBase):
    """FIX11: ``[routine] draft_erasure_on_silence`` and ``cases release-erasure``."""

    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder

    def _silence(self, *, draft):
        self.cfg["routine"]["draft_erasure_on_silence"] = draft
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        os.environ["BR_TODAY"] = "2027-04-23"
        followup.step(self._ctx())

    def _run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        self.addCleanup(cli._close_logging)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(list(argv))

    def _draft_tasks(self, status="open"):
        return [t for t in self._tasks("erasure_draft", status) if t["task_key"].startswith("erasure_draft:")]

    def test_01_setting_off_queues_the_letter_as_before(self):
        self.assertFalse(config.load_config()["routine"]["draft_erasure_on_silence"])
        self._silence(draft=False)
        self.assertEqual(len(self._requests("erasure_objection")), 1)
        self.assertEqual(self._draft_tasks(), [])
        self.assertFalse((self.home / "outbox" / "drafts").exists())

    def test_02_setting_on_writes_a_draft_and_a_task_and_queues_nothing(self):
        self._silence(draft=True)
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        self.assertEqual(len(self._rows("SELECT 1 FROM incidents WHERE kind = 'silence'")), 1)
        self.assertEqual(self._requests("erasure_objection"), [])
        draft = self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml"
        self.assertTrue(draft.is_file())
        self.assertIn(b"dpo@pt-people.example", draft.read_bytes())
        tasks = self._draft_tasks()
        self.assertEqual(len(tasks), 1)
        payload = json.loads(tasks[0]["payload_json"])
        self.assertEqual((payload["broker"], payload["draft_path"]), ("PT People", str(draft)))
        self.assertEqual(
            self._rows("SELECT status FROM deadlines WHERE kind = 'reminder_window'")[0][0], "missed")

    def test_03_release_is_human_only_and_needs_an_open_draft(self):
        self._silence(draft=True)
        os.environ["BR_AGENT"] = "1"
        self.addCleanup(os.environ.pop, "BR_AGENT", None)
        self.assertEqual(self._run_cli("cases", "release-erasure", "BR-ABCDEFGH"), 30)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(len(self._draft_tasks()), 1)
        os.environ.pop("BR_AGENT")
        # Without BR_AGENT the gate still wants a TTY and the typed word.
        self.assertEqual(self._run_cli("cases", "release-erasure", "BR-ABCDEFGH"), 30)
        self.assertEqual(self._requests("erasure_objection"), [])
        # A case with no open draft is refused.
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("cases", "release-erasure", "BR-NOPE"), 2)

    def test_04_release_plans_the_letter_and_closes_the_task(self):
        self._silence(draft=True)
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("cases", "release-erasure", "BR-ABCDEFGH"), 0)
            self.assertEqual(self._run_cli("cases", "release-erasure", "BR-ABCDEFGH"), 2)
        letters = self._requests("erasure_objection")
        self.assertEqual(len(letters), 1)
        self.assertEqual((letters[0]["parent_ref"], letters[0]["state"]), (ACCESS_REF, "planned"))
        self.assertEqual(self._draft_tasks(), [])
        self.assertEqual(len(self._draft_tasks("done")), 1)

    def test_05_auto_send_sends_nothing_until_release_then_sends_once(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        # The setting is part of the consent pin: turn it on before consent is recorded.
        cfg_path = self.home / paths.CONFIG_NAME
        text = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        self.assertIn("draft_erasure_on_silence = false", text)
        cfg_path.write_text(text.replace("draft_erasure_on_silence = false",
                                         "draft_erasure_on_silence = true"), encoding="utf-8")
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        os.environ["BR_TODAY"] = "2027-04-23"

        routine.run(send=True, offline=True)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(len(self._draft_tasks()), 1)
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        before = len(server.messages)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before)

        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("cases", "release-erasure", "BR-ABCDEFGH"), 0)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before + 1)
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "sent")
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before + 1)

    def test_06_a_late_data_reply_follows_the_draft_setting(self):
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self._msg("data_provided")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(len(self._draft_tasks()), 1)
        self.assertTrue((self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml").is_file())
        self.assertNotEqual(self._case_now()["stage"], "erasure_queued")
        # A second late reply while the draft is open creates no second draft.
        self._msg("data_provided", day="2027-04-02")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(len(self._draft_tasks()), 1)

    def test_07_release_with_a_letter_already_queued_says_nothing_new_was_queued(self):
        self._silence(draft=True)
        conn = self.conn
        broker = conn.execute("SELECT * FROM brokers WHERE id = 'd-pt-people-example'").fetchone()
        routine.insert_planned(
            conn, case_row=self._case_now(), broker_row=broker, kind="erasure_objection",
            parent_ref=ACCESS_REF, contact_id=self.old_contact, dry=True)
        conn.commit()
        out = io.StringIO()
        self.addCleanup(cli._close_logging)
        with helpers.human_gate_passes(), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["cases", "release-erasure", "BR-ABCDEFGH"])
        self.assertEqual(code, 0)
        self.assertNotIn("letter queued", out.getvalue())
        self.assertIn("nothing new was queued", out.getvalue())
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    def _release(self):
        out = io.StringIO()
        self.addCleanup(cli._close_logging)
        with helpers.human_gate_passes(), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["cases", "release-erasure", "BR-ABCDEFGH"])
        return code, out.getvalue()

    def test_08_the_task_has_its_own_kind_and_its_hint_names_release_erasure(self):
        self._silence(draft=True)
        self.assertEqual(self._tasks("more_info"), [])
        task = self._draft_tasks()[0]
        shown = tasks._task_summary(self.conn, task, util.today_local())
        self.assertIn("cases release-erasure BR-ABCDEFGH", shown["done_command"])
        self.assertNotIn("answered_by_human", shown["done_command"])
        with self.assertRaises(UsageError):
            tasks.done(self.conn, int(task["id"]), outcome="answered_by_human")
        self.assertEqual(len(self._draft_tasks()), 1)  # still open, still releasable
        code, _ = self._release()
        self.assertEqual(code, 0)
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    def test_09_a_discard_closes_the_draft_and_queues_nothing(self):
        self._silence(draft=True)
        task = self._draft_tasks()[0]
        tasks.done(self.conn, int(task["id"]), outcome="discarded")
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._draft_tasks(), [])

    def test_10_a_contact_change_after_the_draft_makes_release_refuse_and_redraft(self):
        self._silence(draft=True)
        first = self._draft_tasks()[0]
        self.conn.execute("UPDATE broker_contacts SET status = 'dead' WHERE id = ?",
                          (self.old_contact,))
        self._contact("privacy@pt-people.example", "privacy_email")
        self.conn.commit()
        code, _ = self._release()
        self.assertEqual(code, 2)
        self.assertEqual(self._requests("erasure_objection"), [])  # nothing was queued
        self.assertEqual(self._rows("SELECT status FROM human_tasks WHERE id = ?",
                                    first["id"])[0][0], "done")
        redrafted = self._draft_tasks()
        self.assertEqual(len(redrafted), 1)
        self.assertEqual(json.loads(redrafted[0]["payload_json"])["to"],
                         "privacy@pt-people.example")
        draft = self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml"
        self.assertIn(b"privacy@pt-people.example", draft.read_bytes())
        # The person has now read the new draft: releasing it works.
        code, _ = self._release()
        self.assertEqual(code, 0)
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    def test_11_an_unchanged_draft_is_sent_with_the_same_recipient_reference_and_body(self):
        self._silence(draft=True)
        payload = json.loads(self._draft_tasks()[0]["payload_json"])
        draft = (self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml").read_bytes()
        self.assertEqual(payload["letter_ref"], "BR-ABCDEFGH-03")  # access, reminder, this one
        self.assertIn(b"BR-ABCDEFGH-03", draft)
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter = self._requests("erasure_objection")[0]
        self.assertEqual(letter["ref"], payload["letter_ref"])
        contact = self._rows("SELECT value FROM broker_contacts WHERE id = ?",
                             letter["contact_id"])[0][0]
        self.assertEqual(contact, payload["to"])
        _, body = drafting.render(self.conn, dict(letter), dry=True)
        today = drafting.format_date(util.today_local(), letter["language"])
        self.assertEqual(
            util.sha256_hex(body.replace(today, "<today>").encode("utf-8")), payload["body_sha256"])

    def test_12_queued_is_printed_only_when_a_row_was_planned(self):
        self._silence(draft=True)
        code, text = self._release()
        self.assertEqual(code, 0)
        self.assertIn("erasure letter queued", text)
        self.assertNotIn("nothing new was queued", text)


if __name__ == "__main__":
    unittest.main()
