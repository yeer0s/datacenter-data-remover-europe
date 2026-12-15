"""Tests for WP13: the follow-up engine (WP13a: ``handle_messages`` and the effect table)."""

from __future__ import annotations

import ast
import contextlib
import datetime as _dt
import email
import email.policy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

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
            "country, first_seen, updated_at) VALUES ('d-pt-people-example', 'PT People', "
            "'[\"pt-people.example\"]', 'in_scope', 'test', 'en', 'PT', ?, ?)", (now, now))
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

    # -- FIX86: a reply to the reminder answers the access request ----------------
    def _reply_to_reminder(self, cls):
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-R1", "BR-ABCDEFGH-01")
        msg = self._msg(cls, day="2027-04-12")
        self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?",
                          (reminder["id"], msg))
        followup.handle_messages(self._ctx())

    def test_fix86_data_in_reply_to_the_reminder_plans_the_erasure(self):
        self._reply_to_reminder("data_provided")
        letters = self._requests("erasure_objection")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["parent_ref"], "BR-ABCDEFGH-01")
        self.assertEqual(letters[0]["state"], "planned")
        self.assertEqual(self._case_now()["stage"], "erasure_queued")

    def test_fix86_a_refusal_in_reply_to_the_reminder_escalates(self):
        self._reply_to_reminder("refused")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "refusal"))

    def test_fix86_no_data_in_reply_to_the_reminder_closes_the_case(self):
        self._reply_to_reminder("no_data")
        self.assertEqual(self._case_now()["stage"], "closed_no_data")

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
            "country, first_seen, updated_at) VALUES ('d-twin-example', 'Twin', "
            "'[\"pt-people.example\"]', 'in_scope', 'test', 'en', 'PT', ?, ?)", (now, now))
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

    def test_14_a_paused_case_shows_a_past_due_statutory_deadline_as_missed(self):
        # FIX48 C: held cases send nothing, but the statutory date still passed.
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'rescan_due', ?, '2027-04-01', "
            "'ours', 'open', ?, ?)",
            (self.case["id"], self.request["id"], RECEIPT, now, now))
        held = ({int(self.case["id"])},
                {"paused": [], "would_pause": [], "resumed": [], "would_resume": []})
        with mock.patch.object(followup, "_scope_pauses", return_value=held):
            self._step("2027-04-08")
        statutory = self._rows("SELECT status, due_date FROM deadlines WHERE id = ?",
                               self.deadline)[0]
        self.assertEqual(tuple(statutory), ("missed", "2027-04-05"))  # original date kept
        self.assertEqual(self._requests("reminder"), [])  # nothing is sent while paused
        self.assertEqual(self._deadline_row("rescan_due")[0]["status"], "open")  # ours stays open

    def _send_step(self, day):
        self._today(day)
        ctx = self._ctx()
        ctx.send = True  # a real run: a dry run only reports the pause
        return followup.step(ctx)

    def _pause_across_the_date_then_resume(self, kind):
        # FIX49: disable 04-01, the statutory date passes on 04-05, re-enable, then steps.
        if kind != "statutory_response":
            self.conn.execute("UPDATE deadlines SET kind = ?, due_date = '2027-04-05'", (kind,))
        self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-10")
        self.assertIsNotNone(self._case_now()["paused_at"])
        shown = self._rows("SELECT status, due_date FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(tuple(shown), ("missed", "2027-04-05"))  # recorded, original date
        self.conn.execute("UPDATE brokers SET enabled = 1 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-20")
        self.assertIsNone(self._case_now()["paused_at"])

    def test_14b_a_resumed_case_still_gets_its_reminder_then_its_escalation(self):
        self._pause_across_the_date_then_resume("statutory_response")
        letters = self._requests("reminder")
        self.assertEqual([r["parent_ref"] for r in letters], [ACCESS_REF])
        shown = self._rows("SELECT status, due_date FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(tuple(shown), ("missed", "2027-04-05"))  # the date never moved
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-20' "
                          "WHERE kind = 'reminder'")
        self._window(letters[0], "2027-04-20", "2027-05-04")
        self._step("2027-05-30")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]),
                         ("escalation_ready", "silence_access"))
        self.assertEqual(len(self._requests("reminder")), 1)  # one reminder only

    def test_14c_the_same_holds_for_an_extended_response_deadline(self):
        self._pause_across_the_date_then_resume("extended_response")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [ACCESS_REF])
        reminder = self._requests("reminder")[0]
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-20' "
                          "WHERE id = ?", (reminder["id"],))
        self._window(reminder, "2027-04-20", "2027-05-04")
        self._step("2027-09-30")
        self.assertEqual(self._case_now()["stage"], "escalation_ready")

    def test_14d_a_reminded_case_is_not_reopened_by_a_resume(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-10")
        self.conn.execute("UPDATE brokers SET enabled = 1 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-12")
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")
        self.assertEqual(len(self._requests("reminder")), 1)
        # The planner would also drop a duplicate letter, so ask the guard itself: a reminder
        # of any state means no held reminder is owed.
        missed = self._deadline_row("statutory_response")[0]
        self.assertFalse(followup._held_reminder_due(self.conn, missed),
                         "a case that already has a reminder still owes a held one")

    def _held_missed_then_resume(self, before_resume=None):
        # disable 04-01, the date passes (recorded missed on 04-10), optional change, re-enable.
        self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-01")
        self._send_step("2027-04-10")
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")
        if before_resume is not None:
            before_resume()
        self.conn.execute("UPDATE brokers SET enabled = 1 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-20")
        self.assertIsNone(self._case_now()["paused_at"])

    def test_fix55_s1_a_form_completed_during_the_pause_supersedes_the_missed_date(self):
        self._msg("use_form", day="2027-03-20")
        self._send_step("2027-03-20")
        form = self._tasks("web_form")[0]

        def complete_form():
            tasks._fx_web_form(self.conn, form, json.loads(form["payload_json"]), "submitted",
                               _dt.date(2027, 4, 15))

        self._held_missed_then_resume(complete_form)
        fresh = self._rows("SELECT status, due_date FROM deadlines WHERE kind = "
                           "'statutory_response' ORDER BY id")
        self.assertEqual(tuple(fresh[0]), ("missed", "2027-04-05"))  # stays missed for ever
        self.assertEqual(fresh[-1]["status"], "open")
        self.assertEqual(fresh[-1]["due_date"], "2027-05-17")
        self._send_step("2027-05-05")
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")

    def test_fix55_a_newer_open_deadline_for_the_request_supersedes_the_held_reminder(self):
        def newer():
            now = util.utcnow_iso()
            self.conn.execute(
                "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
                "status, created_at, updated_at) VALUES (?, ?, 'statutory_response', "
                "'2027-04-15', '2027-05-17', 'x', 'open', ?, ?)",
                (self.case["id"], self.request["id"], now, now))

        self._held_missed_then_resume(newer)
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")

    def test_fix55_a_substantive_reply_means_no_held_reminder_and_the_date_stays_missed(self):
        self._held_missed_then_resume(lambda: self._msg("refused", day="2027-04-12"))
        self._send_step("2027-04-21")
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")

    def _complaint_facts(self, lang="en"):
        from brokerrights import complaints
        case = self._case_now()
        return complaints._facts(self.conn, case, complaints._sent_requests(
            self.conn, int(case["id"])), lang)

    def test_fix56_a_refusal_during_the_pause_leaves_a_complaint_that_says_missed(self):
        self._held_missed_then_resume(lambda: self._msg("refused", day="2027-04-12"))
        text = self._complaint_facts()
        line = next(x for x in text.splitlines() if "time limit" in x)
        self.assertIn("ended on 5 April 2027", line)
        self.assertIn("no substantive reply had been recorded by that date", line)
        self.assertNotIn("not yet been closed", text)
        pt = self._complaint_facts("pt")
        self.assertIn("nessa data", pt)
        self.assertNotIn("ainda não tinha sido encerrado", pt)

    def test_fix56_an_open_deadline_past_its_date_is_told_as_missed(self):
        # A row the engine has not stepped yet (or a paused one) is still 'open' past its date.
        self._today("2027-04-20")
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "open")
        self._msg("refused", day="2027-04-12")
        text = self._complaint_facts()
        self.assertIn("ended on 5 April 2027; no substantive reply had been recorded", text)
        self.assertNotIn("not yet been closed", text)

    def _refused_on(self, day, paused):
        """A refusal dated *day* for the 5 April deadline, then a real run well past the date."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        if paused:
            self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = 'd-pt-people-example'")
            self._send_step("2027-04-01")
            self.assertIsNotNone(self._case_now()["paused_at"])
        self._msg("refused", day=day)
        if day > "2027-04-10":
            self._send_step("2027-04-10")
        self._send_step("2027-04-20")
        return self._rows("SELECT status FROM deadlines WHERE id = ?", self.deadline)[0][0]

    _IN_TIME = "ended on 5 April 2027; a reply was recorded in time."
    _LATE = ("ended on 5 April 2027; no substantive reply had been recorded by that date; "
             "a reply came late, on 12 April 2027.")

    def _assert_refusal_text(self, day, paused, status, sentence, lang="en"):
        self.assertEqual(self._refused_on(day, paused), status)
        text = self._complaint_facts(lang)
        self.assertIn(sentence, text)
        if status == "met":
            self.assertNotIn("no substantive reply", text)
        else:
            self.assertEqual(text.count("no substantive reply"), 1)

    def test_fix62_a_refusal_before_the_due_date_closes_it_as_met(self):
        self._assert_refusal_text("2027-04-02", False, "met", self._IN_TIME)

    def test_fix62_a_refusal_on_the_due_date_closes_it_as_met(self):
        self._assert_refusal_text("2027-04-05", False, "met", self._IN_TIME)

    def test_fix62_a_refusal_after_the_due_date_stays_missed_and_says_late(self):
        self._assert_refusal_text("2027-04-12", False, "missed", self._LATE)

    def test_fix62_a_refusal_before_the_due_date_during_a_pause_is_met(self):
        self._assert_refusal_text("2027-04-02", True, "met", self._IN_TIME)

    def test_fix62_a_refusal_on_the_due_date_during_a_pause_is_met(self):
        self._assert_refusal_text("2027-04-05", True, "met", self._IN_TIME)

    def test_fix62_a_refusal_after_the_due_date_during_a_pause_stays_missed_and_says_late(self):
        self._assert_refusal_text("2027-04-12", True, "missed", self._LATE)

    def test_fix75_a_refusal_on_the_due_date_during_an_id_pause_is_met(self):
        self._msg("id_request", day="2027-04-02")
        followup.handle_messages(self._ctx())
        self.assertIsNotNone(self._rows("SELECT paused_from FROM deadlines WHERE id = ?",
                                        self.deadline)[0][0])
        self._msg("refused", day="2027-04-05")
        self._today("2027-04-05")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE id = ?",
                                    self.deadline)[0][0], "met")

    def test_fix62_the_portuguese_text_says_the_same(self):
        self.assertEqual(self._refused_on("2027-04-12", False), "missed")
        self.assertIn("nessa data; chegou uma resposta tardia, em 12 de abril de 2027",
                      self._complaint_facts("pt"))

    def test_fix62_a_refusal_in_time_left_open_by_an_older_run_is_closed_not_skipped(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        self._msg("refused", day="2027-04-02")
        self._send_step("2027-04-03")
        self.conn.execute("UPDATE deadlines SET status = 'open'")  # as an older run left it
        self._send_step("2027-04-04")
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE id = ?",
                                    self.deadline)[0][0], "met")
        self.assertEqual(self._requests("reminder"), [])

    def test_fix62_the_outcome_reads_replies_not_the_date_alone(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        row = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        today = _dt.date(2027, 4, 20)
        self.assertEqual(followup.deadline_outcome(self.conn, row, today), ("missed", None))
        self._msg("refused", day="2027-04-12")
        self.assertEqual(followup.deadline_outcome(self.conn, row, today),
                         ("answered_late", _dt.date(2027, 4, 12)))
        self._msg("refused", day="2027-04-02")
        self.assertEqual(followup.deadline_outcome(self.conn, row, today),
                         ("met", _dt.date(2027, 4, 2)))
        self.assertEqual(followup.deadline_outcome(self.conn, row, _dt.date(2027, 4, 1))[0], "met")

    def test_fix56_an_open_deadline_still_in_the_future_stays_open(self):
        self._today("2027-04-02")
        # FIX83: a date after today is never "ended on", whatever the outcome.
        facts = self._complaint_facts()
        self.assertIn("was set for 5 April 2027; the time limit had not yet been closed", facts)
        self.assertNotIn("ended on 5 April 2027", facts)

    def test_fix83_a_future_date_is_never_ended_on_for_any_outcome(self):
        self._today("2027-04-02")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        facts = self._complaint_facts()
        self.assertNotIn("ended on 5 April 2027", facts)
        self.assertIn("was set for 5 April 2027", facts)

    def test_fix55_a_reminder_of_any_state_means_no_second_held_reminder(self):
        def cancelled_reminder():
            self._request(self.case, "reminder", "BR-ABCDEFGH-08", ACCESS_REF)
            self.conn.execute("UPDATE requests SET state = 'cancelled' WHERE kind = 'reminder'")

        self._held_missed_then_resume(cancelled_reminder)
        self.assertEqual(len(self._requests("reminder")), 1)
        self.assertEqual(self._requests("reminder")[0]["state"], "cancelled")
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")

    def test_fix55_resuming_a_closed_case_never_reopens_or_marks_a_missed_date(self):
        self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = 'd-pt-people-example'")
        self._send_step("2027-04-01")
        self._send_step("2027-04-10")
        followup._set_case(self.conn, self._case_now(), stage="closed_by_human", reason="x")
        followup._resume_case(self.conn, self._case_now(), _dt.date(2027, 4, 20))
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")
        self.assertEqual(
            self._rows("SELECT key FROM meta WHERE key LIKE 'held_reminder:%'"), [])
        self._send_step("2027-04-21")
        self.assertEqual(self._requests("reminder"), [])

    def _timeline_detail(self, kind="statutory_response"):
        import csv
        import io
        from brokerrights import complaints
        case = self._case_now()
        text = complaints._timeline_csv(self.conn, case, complaints._sent_requests(
            self.conn, int(case["id"])))
        rows = [r for r in csv.reader(io.StringIO(text)) if r[2] == kind]
        return [r[-1] for r in rows]

    def test_fix68_text_and_csv_tell_every_deadline_state_the_same_way(self):
        words = {"met": "a reply was recorded in time", "missed": "no substantive reply",
                 "open": "had not yet been closed", "cancelled": "was cancelled",
                 "paused": "suspended since"}
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        row = self.deadline

        def agree(state, today):
            self._today(today)
            detail = self._timeline_detail()[0]
            self.assertTrue(detail.endswith("; " + state), (state, detail))
            line = next(x for x in self._complaint_facts().splitlines() if "time limit" in x)
            self.assertIn(words[state], line, (state, line))

        agree("open", "2027-04-02")
        agree("missed", "2027-04-20")  # a pack built late, nothing recorded: both say missed
        self._msg("refused", day="2027-03-20")
        agree("met", "2027-04-20")  # a refusal in time: neither says missed nor open
        self.conn.execute("DELETE FROM messages")
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-02' WHERE id = ?", (row,))
        agree("paused", "2027-04-20")
        self.conn.execute("UPDATE deadlines SET paused_from = NULL, status = 'cancelled' "
                          "WHERE id = ?", (row,))
        agree("cancelled", "2027-04-20")

    def test_fix68_a_deadline_paused_by_an_id_demand_is_told_as_suspended_not_ended(self):
        self._msg("id_request", day="2027-04-02")
        followup.handle_messages(self._ctx())
        self._today("2027-04-20")  # past the 5 April date, the program's own clock is suspended
        shown = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(followup.deadline_outcome(self.conn, shown)[0], "paused")
        text = self._complaint_facts()
        self.assertIn("suspended since 2 April 2027", text)
        self.assertNotIn("ended on", text)
        self.assertNotIn("no substantive reply", text)
        self.assertTrue(self._timeline_detail()[0].endswith("; paused"))
        pt = self._complaint_facts("pt")
        self.assertIn("suspenso desde 2 de abril de 2027", pt)
        self.assertNotIn("terminou em", pt)

    def test_fix68_an_extension_reviewed_after_the_date_was_missed_still_holds_the_reminder(self):
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")

        def review_the_notice():
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
            self._today("2027-04-12")
            followup.handle_messages(self._ctx())

        self._held_missed_then_resume(review_the_notice)
        statutory, = self._rows("SELECT * FROM deadlines WHERE kind = 'statutory_response'")
        self.assertEqual((statutory["status"], statutory["due_date"]), ("missed", "2027-04-05"))
        extended, = self._rows("SELECT * FROM deadlines WHERE kind = 'extended_response'")
        self.assertEqual((extended["status"], extended["due_date"]), ("open", "2027-06-07"))
        self.assertNotEqual(self._case_now()["stage_reason"],
                            "extension notice not applied: no open statutory deadline")
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(followup.deadline_outcome(self.conn, statutory)[0], "extended")
        self._send_step("2027-06-08")  # inside the grace of the extended date
        self.assertEqual(self._requests("reminder"), [])
        self._send_step("2027-06-10")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [ACCESS_REF])
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "missed")

    def test_fix68_a_late_extension_reviewed_after_the_date_is_still_refused(self):
        notice = self._msg("extension", day="2027-04-06", needs_review=1)

        def review_the_notice():
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
            followup.handle_messages(self._ctx())

        self._held_missed_then_resume(review_the_notice)
        self.assertEqual(self._rows("SELECT 1 FROM deadlines WHERE kind = 'extended_response'"), [])
        self.assertEqual(len(self._requests("reminder")), 1)  # the held reminder is still owed

    # -- FIX70: the send gate ---------------------------------------------------
    def _reminded_then_extension_reviewed(self):
        """Reminder planned 04-08; an extension notice (04-01) is reviewed only on 04-12."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self._step("2027-04-08")
        reminder, = self._requests("reminder")
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
        self._today("2027-04-12")
        followup.handle_messages(self._ctx())
        extended, = self._deadline_row("extended_response")
        self.assertEqual((extended["status"], extended["due_date"]), ("open", "2027-06-07"))
        return reminder

    def test_fix70_a_reminder_planned_before_the_extension_was_reviewed_is_not_sendable(self):
        from brokerrights import mailer
        reminder = self._reminded_then_extension_reviewed()
        self.assertEqual(reminder["ref"], "BR-ABCDEFGH-02")
        gate = mailer.silence_gate(self.conn, reminder)
        self.assertEqual(gate[0], "cancelled")
        self.assertIn("2027-06-07", gate[1])
        # The extended date passes: the gate lets a reminder for THAT silence go, only after grace.
        self.conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ? WHERE id = ?",
                          (f"send gate: {gate[1]}", reminder["id"]))
        self._step("2027-06-10")
        fresh = [r for r in self._requests("reminder") if r["state"] == "planned"]
        self.assertEqual(len(fresh), 1)  # the gate-cancelled reminder is planned again
        self.assertIsNone(mailer.silence_gate(self.conn, fresh[0], _dt.date(2027, 6, 10)))
        self.assertEqual(mailer.silence_gate(self.conn, fresh[0], _dt.date(2027, 6, 9))[0], "held")

    def test_fix70_the_dry_run_publish_stops_at_the_gate(self):
        from brokerrights import mailer
        reminder = self._reminded_then_extension_reviewed()
        self.conn.execute("UPDATE requests SET state = 'drafted' WHERE id = ?", (reminder["id"],))
        result = mailer.send_drafted(self.conn, self.cfg, None, dry=True)
        self.assertEqual((result["dry_written"], result["skipped"]), (0, 1))
        self.assertTrue(any("would cancel BR-ABCDEFGH-02" in w for w in result["warnings"]),
                        result["warnings"])
        self.assertEqual(self._requests("reminder")[0]["state"], "drafted")  # a dry run never cancels

    def test_fix70_silence_after_an_unreviewed_extension_plans_no_erasure(self):
        reminder = self._reminded_then_extension_reviewed()
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-08' "
                          "WHERE id = ?", (reminder["id"],))
        self._window(reminder, "2027-04-08", "2027-04-22")
        self._step("2027-04-24")
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self.assertEqual(self._rows("SELECT 1 FROM incidents WHERE kind = 'silence'"), [])
        self.assertEqual(self._deadline_row("reminder_window")[0]["status"], "cancelled")

    def test_fix70_reminder_is_held_until_the_grace_and_cancelled_once_answered(self):
        from brokerrights import mailer
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        self._step("2027-04-08")
        reminder, = self._requests("reminder")
        self.assertEqual(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 7))[0], "held")
        self.assertIsNone(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 8)))
        self._msg("data_provided", day="2027-04-09")
        self.assertEqual(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 10))[0],
                         "cancelled")

    def test_fix70_erasure_on_silence_waits_for_the_reminder_window(self):
        from brokerrights import mailer
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self._step("2027-04-23")
        erasure, = self._requests("erasure_objection")
        self.assertIsNone(mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 23)))
        self.assertEqual(mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 22))[0], "held")

    # -- FIX92: one erasure letter per case chain, keyed on the chain root ----------
    def _readdress_chain_escalated(self):
        """access -01, readdress -02, reminder -03 (parent -02): silence plans one erasure letter."""
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._request(self.case, "readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-03-07")
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-03", "BR-ABCDEFGH-02",
                                 receipt="2027-04-08")
        self._window(reminder, "2027-04-08", "2027-04-22")
        self._step("2027-04-23")
        erasure, = self._requests("erasure_objection")
        self.conn.execute("UPDATE requests SET state = 'sent', sent_at = ? WHERE id = ?",
                          (util.utcnow_iso(), erasure["id"]))
        return erasure

    def test_fix92_a_data_reply_after_a_readdress_chain_silence_plans_no_second_erasure(self):
        erasure = self._readdress_chain_escalated()
        self.assertEqual(erasure["parent_ref"], ACCESS_REF)  # keyed on the chain root
        self._msg("data_provided", day="2027-04-25")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    def test_fix92_the_gate_finds_the_silence_incident_of_the_chain_root(self):
        from brokerrights import mailer
        erasure = self._readdress_chain_escalated()
        self.conn.execute("UPDATE requests SET parent_ref = 'BR-ABCDEFGH-02' WHERE id = ?",
                          (erasure["id"],))  # a letter planned on the readdress ref
        erasure = self._rows("SELECT * FROM requests WHERE id = ?", erasure["id"])[0]
        self.assertEqual(mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 21))[0], "held")
        self.assertIsNone(mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 23)))

    # -- FIX93: the stage claims a queued erasure only when a letter exists ---------
    def _silence_erasure(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self._step("2027-04-23")
        erasure, = self._requests("erasure_objection")
        return erasure

    def test_fix93_a_data_reply_replans_a_gate_cancelled_silence_erasure(self):
        from brokerrights import mailer
        erasure = self._silence_erasure()
        self.conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ? "
                          "WHERE id = ?", ("send gate: the date was extended", erasure["id"]))
        self._msg("data_provided", day="2027-04-25")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        letter, = self._requests("erasure_objection")
        self.assertEqual((letter["id"], letter["state"], letter["state_reason"]),
                         (erasure["id"], "planned", None))
        self.assertEqual(self._case_now()["stage"], "erasure_queued")
        self.assertIsNone(mailer.silence_gate(self.conn, letter, _dt.date(2027, 4, 25)))

    def test_fix93_no_queued_stage_when_no_erasure_letter_exists(self):
        erasure = self._silence_erasure()
        self.conn.execute("UPDATE requests SET state = 'cancelled', state_reason = 'other' "
                          "WHERE id = ?", (erasure["id"],))  # not a gate cancel: stays cancelled
        self._msg("data_provided", day="2027-04-25")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        self.assertNotEqual(self._case_now()["stage"], "erasure_queued")

    def test_fix93_a_data_reply_never_moves_erasure_sent_back(self):
        erasure = self._silence_erasure()
        self.conn.execute("UPDATE requests SET state = 'sending' WHERE id = ?", (erasure["id"],))
        self.conn.execute("UPDATE cases SET stage = 'erasure_sent' WHERE id = ?",
                          (self.case["id"],))
        self._msg("data_provided", day="2027-04-25")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._case_now()["stage"], "erasure_sent")
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    # -- FIX71: an accepted extension cancels the silence it answers -------------
    def test_fix71_an_accepted_extension_cancels_the_pending_reminder(self):
        reminder = self._reminded_then_extension_reviewed()
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual(row["state"], "cancelled")
        self.assertTrue(row["state_reason"].startswith("send gate:"), row["state_reason"])

    def test_fix71_an_accepted_extension_cancels_the_open_reminder_window(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self._step("2027-04-08")
        reminder, = self._requests("reminder")
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-08' "
                          "WHERE id = ?", (reminder["id"],))
        self._window(reminder, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
        self._today("2027-04-12")
        followup.handle_messages(self._ctx())
        extended = self._deadline_row("extended_response")[0]["due_date"]
        window = self._deadline_row("reminder_window")[0]
        # FIX80: the sent reminder's one window is re-dated, not cancelled (I6)
        self.assertEqual(window["status"], "open")
        self.assertEqual(window["due_date"],
                         (_dt.date.fromisoformat(extended)
                          + _dt.timedelta(days=followup._REMINDER_GRACE_DAYS)).isoformat())
        self.assertEqual(self._requests("reminder")[0]["state"], "sent")  # a sent letter stays
        self._step("2027-04-23")
        self.assertEqual(self._rows("SELECT 1 FROM complaints"), [])
        self.assertEqual(self._case_now()["stage"], "access_sent")

    def test_fix80_a_sent_reminder_still_escalates_after_a_late_reviewed_extension(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self._step("2027-04-08")
        reminder, = self._requests("reminder")
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-08' "
                          "WHERE id = ?", (reminder["id"],))
        self._window(reminder, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
        self._today("2027-04-12")
        followup.handle_messages(self._ctx())
        extended = _dt.date.fromisoformat(self._deadline_row("extended_response")[0]["due_date"])
        self._send_step((extended + _dt.timedelta(days=1)).isoformat())
        self.assertEqual(self._case_now()["stage"], "access_sent")  # inside the grace
        self._send_step((extended + _dt.timedelta(days=3)).isoformat())
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        self.assertEqual(self._deadline_row("reminder_window")[0]["status"], "missed")

    _NOTICE_LINE = "ended on 5 April 2027; the broker gave notice in time that it needed longer"

    def test_fix71_an_extension_reviewed_in_time_reads_like_one_reviewed_late(self):
        self._msg("extension", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._deadline_row("statutory_response")[0]["status"], "cancelled")
        self._today("2027-04-20")
        statutory = self._deadline_row("statutory_response")[0]
        self.assertEqual(followup.deadline_outcome(self.conn, statutory)[0], "extended")
        self.assertIn(self._NOTICE_LINE, self._complaint_facts())
        self.assertNotIn("was cancelled", self._complaint_facts())
        self.assertTrue(self._timeline_detail()[0].endswith("; extended"))

    def test_fix71_an_extension_reviewed_late_reads_the_same(self):
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")

        def review_the_notice():
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
            self._today("2027-04-12")
            followup.handle_messages(self._ctx())

        self._held_missed_then_resume(review_the_notice)
        self.assertIn(self._NOTICE_LINE, self._complaint_facts())
        self.assertTrue(self._timeline_detail()[0].endswith("; extended"))

    def test_fix71_no_text_says_a_limit_ended_after_its_own_date(self):
        self._msg("extension", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self._today("2027-04-03")  # the original date, 5 April, is still ahead
        for lang in ("en", "pt"):
            text = self._complaint_facts(lang)
            self.assertNotIn("ended on 5 April", text)
            self.assertNotIn("terminou em 5 de abril", text)
        self.assertIn("was set for 5 April 2027; the broker gave notice in time",
                      self._complaint_facts())

    def test_fix71_the_report_counts_only_what_the_outcome_function_calls_open(self):
        from brokerrights import report
        self._today("2027-04-02")
        self.assertEqual(report.snapshot(self._ctx())["deadlines_next_7_days"], 1)
        now = util.utcnow_iso()
        self.conn.execute(  # a valid extension is on record: the 5 April date is not due any more
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'extended_response', '2027-04-01', "
            "'2027-06-07', 'L03;E05', 'open', ?, ?)", (self.case["id"], self.request["id"], now, now))
        self.assertEqual(report.snapshot(self._ctx())["deadlines_next_7_days"], 0)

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
        msg = self._msg("data_provided", day="2027-03-06")  # 2027-03-06T12:00:00Z
        self._deadline(self.case, erasure, "2027-04-06")
        self._step("2027-04-09")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")],
                         ["BR-ABCDEFGH-02"])
        # A reply after the letter left does answer it. With no reference (FIX73) it is
        # attributed by date window, so the message is unlinked here.
        self.conn.execute("UPDATE messages SET received_at = '2027-03-06T16:00:00Z', "
                          "request_id = NULL, match_method = 'ref_and_domain' WHERE id = ?",
                          (msg,))
        erasure = self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                    (erasure["id"],)).fetchone()
        self.assertTrue(followup._substantive_reply(self.conn, int(self.case["id"]), erasure))

    # -- FIX73: replies are attributed to the request they answer --------------
    def _access_and_erasure(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        # the row captured in setUp still holds the test clock's sent_at: read it back
        self.request = self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                         (self.request["id"],)).fetchone()
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF,
                                receipt="2027-03-20")
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-20T15:00:00Z' WHERE id = ?",
                          (erasure["id"],))
        erasure = self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                    (erasure["id"],)).fetchone()
        self._deadline(self.case, erasure, "2027-04-19")
        row = self._rows("SELECT * FROM deadlines WHERE request_id = ?", erasure["id"])[0]
        return erasure, row

    def _unlink(self, msg):
        self.conn.execute("UPDATE messages SET request_id = NULL, match_method = 'ref_and_domain' "
                          "WHERE id = ?", (msg,))

    def test_fix73_a_late_access_reply_does_not_answer_the_erasure_request(self):
        erasure, edl = self._access_and_erasure()
        self._msg("data_provided", day="2027-04-10")  # in reply to the ACCESS letter, by reference
        adl = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        today = _dt.date(2027, 4, 25)
        self.assertEqual(followup.deadline_outcome(self.conn, adl, today),
                         ("answered_late", _dt.date(2027, 4, 10)))
        self.assertEqual(followup.deadline_outcome(self.conn, edl, today), ("missed", None))
        self.assertFalse(followup._substantive_reply(self.conn, int(self.case["id"]), erasure))
        self.assertTrue(followup._substantive_reply(
            self.conn, int(self.case["id"]), self.request))

    def test_fix90_a_reply_at_the_exact_sent_at_does_not_count_one_second_later_does(self):
        # fixed UTC values on both sides, so the result cannot depend on the machine time zone
        self._msg("data_provided", day="2027-04-10")  # received_at 2027-04-10T12:00:00Z
        case_id = int(self.case["id"])

        def request_sent_at(value):
            self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?",
                              (value, self.request["id"]))
            return self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                     (self.request["id"],)).fetchone()

        same = request_sent_at("2027-04-10T12:00:00Z")
        self.assertEqual(followup._substantive_replies(self.conn, case_id, same), [])
        self.assertFalse(followup._substantive_reply(self.conn, case_id, same))
        before = request_sent_at("2027-04-10T11:59:59Z")
        self.assertEqual(followup._substantive_replies(self.conn, case_id, before),
                         ["2027-04-10" + MID_DAY])
        self.assertTrue(followup._substantive_reply(self.conn, case_id, before))

    def test_fix73_an_erasure_reminder_is_sent_and_the_complaint_says_so_per_request(self):
        erasure, edl = self._access_and_erasure()
        self._msg("data_provided", day="2027-04-10")  # late reply to the ACCESS letter
        self._step("2027-04-22")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")],
                         ["BR-ABCDEFGH-02"])
        lines = [x for x in self._complaint_facts().splitlines() if "time limit" in x]
        access = next(x for x in lines if ACCESS_REF in x)
        erased = next(x for x in lines if "BR-ABCDEFGH-02" in x)
        self.assertIn("a reply came late, on 10 April 2027", access)
        self.assertIn("no substantive reply", erased)
        self.assertNotIn("a reply was recorded in time", erased)

    def test_fix73_a_reply_without_a_reference_goes_to_the_request_whose_window_it_falls_in(self):
        erasure, edl = self._access_and_erasure()
        early = self._msg("data_provided", day="2027-03-10")   # after access, before erasure left
        late = self._msg("refused", day="2027-03-25")          # after the erasure letter left
        self._unlink(early)
        self._unlink(late)
        case_id = int(self.case["id"])
        access = self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                   (self.request["id"],)).fetchone()
        self.assertEqual(followup._substantive_replies(self.conn, case_id, access),
                         ["2027-03-10" + MID_DAY])
        self.assertEqual(followup._substantive_replies(self.conn, case_id, erasure),
                         ["2027-03-25" + MID_DAY])

    def test_fix73_a_reply_that_names_the_erasure_request_answers_it_not_the_access(self):
        erasure, edl = self._access_and_erasure()
        msg = self._msg("refused", day="2027-03-25")
        self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?", (erasure["id"], msg))
        case_id = int(self.case["id"])
        self.assertEqual(followup._substantive_replies(self.conn, case_id, self.request), [])
        self.assertEqual(len(followup._substantive_replies(self.conn, case_id, erasure)), 1)

    # -- FIX81: an unlinked reply's effect follows the same date rule ------------
    def _unlinked_early_reply_then_complaint(self, cls):
        erasure, edl = self._access_and_erasure()
        msg = self._msg(cls, day="2027-03-10")  # after the access letter, before the erasure left
        self._unlink(msg)
        self._step("2027-03-25")  # the effect runs only now
        self._step("2027-04-25")
        lines = [x for x in self._complaint_facts().splitlines() if "time limit" in x]
        return (edl, next(x for x in lines if ACCESS_REF in x),
                next(x for x in lines if "BR-ABCDEFGH-02" in x))

    def test_fix81_an_unlinked_data_reply_before_the_erasure_letter_never_meets_its_deadline(self):
        edl, access, erased = self._unlinked_early_reply_then_complaint("data_provided")
        self.assertNotEqual(self._rows("SELECT * FROM deadlines WHERE id = ?", edl["id"])[0]["status"],
                            "met")
        self.assertIn("a reply was recorded in time", access)
        self.assertIn("no substantive reply", erased)
        self.assertNotIn("a reply was recorded in time", erased)

    def test_fix81_an_unlinked_refusal_before_the_erasure_letter_never_meets_its_deadline(self):
        edl, access, erased = self._unlinked_early_reply_then_complaint("refused")
        self.assertNotEqual(self._rows("SELECT * FROM deadlines WHERE id = ?", edl["id"])[0]["status"],
                            "met")
        self.assertIn("a reply was recorded in time", access)
        self.assertIn("no substantive reply", erased)
        self.assertNotIn("a reply was recorded in time", erased)

    def test_fix81_a_stored_met_without_a_reply_to_that_request_is_not_met(self):
        erasure, edl = self._access_and_erasure()
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE id = ?", (edl["id"],))
        edl = self._rows("SELECT * FROM deadlines WHERE id = ?", edl["id"])[0]
        self.assertEqual(followup.deadline_outcome(self.conn, edl, _dt.date(2027, 4, 25)),
                         ("missed", None))
        self.assertEqual(followup.deadline_outcome(self.conn, edl, _dt.date(2027, 4, 10))[0],
                         "open")

    def test_fix101_a_reply_before_any_request_left_answers_no_open_deadline(self):
        # N7: the reply predates the only sent request, so no deadline is answered by it.
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        msg = self._msg("data_provided", day="2027-03-01")
        self._unlink(msg)
        row = self._rows("SELECT * FROM messages WHERE id = ?", msg)[0]
        handled = followup._Msg(self._ctx(), row, self._case_now())
        self.assertIsNone(handled.request)
        self.assertIsNone(handled.deadline())
        self._step("2027-03-02")
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE id = ?",
                                    self.deadline)[0]["status"], "open")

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

    def test_e2_effects_and_complaint_text_credit_an_unlinked_reply_to_the_same_request(self):
        # An objection letter went out between the access request and its reminder; an unlinked
        # reply after the reminder is the access chain's, for the effect AND for the deadline text.
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        dm = self._request(self.case, "objection_dm", "BR-ABCDEFGH-07", "", receipt="2027-03-10")
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-10T09:00:00Z' WHERE id = ?",
                          (dm["id"],))
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T09:00:00Z' WHERE id = ?",
                          (reminder["id"],))
        self.n += 1
        self.conn.execute(
            "INSERT INTO messages (direction, request_id, case_id, broker_id, message_id_hdr, "
            "received_at, size_bytes, match_method, classification, confidence, needs_review, "
            "excerpt, links_json, attachments_json, created_at) VALUES ('in', NULL, ?, "
            "'d-pt-people-example', ?, '2027-04-12T12:00:00Z', 100, 'ref_and_domain', "
            "'data_provided', 0.9, 0, 'here is your data', '[]', '[]', ?)",
            (self.case["id"], f"<u{self.n}@pt-people.example>", util.utcnow_iso()))
        message = self._rows("SELECT * FROM messages WHERE request_id IS NULL")[0]
        access = self._rows("SELECT * FROM requests WHERE ref = ?", ACCESS_REF)[0]
        case_id = int(self.case["id"])
        effect = followup._reply_request(self.conn, case_id, message)
        self.assertEqual(followup._chain_root(self.conn, effect)["id"], access["id"])
        self.assertEqual(followup._substantive_replies(self.conn, case_id, access),
                         ["2027-04-12T12:00:00Z"])
        self.assertEqual(followup._substantive_replies(self.conn, case_id, dm), [])
        outcome = followup.deadline_outcome(
            self.conn, self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0],
            _dt.date(2027, 4, 23))
        self.assertEqual(outcome, ("answered_late", _dt.date(2027, 4, 12)))
        self.assertIn("a reply came late, on 12 April 2027", self._complaint_facts())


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

    def _more_info_task(self, paused_from, done_at="2027-04-06T10:00:00+00:00"):
        payload = {} if paused_from is None else {"paused_from": paused_from}
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, "
            "created_at, done_at) VALUES ('more_info', ?, 'd-pt-people-example', ?, ?, 'done', ?, ?)",
            (self.case["id"], paused_from or "", json.dumps(payload), done_at, done_at))

    def test_fix74_the_more_info_task_records_the_pause_it_answers(self):
        self._msg("more_info_request", day="2027-04-02")
        os.environ["BR_TODAY"] = "2027-04-03"
        followup.step(self._ctx())
        task = self._tasks("more_info")[0]
        self.assertEqual(json.loads(task["payload_json"])["paused_from"], "2027-04-02")

    def test_fix74_a_done_task_of_an_earlier_pause_never_resumes_a_later_one(self):
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-08' WHERE id = ?",
                          (self.deadline,))
        deadline = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self._more_info_task("2027-04-02")  # closed for the pause that ended on 04-06
        self.assertIsNone(followup._resume_date(self.conn, deadline))
        followup.step(self._ctx())
        self.assertEqual(
            self._rows("SELECT paused_from FROM deadlines WHERE id = ?", self.deadline)[0][0],
            "2027-04-08")
        self._more_info_task("2027-04-08", "2027-04-09T10:00:00+00:00")  # this pause's own task
        self.assertEqual(followup._resume_date(self.conn, deadline).isoformat(), "2027-04-09")

    def test_fix74_a_task_row_without_the_stamp_still_resumes(self):
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-08' WHERE id = ?",
                          (self.deadline,))
        deadline = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self._more_info_task(None, "2027-04-09T10:00:00+00:00")
        self.assertEqual(followup._resume_date(self.conn, deadline).isoformat(), "2027-04-09")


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

    # -- FIX82: a late data reply makes the queued erasure data-driven ---------------------
    def _send_ready_with_draft_setting(self, draft):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        text = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        cfg_path = self.home / paths.CONFIG_NAME
        cfg_path.write_text(text.replace(
            "draft_erasure_on_silence = false",
            f"draft_erasure_on_silence = {'true' if draft else 'false'}"), encoding="utf-8")
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        self.conn.commit()
        self.cfg = config.load_config()
        return server

    def _silence_then_late_data(self, draft):
        """Plan (or draft) the erasure on silence, send nothing, then let a data reply arrive."""
        server = self._send_ready_with_draft_setting(draft)
        self._silence(draft=draft)
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        self._msg("data_provided", day="2027-04-24")
        os.environ["BR_TODAY"] = "2027-04-25"
        return server

    def test_fix82_late_data_makes_the_planned_erasure_data_driven_and_it_is_sent(self):
        server = self._silence_then_late_data(draft=False)
        routine.run(send=True, offline=True)
        letters = self._requests("erasure_objection")
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["state"], "sent", letters[0]["state_reason"])
        self.assertEqual(len(server.messages), 1)
        self.assertEqual(self._case_now()["stage"], "erasure_sent")

    def test_fix82_late_data_does_not_cancel_a_tempfailed_erasure(self):
        server = self._silence_then_late_data(draft=False)
        self.conn.execute("UPDATE requests SET state = 'failed', "
                          "state_reason = 'tempfail: 450 try later' "
                          "WHERE kind = 'erasure_objection'")
        self.conn.commit()
        routine.run(send=True, offline=True)
        letter, = self._requests("erasure_objection")
        self.assertEqual(letter["state"], "sent", letter["state_reason"])
        self.assertEqual(len(server.messages), 1)

    def test_fix82_late_data_does_not_cancel_an_erasure_held_by_missing_consent(self):
        server = self._silence_then_late_data(draft=False)
        consents = self._rows("SELECT * FROM consents")
        self.conn.execute("DELETE FROM consents")
        self.conn.commit()
        routine.run(send=True, offline=True)
        self.assertEqual(server.messages, [])
        letter, = self._requests("erasure_objection")
        self.assertNotEqual(letter["state"], "cancelled", letter["state_reason"])
        for row in consents:
            self.conn.execute(
                f"INSERT INTO consents ({', '.join(row.keys())}) "
                f"VALUES ({', '.join('?' * len(row.keys()))})", tuple(row))
        self.conn.commit()
        routine.run(send=True, offline=True)
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "sent")
        self.assertEqual(len(server.messages), 1)

    def test_fix82_a_letter_held_planned_by_a_cap_is_not_cancelled_by_late_data(self):
        from brokerrights import mailer
        self._silence_then_late_data(draft=False)
        followup.handle_messages(self._ctx())
        letter, = self._requests("erasure_objection")
        self.assertEqual(letter["state"], "planned")
        self.assertIsNone(mailer.silence_gate(self.conn, letter, _dt.date(2027, 4, 25)))

    def test_fix82_a_released_erasure_is_not_cancelled_by_the_silence_gate(self):
        server = self._silence_then_late_data(draft=True)
        followup.handle_messages(self._ctx())
        code, _ = self._release()
        self.assertEqual(code, 0)
        routine.run(send=True, offline=True)
        letter, = self._requests("erasure_objection")
        self.assertEqual(letter["state"], "sent", letter["state_reason"])
        self.assertEqual(len(server.messages), 1)

    def test_fix101_release_marks_the_silence_data_driven_without_any_data_reply(self):
        # N1: with no data reply to pre-tag it, the release itself exempts the letter.
        self._silence(draft=True)
        incidents = self._rows("SELECT detail_json FROM incidents WHERE kind = 'silence'")
        self.assertEqual(len(incidents), 1)
        self.assertFalse(json.loads(incidents[0]["detail_json"]).get("data_driven"))
        code, _ = self._release()
        self.assertEqual(code, 0)
        detail = json.loads(self._rows(
            "SELECT detail_json FROM incidents WHERE kind = 'silence'")[0]["detail_json"])
        self.assertTrue(detail.get("data_driven"))

    def test_fix101_a_draft_written_on_the_parents_sent_day_can_be_released_later(self):
        # The parent's sent date equals the day the draft is written: only the draft's own date
        # may ever be normalised, so a release on a later day still matches the draft.
        self.conn.execute("UPDATE requests SET receipt_date = '2027-04-23' WHERE kind = 'access'")
        self._silence(draft=True)  # draft written 2027-04-23
        self.assertEqual(len(self._draft_tasks()), 1)
        os.environ["BR_TODAY"] = "2027-04-24"
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter, = self._requests("erasure_objection")
        self.assertEqual(letter["state"], "planned")
        self.assertEqual(self._draft_tasks("done")[0]["status"], "done")
        self.assertNotIn("draft_stale", self._draft_tasks("done")[0]["decision_json"])

    def test_fix82_a_genuine_silence_letter_is_still_cancelled_when_the_access_is_answered(self):
        from brokerrights import mailer
        self._send_ready_with_draft_setting(False)
        self._silence(draft=False)
        letter, = self._requests("erasure_objection")
        self._msg("no_data", day="2027-04-24")
        os.environ["BR_TODAY"] = "2027-04-25"
        self.assertEqual(mailer.silence_gate(self.conn, letter, _dt.date(2027, 4, 25))[0],
                         "cancelled")

    def test_fix111_sp1_the_gate_cancels_a_letter_of_a_closed_case_whatever_the_silence_says(self):
        from brokerrights import mailer
        self._send_ready_with_draft_setting(False)
        self._silence(draft=False)
        letter, = self._requests("erasure_objection")
        day = _dt.date(2027, 4, 25)
        self.assertIsNone(mailer.silence_gate(self.conn, letter, day))  # the silence is real: the letter may go
        self.conn.execute("UPDATE cases SET stage = 'closed_by_human', stage_reason = NULL WHERE id = ?",
                          (self.case["id"],))
        self.assertEqual(mailer.silence_gate(self.conn, letter, day), ("cancelled", "the case is closed"))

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
        # A non-EN broker whose samples are not approved: the letter falls back to EN, so the
        # old "render in the broker's language" path would have shown a PT draft here.
        self.conn.execute("UPDATE brokers SET language = 'pt'")
        self.conn.execute("DELETE FROM sample_reviews")
        self.conn.commit()
        self._silence(draft=True)
        payload = json.loads(self._draft_tasks()[0]["payload_json"])
        draft = (self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml").read_bytes()
        self.assertEqual(payload["language"], "en")
        self.assertNotIn(b"Solicito o apagamento", draft)
        self.assertEqual(payload["letter_ref"], "BR-ABCDEFGH-03")  # access, reminder, this one
        self.assertIn(b"BR-ABCDEFGH-03", draft)
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter = self._requests("erasure_objection")[0]
        self.assertEqual(letter["language"], "en")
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

    # -- FIX32: the stored draft is what is queued -------------------------
    def _broker_language(self, language, *, approved):
        self.conn.execute("UPDATE brokers SET language = ?", (language,))
        self.conn.execute("DELETE FROM sample_reviews")
        if approved:
            self.conn.execute(
                "INSERT INTO sample_reviews (approved_at, templates_sha256, "
                "approved_langs_json, samples_json) VALUES (?, ?, ?, '[]')",
                (util.utcnow_iso(), drafting.templates_sha256(),
                 util.canonical_json(["en", language])))
        self.conn.commit()

    def _draft_message(self):
        raw = (self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml").read_bytes()
        return email.message_from_bytes(raw, policy=email.policy.default)

    def _release_with_error(self):
        out, err = io.StringIO(), io.StringIO()
        self.addCleanup(cli._close_logging)
        with helpers.human_gate_passes(), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.main(["cases", "release-erasure", "BR-ABCDEFGH"])
        return code, out.getvalue() + err.getvalue()

    def test_13_a_draft_in_an_approved_language_is_queued_in_that_language(self):
        self._broker_language("pt", approved=True)
        self._silence(draft=True)
        payload = json.loads(self._draft_tasks()[0]["payload_json"])
        self.assertEqual(payload["language"], "pt")
        draft = self._draft_message()
        self.assertIn("Solicito o apagamento", draft.get_content())  # the PT letter, not EN
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter = self._requests("erasure_objection")[0]
        self.assertEqual(letter["language"], payload["language"])
        subject, body = drafting.render(self.conn, dict(letter), dry=True)
        self.assertEqual((subject, body),
                         (draft["Subject"], draft.get_content().replace("\r\n", "\n")))

    def test_14_an_unapproved_language_is_drafted_in_en_and_the_task_says_so(self):
        self._broker_language("pt", approved=False)
        self._silence(draft=True)
        payload = json.loads(self._draft_tasks()[0]["payload_json"])
        self.assertEqual(payload["language"], "en")
        self.assertIn("drafted in EN because pt samples are not approved", payload["reason"])
        self.assertNotIn("Solicito o apagamento", self._draft_message().get_content())
        code, _ = self._release()
        self.assertEqual(code, 0)
        self.assertEqual(self._requests("erasure_objection")[0]["language"], payload["language"])

    def test_15_an_approval_lost_after_the_draft_makes_release_refuse_and_redraft(self):
        self._broker_language("pt", approved=True)
        self._silence(draft=True)
        self.assertEqual(json.loads(self._draft_tasks()[0]["payload_json"])["language"], "pt")
        self._broker_language("pt", approved=False)  # the person read PT; PT is no longer approved
        code, _ = self._release()
        self.assertEqual(code, 2)
        self.assertEqual(self._requests("erasure_objection"), [])
        redrafted = json.loads(self._draft_tasks()[0]["payload_json"])
        self.assertEqual(redrafted["language"], "en")
        self.assertIn("drafted in EN because pt samples are not approved", redrafted["reason"])
        code, _ = self._release()  # the person has now read the EN draft
        self.assertEqual(code, 0)
        self.assertEqual(self._requests("erasure_objection")[0]["language"], "en")

    def test_17_an_edited_draft_file_is_refused_and_redrafted(self):
        self._silence(draft=True)
        draft = self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml"
        draft.write_bytes(draft.read_bytes() + b"\r\nAn extra line the person typed.\r\n")
        code, text = self._release_with_error()
        self.assertEqual(code, 2)
        self.assertIn("missing or was edited", text)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertNotIn(b"An extra line", draft.read_bytes())  # a fresh draft was written
        code, _ = self._release()  # the person has read the fresh draft
        self.assertEqual(code, 0)

    def test_18_a_missing_draft_file_is_refused_and_redrafted(self):
        self._silence(draft=True)
        draft = self.home / "outbox" / "drafts" / "BR-ABCDEFGH.eml"
        draft.unlink()
        code, text = self._release_with_error()
        self.assertEqual(code, 2)
        self.assertIn("missing or was edited", text)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertTrue(draft.is_file())
        self.assertEqual(len(self._draft_tasks()), 1)

    def test_16_the_fake_smtp_receives_the_bytes_of_the_stored_draft(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        cfg_path = self.home / paths.CONFIG_NAME
        text = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        cfg_path.write_text(text.replace("draft_erasure_on_silence = false",
                                         "draft_erasure_on_silence = true"), encoding="utf-8")
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT', language = 'pt'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        os.environ["BR_TODAY"] = "2027-04-23"
        routine.run(send=True, offline=True)
        draft = self._draft_message()
        self.assertEqual(len(self._draft_tasks()), 1)
        before = len(server.messages)
        code, _ = self._release()
        self.assertEqual(code, 0)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before + 1)
        sent = email.message_from_bytes(server.messages[-1]["data_bytes"],
                                        policy=email.policy.default)
        self.assertEqual((sent["Subject"], sent["To"], sent.get_content()),
                         (draft["Subject"], draft["To"], draft.get_content()))  # same bytes
        self.assertIn("Solicito o apagamento", sent.get_content())

    # -- FIX48 E: a released draft is never silently re-drafted at send time ------
    def _released_draft(self, language=None):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        cfg_path = self.home / paths.CONFIG_NAME
        text = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        cfg_path.write_text(text.replace("draft_erasure_on_silence = false",
                                         "draft_erasure_on_silence = true"), encoding="utf-8")
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        if language:
            self.conn.execute("UPDATE brokers SET language = ?", (language,))
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        os.environ["BR_TODAY"] = "2027-04-23"
        routine.run(send=True, offline=True)
        self.assertEqual(len(self._draft_tasks()), 1)
        code, _ = self._release()
        self.assertEqual(code, 0)
        return server

    def test_19_a_template_change_between_release_and_send_refuses_and_reopens_the_task(self):
        server = self._released_draft()
        before = len(server.messages)
        real = drafting._load_template

        def changed(lang, kind):
            subject, body = real(lang, kind)
            return subject, body + "\nAn extra sentence added after the release.\n"

        with mock.patch.object(drafting, "_load_template", changed):
            routine.run(send=True, offline=True)
            self.assertEqual(len(server.messages), before)  # nothing was sent
            letter = self._requests("erasure_objection")[0]
            self.assertEqual(letter["state"], "cancelled")
            self.assertIn("released draft changed", letter["state_reason"])
            reopened = self._draft_tasks()
            self.assertEqual(len(reopened), 1)
            self.assertIn("nothing was sent",
                          json.loads(reopened[0]["payload_json"])["reopened_note"])
            routine.run(send=True, offline=True)
            self.assertEqual(len(server.messages), before)  # and it stays unsent
            # The person reads the new draft (the first release call writes it), releases it.
            self.assertEqual(self._release()[0], 2)
            self.assertEqual(self._release()[0], 0)
            routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before + 1)
        self.assertEqual(len(self._requests("erasure_objection")), 1)  # the same request row
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "sent")

    def test_22_a_changed_recipient_between_release_and_send_refuses_and_reopens_the_task(self):
        server = self._released_draft()
        released = json.loads(self._draft_tasks("done")[0]["payload_json"])
        letter = self._requests("erasure_objection")[0]
        broker_id, old_id = letter["broker_id"], letter["contact_id"]
        now = util.utcnow_iso()
        self.conn.execute("UPDATE broker_contacts SET status = 'dead' WHERE id = ?", (old_id,))
        self.conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, "
            "created_at, updated_at) VALUES (?, 'privacy_email', 'other@pt-people.example', "
            "'active', 'test', 'own', ?, ?)", (broker_id, now, now))
        before = len(server.messages)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before)  # nothing went to the new address
        letter = self._requests("erasure_objection")[0]
        self.assertEqual(letter["state"], "cancelled")
        self.assertIn("recipient changed", letter["state_reason"])
        reopened = self._draft_tasks()
        self.assertEqual(len(reopened), 1)
        self.assertIn("nothing was sent", json.loads(reopened[0]["payload_json"])["reopened_note"])
        self.assertNotEqual(released["to"], "other@pt-people.example")

    def test_20_an_unchanged_released_draft_is_sent_with_the_released_body_hash(self):
        server = self._released_draft()
        payload = json.loads(self._draft_tasks("done")[0]["payload_json"])
        before = len(server.messages)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before + 1)
        sent = email.message_from_bytes(server.messages[-1]["data_bytes"],
                                        policy=email.policy.default)
        today = drafting.format_date(util.today_local(), "en")
        body = sent.get_content().replace("\r\n", "\n")
        self.assertEqual(
            util.sha256_hex(body.replace(today, "<today>").encode("utf-8")), payload["body_sha256"])
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "sent")

    def test_21_a_language_change_between_release_and_send_refuses_instead_of_redrafting(self):
        server = self._released_draft(language="pt")
        self.assertEqual(self._requests("erasure_objection")[0]["language"], "pt")
        # The letter is drafted while PT is approved; the approval is lost before it is sent.
        self.assertEqual(drafting.draft_pending(
            self.conn, self.cfg, safety.load_safety(), dry=False), 1)
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "drafted")
        self.conn.execute("UPDATE sample_reviews SET approved_langs_json = '[\"en\"]'")  # no PT
        before = len(server.messages)
        routine.run(send=True, offline=True)
        self.assertEqual(len(server.messages), before)
        letter = self._requests("erasure_objection")[0]
        self.assertEqual((letter["state"], letter["language"]), ("cancelled", "pt"))
        self.assertEqual(len(self._draft_tasks()), 1)

    def test_17_a_changed_subject_alone_makes_release_refuse_and_redraft(self):
        self._silence(draft=True)
        first = self._draft_tasks()[0]
        real = drafting._load_template

        def changed(lang, kind):
            subject, body = real(lang, kind)
            return subject + " (edited)", body

        with mock.patch.object(drafting, "_load_template", changed):
            code, _ = self._release()
        self.assertEqual(code, 2)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._rows("SELECT status FROM human_tasks WHERE id = ?",
                                    first["id"])[0][0], "done")
        self.assertEqual(len(self._draft_tasks()), 1)

    def test_18_turning_the_setting_off_discards_the_draft_and_release_refuses(self):
        self._silence(draft=True)
        self.assertEqual(len(self._draft_tasks()), 1)
        self.cfg["routine"]["draft_erasure_on_silence"] = False
        real_run = self._ctx()
        real_run.send = True  # FIX38: only a real run discards a draft
        followup.step(real_run)
        self.assertEqual(self._draft_tasks(), [])
        done = self._draft_tasks("done")
        self.assertEqual(len(done), 1)
        self.assertIn("setting turned off; draft discarded", done[0]["decision_json"])
        code, text = self._release_with_error()
        self.assertEqual(code, 2)
        self.assertIn("setting turned off; draft discarded", text)
        self.assertEqual(self._requests("erasure_objection"), [])


class TestClosedCase(_FollowupBase):
    """FIX57: nothing is ever sent or drafted on a closed case; resume refuses it."""

    _run_cli = TestEraseDraft._run_cli

    def _planned_on_closed_case(self, state="planned"):
        broker = self.conn.execute("SELECT * FROM brokers WHERE id = 'd-pt-people-example'").fetchone()
        routine.insert_planned(
            self.conn, case_row=self._case_now(), broker_row=broker, kind="erasure_objection",
            parent_ref=ACCESS_REF, contact_id=self.old_contact, dry=True)
        self.conn.execute("UPDATE requests SET state = ? WHERE kind = 'erasure_objection'", (state,))
        # Closed behind the back of ``cases close`` so only the hard filters can hold it back.
        self.conn.execute("UPDATE cases SET stage = 'closed_by_human'")
        self.conn.commit()

    def _send_ready(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        self.conn.commit()
        return server

    def test_01_a_planned_letter_on_a_closed_case_is_not_drafted_or_sent(self):
        server = self._send_ready()
        self._planned_on_closed_case("planned")
        routine.run(send=True, offline=True)
        self.assertEqual(server.messages, [])
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "planned")

    def test_02_a_drafted_letter_on_a_closed_case_is_not_sent(self):
        server = self._send_ready()
        self._planned_on_closed_case("drafted")
        routine.run(send=True, offline=True)
        self.assertEqual(server.messages, [])
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "drafted")

    def test_03_cases_close_cancels_the_pending_letters(self):
        self._planned_on_closed_case("planned")
        self.conn.execute("UPDATE cases SET stage = 'access_sent'")
        self.conn.commit()
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("cases", "close", "BR-ABCDEFGH", "--reason", "done"), 0)
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "cancelled")
        self.assertEqual(self._requests("access")[0]["state"], "sent")

    def test_fix101_closing_a_filed_case_keeps_a_passed_deadline_missed(self):
        self._planned_on_closed_case("planned")
        self.conn.execute("UPDATE cases SET stage = 'complaint_filed'")
        later = self._deadline(self.case, self.request, "2027-06-01")
        self.conn.commit()  # BR_TODAY is 2027-04-10: the 2027-04-05 date passed, 06-01 did not
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("cases", "close", "BR-ABCDEFGH", "--reason", "done"), 0)
        status = {r["id"]: r["status"] for r in self._rows("SELECT * FROM deadlines")}
        self.assertEqual(status[self.deadline], "missed")
        self.assertEqual(status[later], "cancelled")

    def test_04_resume_on_a_closed_case_refuses_and_changes_nothing(self):
        self.conn.execute("UPDATE cases SET stage = 'closed_by_human', paused_at = ?, "
                          "paused_reason = 'broker_out_of_scope'", (util.utcnow_iso(),))
        self.conn.commit()
        with helpers.human_gate_passes():
            code = self._run_cli("cases", "resume", "BR-ABCDEFGH")
        self.assertNotEqual(code, 0)
        case = self._case_now()
        self.assertEqual(case["stage"], "closed_by_human")
        self.assertIsNotNone(case["paused_at"])


    # -- FIX63: one open-case predicate, one close routine --------------------------------
    _STAGES = ("closed_by_human", "closed_no_data", "closed_claimed_erased", "complaint_filed")
    _PENDING = ("planned", "drafted", "failed")

    def _letter(self, kind, state):
        """One pending letter of *kind* on the case, in *state* (a tempfail when failed)."""
        broker = self.conn.execute("SELECT * FROM brokers WHERE id = 'd-pt-people-example'").fetchone()
        routine.insert_planned(
            self.conn, case_row=self._case_now(), broker_row=broker, kind=kind,
            parent_ref=ACCESS_REF, contact_id=self.old_contact, dry=True)
        reason = "tempfail: 450 try later" if state == "failed" else None
        self.conn.execute("UPDATE requests SET state = ?, state_reason = ? WHERE kind = ?",
                          (state, reason, kind))
        self.conn.commit()

    def _dry_report(self):
        from brokerrights import mailer
        return mailer.send_drafted(self.conn, self.cfg, safety.load_safety(), dry=True)

    def test_05_every_closed_stage_and_pending_state_is_held_back_by_the_selectors(self):
        from brokerrights import mailer
        for stage in self._STAGES:
            for state in self._PENDING:
                with self.subTest(stage=stage, state=state):
                    self.conn.execute("DELETE FROM requests WHERE kind = 'erasure_objection'")
                    self.conn.execute("UPDATE cases SET stage = 'access_sent'")
                    self._letter("erasure_objection", state)
                    self.conn.execute("UPDATE cases SET stage = ?", (stage,))
                    self.conn.commit()
                    self.assertFalse(drafting.case_is_open(self._case_now()))
                    self.assertEqual(mailer._select_sendable(self.conn), [])
                    self.assertEqual(
                        drafting.draft_pending(self.conn, self.cfg, safety.load_safety(), dry=True), 0)
                    self.assertEqual(self._dry_report()["dry_written"], 0)
                    self.assertEqual(self._requests("erasure_objection")[0]["state"], state)

    def test_06_an_open_case_still_sends_on_the_dry_path(self):
        self._letter("erasure_objection", "drafted")
        self.assertTrue(drafting.case_is_open(self._case_now()))
        self.assertEqual(self._dry_report()["dry_written"], 1)

    def test_07_no_data_and_erasure_replies_cancel_pending_letters_so_the_next_run_sends_nothing(self):
        for cls, stage in (("no_data", "closed_no_data"),
                           ("erasure_confirmed", "closed_claimed_erased")):
            for state in self._PENDING:
                with self.subTest(cls=cls, state=state):
                    self.conn.execute("DELETE FROM requests WHERE kind = 'reminder'")
                    self.conn.execute("UPDATE cases SET stage = 'access_sent', closed_at = NULL")
                    self._letter("reminder", state)
                    self._msg(cls, day="2027-04-02")
                    followup.handle_messages(self._ctx())
                    self.assertEqual(self._case_now()["stage"], stage)
                    self.assertEqual(self._requests("reminder")[0]["state"], "cancelled")
                    self.assertEqual(self._dry_report()["dry_written"], 0)

    def test_08_a_released_erasure_draft_is_cancelled_when_the_case_closes(self):
        self._letter("erasure_objection", "drafted")
        self.conn.execute("UPDATE requests SET state_reason = 'human:1'")
        followup.close_case(self.conn, self._case_now(), stage="closed_no_data", reason="x")
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "cancelled")

    def test_09_close_case_cancels_for_every_closing_stage_and_leaves_sent_letters(self):
        for stage in self._STAGES:
            for state in self._PENDING:
                with self.subTest(stage=stage, state=state):
                    self.conn.execute("DELETE FROM requests WHERE kind = 'reminder'")
                    self.conn.execute("UPDATE cases SET stage = 'access_sent'")
                    self._letter("reminder", state)
                    cancelled = followup.close_case(
                        self.conn, self._case_now(), stage=stage, reason="r")
                    self.assertEqual(cancelled, 1)
                    self.assertEqual(self._requests("reminder")[0]["state"], "cancelled")
                    self.assertEqual(self._requests("access")[0]["state"], "sent")
                    self.assertEqual(self._case_now()["stage"], stage)

    def test_10_a_real_send_after_a_no_data_close_sends_nothing(self):
        server = self._send_ready()
        self._letter("reminder", "drafted")
        self._msg("no_data", day="2027-04-02")
        followup.handle_messages(self._ctx())
        routine.run(send=True, offline=True)
        self.assertEqual(server.messages, [])
        self.assertEqual(self._requests("reminder")[0]["state"], "cancelled")
        self.assertEqual(self._case_now()["stage"], "closed_no_data")

    def test_11_a_send_never_moves_the_stage_of_a_closed_case(self):
        from brokerrights import mailer
        server = self._send_ready()
        self._letter("erasure_objection", "drafted")
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data'")
        self.conn.commit()
        routine.run(send=True, offline=True)
        self.assertEqual(server.messages, [])
        self.assertEqual(self._case_now()["stage"], "closed_no_data")
        # The stage move itself is also guarded, whatever selected the letter.
        mailer._move_stage(self.conn, self._requests("erasure_objection")[0], util.utcnow_iso())
        self.assertEqual(self._case_now()["stage"], "closed_no_data")


class TestStageGuard(_FollowupBase):
    """FIX69: one guarded stage setter; a closed stage never moves, replies on it are record-only."""

    _run_cli = TestEraseDraft._run_cli
    _send_ready = TestClosedCase._send_ready
    _CLOSED = ("complaint_filed", "closed_no_data", "closed_claimed_erased", "closed_by_human")

    def _close_to(self, stage):
        self.conn.execute("UPDATE cases SET stage = ?, paused_at = NULL", (stage,))
        self.conn.commit()

    def _task(self, kind, payload, key=""):
        return tasks.open_task(self.conn, kind, case_id=int(self.case["id"]),
                               broker_id="d-pt-people-example", key=key, payload=payload)

    def _extra_request(self, ref, kind, state):
        self.conn.execute("DELETE FROM requests WHERE kind = ?", (kind,))
        self._request(self.case, kind, ref, "BR-ABCDEFGH-01")
        self.conn.execute("UPDATE requests SET state = ? WHERE ref = ?", (state, ref))
        return self.conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()

    def _open_deadlines(self):
        return self._rows("SELECT * FROM deadlines WHERE status = 'open'")

    def test_01_a_reviewed_late_reply_on_a_closed_case_is_record_only(self):
        for stage in self._CLOSED:
            for cls in ("refused", "id_request", "data_provided", "no_data", "erasure_confirmed"):
                with self.subTest(stage=stage, cls=cls):
                    self._close_to(stage)
                    before = self._rows("SELECT id FROM requests")
                    mid = self._msg(cls, day="2027-04-02")
                    result = followup.handle_messages(self._ctx())
                    self.assertEqual(result["skipped_closed"], 1)
                    self.assertEqual(self._case_now()["stage"], stage)
                    self.assertEqual(self._rows("SELECT id FROM requests"), before)
                    self.assertEqual(self._rows("SELECT id FROM human_tasks"), [])
                    self.assertIsNotNone(self._rows(
                        "SELECT handled_at FROM messages WHERE id = ?", mid)[0]["handled_at"])

    def test_02_a_real_send_after_data_provided_on_a_closed_case_sends_nothing(self):
        for stage in ("complaint_filed", "closed_no_data", "closed_claimed_erased"):
            with self.subTest(stage=stage):
                server = self._send_ready()
                self._close_to(stage)
                self._msg("data_provided", day="2027-04-02")
                followup.handle_messages(self._ctx())
                routine.run(send=True, offline=True)
                self.assertEqual(server.messages, [])
                self.assertEqual(self._requests("erasure_objection"), [])
                self.assertEqual(self._case_now()["stage"], stage)

    def test_03_a_refusal_on_a_filed_case_builds_no_second_complaint_pack(self):
        from brokerrights import complaints
        self._close_to("complaint_filed")
        self._msg("refused", day="2027-04-02")
        followup.handle_messages(self._ctx())
        result = complaints.build_ready(self._ctx())
        self.assertEqual(result, {"built": 0, "no_authority": 0, "failed": 0})
        self.assertEqual(self._rows("SELECT id FROM complaints"), [])
        self.assertEqual(self._case_now()["stage"], "complaint_filed")

    def test_04_declining_a_more_info_task_never_moves_a_closed_case(self):
        for stage in self._CLOSED:
            with self.subTest(stage=stage):
                self._close_to(stage)
                task_id = self._task("more_info", {"message_id": 1}, key=stage)
                tasks.done(self.conn, task_id, outcome="declined")
                self.assertEqual(self._case_now()["stage"], stage)

    def test_05_a_hard_bounce_never_moves_a_filed_case_to_needs_address(self):
        for stage in self._CLOSED:
            with self.subTest(stage=stage):
                self._close_to(stage)
                inbound.apply_bounce(self.conn, self.request, hard=True, source="test")
                self.assertEqual(self._case_now()["stage"], stage)

    def test_06_a_confirmed_send_on_a_filed_case_opens_no_deadline(self):
        for stage in self._CLOSED:
            with self.subTest(stage=stage):
                self._close_to(stage)
                self.conn.execute("DELETE FROM deadlines")
                ref = f"BR-ABCDEFGH-{stage[:8].upper()}"
                self._extra_request(ref, "erasure_objection", "send_unknown")
                task_id = self._task("unknown_outcome", {"request_ref": ref}, key=ref)
                tasks.done(self.conn, task_id, outcome="was_sent")
                self.assertEqual(self._open_deadlines(), [])
                self.assertEqual(self._case_now()["stage"], stage)

    def test_07_a_completed_form_on_a_closed_case_opens_no_deadline(self):
        for stage in self._CLOSED:
            with self.subTest(stage=stage):
                self._close_to(stage)
                self.conn.execute("DELETE FROM deadlines")
                ref = f"BR-ABCDEFGH-{stage[:8].upper()}"
                request = self._extra_request(ref, "erasure_objection", "form_pending")
                task_id = self._task(
                    "web_form", {"request_id": int(request["id"]), "kind": "erasure_objection",
                                 "origin": "first_contact"}, key=ref)
                with self.assertRaises(UsageError):
                    tasks.done(self.conn, task_id, outcome="submitted")
                self.assertEqual(self._open_deadlines(), [])
                self.assertEqual(self._case_now()["stage"], stage)

    def test_08_a_form_not_possible_never_overwrites_a_closed_stage(self):
        for stage in self._CLOSED:
            with self.subTest(stage=stage):
                self._close_to(stage)
                ref = f"BR-ABCDEFGH-{stage[:8].upper()}"
                request = self._extra_request(ref, "erasure_objection", "form_pending")
                task_id = self._task(
                    "web_form", {"request_id": int(request["id"]), "kind": "erasure_objection",
                                 "origin": "first_contact"}, key=ref)
                tasks.done(self.conn, task_id, outcome="not_possible")
                self.assertEqual(self._case_now()["stage"], stage)

    def test_09_cases_resume_and_close_refuse_every_closed_stage(self):
        # FIX85: a person may close a filed case (the one open-case predicate, so health stops
        # naming it); every closed_* stage, and resume on any closed stage, stays refused.
        for stage in self._CLOSED:
            for verb, extra in (("resume", ()), ("close", ("--reason", "again"))):
                if verb == "close" and stage == "complaint_filed":
                    continue
                with self.subTest(stage=stage, verb=verb):
                    self._close_to(stage)
                    self.conn.execute("UPDATE cases SET paused_at = ?, paused_reason = 'x'",
                                      (util.utcnow_iso(),))
                    self.conn.commit()
                    with helpers.human_gate_passes():
                        code = self._run_cli("cases", verb, "BR-ABCDEFGH", *extra)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(self._case_now()["stage"], stage)

    def test_09b_a_person_may_close_a_filed_case_and_it_is_receipted(self):
        self._close_to("complaint_filed")
        with helpers.human_gate_passes():
            code = self._run_cli("cases", "close", "BR-ABCDEFGH", "--reason", "complaint settled")
        self.assertEqual(code, 0)
        row = self._case_now()
        self.assertEqual(row["stage"], "closed_by_human")
        self.assertIsNotNone(row["closed_at"])
        self.assertEqual(len(self._rows(
            "SELECT seq FROM receipts WHERE kind = 'human_decision' AND ref_table = 'cases'")), 1)

    def test_10_only_the_setter_writes_the_stage(self):
        import re
        root = Path(followup.__file__).resolve().parent
        pattern = re.compile(r"UPDATE\s+cases\s+SET\b(?:(?!\bWHERE\b).)*?\bstage\s*=", re.I | re.S)
        outside, inside = [], 0
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for func in ast.walk(tree):
                if not isinstance(func, ast.FunctionDef):
                    continue
                for node in ast.walk(func):
                    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                        continue
                    if func.name == "_set_case" and path.name == "followup.py":
                        inside += node.value == "stage = ?"
                    elif pattern.search(node.value):
                        outside.append(f"{path.name}:{node.lineno}")
        self.assertEqual(sorted(set(outside)), [])
        self.assertEqual(inside, 1)
        self.assertNotIn("_case_closed", (root / "tasks.py").read_text(encoding="utf-8"))


class TestSupersedeReplay(_FollowupBase):
    """FIX98: an extension reviewed late replays the silence escalation as a timely review would."""

    _today = TestTime._today
    _step = TestTime._step
    _send_step = TestTime._send_step
    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder
    _deadline_row = TestTime._deadline_row
    _run_cli = TestEraseDraft._run_cli
    _draft_tasks = TestEraseDraft._draft_tasks
    _release = TestEraseDraft._release

    def _escalated(self, *, draft=False):
        """Access silence escalated on 04-23 while the extension notice (04-01) waits for review."""
        self.cfg["routine"]["draft_erasure_on_silence"] = draft
        self.notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self._step("2027-04-23")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))

    def _review(self, day="2027-04-25"):
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (self.notice,))
        self._today(day)
        followup.handle_messages(self._ctx())

    def test_b_the_window_opens_again_from_the_extended_date_and_the_silence_repeats(self):
        self._escalated()
        letter, = self._requests("erasure_objection")
        self._review()
        self.assertEqual(self._case_now()["stage"], "access_sent")
        window, = self._deadline_row("reminder_window")
        self.assertEqual((window["status"], window["due_date"]), ("open", "2027-06-09"))
        letter = self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]
        self.assertEqual(letter["state"], "cancelled")
        self.assertTrue(letter["state_reason"].startswith("send gate:"), letter["state_reason"])
        self._step("2027-06-10")  # the extended date passed without an answer
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        again, = self._requests("erasure_objection")
        self.assertEqual((again["id"], again["state"], again["state_reason"]),
                         (letter["id"], "planned", None))

    def test_r15b_a_release_after_a_gate_cancelled_erasure_and_a_mode_switch_queues_the_letter(self):
        self._escalated(draft=False)
        letter, = self._requests("erasure_objection")
        self._review()  # the late-reviewed extension: the send gate cancels the unsent erasure
        cancelled = self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertTrue(cancelled["state_reason"].startswith("send gate:"), cancelled["state_reason"])
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self._msg("data_provided", day="2027-04-26")
        self._today("2027-04-26")
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._draft_tasks()), 1)  # a draft is written: the cancelled row is no live letter
        code, out = self._release()
        self.assertEqual(code, 0, out)
        self.assertNotIn("nothing new was queued", out)
        queued, = self._requests("erasure_objection")
        self.assertEqual((queued["id"], queued["state"], queued["state_reason"]),
                         (letter["id"], "planned", None))
        self.assertEqual(self._draft_tasks(), [])

    def _switch_draft_mode(self, server, on):
        path = self.home / "config.toml"
        a, b = "draft_erasure_on_silence = false", "draft_erasure_on_silence = true"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace(a, b) if on else text.replace(b, a), encoding="utf-8")
        self.cfg["routine"]["draft_erasure_on_silence"] = on
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)  # the person re-consents

    def test_fix110_16b2_one_release_sends_the_letter_the_person_read(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        self._switch_draft_mode(server, False)
        self._escalated(draft=False)
        self._review()  # the late extension: the send gate cancels the unsent erasure letter
        self._switch_draft_mode(server, True)
        self._step("2027-06-10")  # the extended date passed in silence: a draft is written
        read = json.loads(self._draft_tasks()[0]["payload_json"])
        self.conn.commit()
        code, out = self._release()
        self.assertEqual(code, 0, out)
        os.environ["BR_TODAY"] = "2027-06-11"
        routine.run(send=True, offline=True)
        subjects = [str(email.message_from_bytes(m["data_bytes"], policy=email.policy.default)["subject"])
                    for m in server.messages]
        self.assertEqual(len(subjects), 1, f"release said {out.strip()!r} and the send run sent {subjects}")
        self.assertIn(read["letter_ref"], subjects[0], "the letter sent is not the draft the person read")

    def test_fix111_rb1_a_release_refuses_a_stale_draft_while_a_gate_cancelled_letter_waits(self):
        self._escalated(draft=False)
        letter, = self._requests("erasure_objection")
        self._review()  # the late extension: the send gate cancels the unsent erasure letter
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self._msg("data_provided", day="2027-04-26")
        self._today("2027-04-26")
        followup.handle_messages(self._ctx())
        self.assertEqual(len(self._draft_tasks()), 1)
        # the broker's address changed after the person was shown the draft: the draft is out of date
        self.conn.execute("UPDATE broker_contacts SET status = 'dead' WHERE id = ?", (self.old_contact,))
        self._contact("privacy@pt-people.example", "privacy_email")
        self.conn.commit()
        code, out = self._release()
        self.assertEqual(code, 2, out)
        row = self._rows("SELECT state, state_reason FROM requests WHERE id = ?", letter["id"])[0]
        self.assertEqual(row["state"], "cancelled")  # nothing was revived on the strength of the stale draft
        self.assertTrue(row["state_reason"].startswith("send gate:"), row["state_reason"])
        self.assertEqual(len(self._draft_tasks()), 1)  # a new draft waits for the person to read

    def test_fix111_rp8_an_extension_with_no_silence_of_its_chain_reopens_no_window(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE kind = 'reminder_window'")
        self.assertEqual(self._rows("SELECT 1 FROM incidents WHERE kind = 'silence'"), [])
        followup._supersede_silence(self.conn, self.case, self.request, _dt.date(2027, 6, 7))
        window, = self._deadline_row("reminder_window")
        self.assertEqual((window["status"], window["due_date"]), ("missed", "2027-04-22"))

    def test_b_a_later_pause_that_moves_the_extended_date_moves_the_window_too(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-06T15:00:00Z'")
        notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self._step("2027-04-08")
        reminder, = self._requests("reminder")
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = '2027-04-08' "
                          "WHERE id = ?", (reminder["id"],))
        self._window(reminder, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (notice,))
        self._today("2027-04-12")
        followup.handle_messages(self._ctx())
        # an ID pause, once answered, moved the extended date from 06-07 to 07-07 (_resume_one)
        self.conn.execute("UPDATE deadlines SET due_date = '2027-07-07', paused_days = 30 "
                          "WHERE kind = 'extended_response'")
        self._send_step("2027-06-14")
        window, = self._deadline_row("reminder_window")
        self.assertEqual((window["status"], window["due_date"]), ("open", "2027-07-09"))
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self._send_step("2027-07-10")
        self.assertEqual(self._case_now()["stage"], "escalation_ready")

    def test_c_the_unsent_silence_draft_is_withdrawn_with_its_task(self):
        self._escalated(draft=True)
        self.assertEqual(len(self._draft_tasks()), 1)
        self._review()
        self.assertEqual(self._draft_tasks(), [])
        task, = self._draft_tasks("done")
        self.assertEqual(json.loads(task["decision_json"])["decision"], "draft_discarded")
        code, _ = self._release()
        self.assertEqual(code, 2)  # nothing to release: no letter can go on a withdrawn reason
        self.assertEqual(self._requests("erasure_objection"), [])

    def test_c_a_letter_the_person_released_stays(self):
        self._escalated(draft=True)
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter, = self._requests("erasure_objection")
        self._review()
        self.assertEqual(self._rows("SELECT state FROM requests WHERE id = ?",
                                    letter["id"])[0][0], letter["state"])
        self.assertNotEqual(letter["state"], "cancelled")

    def test_n1_a_released_draft_is_not_held_by_the_silence_gate(self):
        """Without the FIX82 exemption a released letter would wait for the reminder window."""
        from brokerrights import mailer
        self._escalated(draft=True)
        code, _ = self._release()
        self.assertEqual(code, 0)
        letter, = self._requests("erasure_objection")
        self.assertIsNone(mailer.silence_gate(self.conn, letter, _dt.date(2027, 4, 21)))

    def test_d_a_sent_erasure_keeps_the_stage_erasure_sent(self):
        self._escalated()
        self.conn.execute("UPDATE requests SET state = 'sent' WHERE kind = 'erasure_objection'")
        self._review()
        self.assertEqual(self._case_now()["stage"], "erasure_sent")
        self.assertEqual(self._requests("erasure_objection")[0]["state"], "sent")
        self.assertEqual(self._deadline_row("reminder_window")[0]["status"], "open")

    def test_a_a_late_access_extension_withdraws_the_access_silence_while_the_erasure_silence_holds(self):
        self._escalated()
        case = self._case_now()
        followup._open_task(self.conn, "complaint_filing", case, "silence_access", {})
        followup._open_task(self.conn, "complaint_filing", case, "silence_erasure", {})
        followup._incident(self.conn, case, "silence", None,
                           {"request_ref": "BR-ABCDEFGH-02", "reason": "silence_erasure"}, source="deadline")
        followup._set_case(self.conn, case, stage="escalation_ready", reason="silence_erasure")
        self._review()
        tasks = dict(self._rows("SELECT task_key, status FROM human_tasks WHERE kind = 'complaint_filing'"))
        self.assertEqual(tasks, {"silence_access": "dismissed", "silence_erasure": "open"})
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_erasure"))

    def test_a_an_access_extension_never_withdraws_an_erasure_silence(self):
        self.notice = self._msg("extension", day="2027-04-01", needs_review=1)
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF,
                      receipt="2027-03-20")
        self._window(self._request(self.case, "reminder", "BR-ABCDEFGH-09", "BR-ABCDEFGH-02",
                                   receipt="2027-04-08"), "2027-04-08", "2027-04-22")
        self._step("2027-04-23")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_erasure"))
        self._review()
        self.assertEqual(len(self._deadline_row("extended_response")), 1)  # the notice was accepted
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_erasure"))
        self.assertEqual(self._deadline_row("reminder_window")[0]["status"], "missed")


class TestWindowAttribution(_FollowupBase):
    """FIX103 (R15-A, m3): one attribution of a reply to a date; a late review reads as a timely one for the window."""

    _today = TestTime._today
    _step = TestTime._step
    _send_step = TestTime._send_step
    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder

    def _late_reply(self, reply_day, late=True, cls="data_provided"):
        """The reminder went on 04-08 (window to 04-22); the reply, received on *reply_day*, is reviewed after 04-23."""
        from brokerrights import complaints
        self.complaints = complaints
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T10:00:00Z' WHERE id = ?", (reminder["id"],))
        self.mid = self._msg(cls, day=reply_day, needs_review=1 if late else 0)
        self._step(reply_day)
        self._step("2027-04-23")
        if late:
            case = self._case_now()
            self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (self.mid,))
            self._today("2027-04-25")
            followup.handle_messages(self._ctx())

    def _ready_and_filing(self):
        return (self._rows("SELECT reason FROM complaints WHERE status = 'ready'"),
                self._rows("SELECT 1 FROM human_tasks WHERE kind = 'complaint_filing' AND status = 'open'"))

    def _window_outcome(self):
        window = self._rows("SELECT * FROM deadlines WHERE kind = 'reminder_window'")[0]
        return followup.deadline_outcome(self.conn, window, _dt.date(2027, 4, 25))

    def test_a_reply_inside_the_window_reviewed_late_leaves_no_ready_pack_and_the_window_met(self):
        self._late_reply("2027-04-20")
        self.assertEqual(self._ready_and_filing(), ([], []))
        self.assertEqual(self._window_outcome(), ("met", _dt.date(2027, 4, 20)))

    def test_a_reply_before_the_reminder_reviewed_late_leaves_no_ready_pack(self):
        self._late_reply("2027-04-07")
        self.assertEqual(self._ready_and_filing(), ([], []))
        self.assertEqual(self._window_outcome()[0], "met")

    def test_the_facts_of_a_late_reviewed_in_time_reply_say_nothing_of_an_unanswered_window(self):
        self._late_reply("2027-04-03")
        self.assertEqual(self._ready_and_filing(), ([], []))
        case = self._case_now()
        facts = self.complaints._facts(self.conn, case, self.complaints._sent_requests(self.conn, int(case["id"])),
                                       "en", _dt.date(2027, 4, 25))
        self.assertIn("(after the reminder) ended on 22 April 2027; a reply was recorded in time", facts)
        self.assertNotIn("no substantive reply had been recorded", facts)

    def test_a_reply_after_the_window_still_leaves_the_pack_and_the_window_missed(self):
        self._late_reply("2027-04-24")  # after 04-22: the silence was real when it escalated
        ready, filing = self._ready_and_filing()
        self.assertEqual([r["reason"] for r in ready], ["silence_access"])
        self.assertEqual(len(filing), 1)
        self.assertEqual(self._window_outcome()[0], "missed")

    def _silence_access_left(self):
        """The silence_access packs still ready and the filing tasks of that pack still open."""
        return (self._rows("SELECT 1 FROM complaints WHERE reason = 'silence_access' AND status = 'ready'"),
                self._rows("SELECT 1 FROM human_tasks WHERE kind = 'complaint_filing' "
                           "AND task_key = 'silence_access' AND status = 'open'"))

    def test_r16_2_a_late_reviewed_reply_of_every_class_in_the_window_leaves_no_silence_pack(self):
        for cls in ("refused", "no_data", "erasure_confirmed"):
            with self.subTest(cls=cls):
                self.setUp()
                self._late_reply("2027-04-20", cls=cls)
                self.assertEqual(self._silence_access_left(), ([], []))

    def test_r16_2_a_late_reviewed_reply_of_every_class_after_the_window_keeps_the_silence_pack(self):
        for cls in ("refused", "no_data", "erasure_confirmed"):
            with self.subTest(cls=cls):
                self.setUp()
                self._late_reply("2027-04-24", cls=cls)  # the silence was real when it escalated
                ready, filing = self._silence_access_left()
                self.assertEqual((len(ready), len(filing)), (1, 1))

    def test_16b_minor_1_a_reply_after_the_window_never_marks_the_window_met(self):
        self._late_reply("2027-04-24", late=False)  # on file before the escalation run, after the window's last day
        window = self._rows("SELECT * FROM deadlines WHERE kind = 'reminder_window'")[0]
        self.assertNotEqual(window["status"], "met")
        self.assertNotEqual(followup.deadline_outcome(self.conn, window, _dt.date(2027, 4, 25))[0], "met")

    def test_the_window_read_met_is_closed_by_the_escalation_run(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T10:00:00Z' WHERE id = ?", (reminder["id"],))
        self._msg("data_provided", day="2027-04-20")
        self._step("2027-04-21")
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE kind = 'reminder_window'")[0][0], "met")

    def test_m3_a_readdress_letter_gets_no_reminder_after_a_timely_access_extension(self):
        from brokerrights import mailer
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        readdress = self._request(self.case, "readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-03-07")
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-07T10:00:00Z' WHERE id = ?", (readdress["id"],))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0],
                              _dt.date(2027, 3, 7))
        self._msg("extension", day="2027-03-20")
        self._step("2027-03-20")
        own = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'",
                         readdress["id"])[0]
        self.assertEqual(followup.deadline_outcome(self.conn, own, _dt.date(2027, 4, 10))[0], "extended")
        self._step("2027-04-10")  # past the readdress letter's own date plus the grace, before the extended date
        self.assertEqual([r["ref"] for r in self._rows("SELECT ref FROM requests WHERE kind = 'reminder'")], [])

    def _readdress(self, day, receipt):
        from brokerrights import mailer
        readdress = self._request(self.case, "readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt=receipt)
        self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?", (day + "T10:00:00Z", readdress["id"]))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0],
                              _dt.date.fromisoformat(receipt))
        return self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0]

    def test_r16_1_an_extension_on_a_readdress_letter_leaves_the_silence_erasure_to_the_gate(self):
        from brokerrights import mailer
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        readdress = self._readdress("2027-03-07", "2027-03-07")
        mid = self._msg("extension", day="2027-03-20")
        self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?", (readdress["id"], mid))
        self._step("2027-03-20")
        extended = self._rows("SELECT * FROM deadlines WHERE kind = 'extended_response'")
        self.assertEqual([r["request_id"] for r in extended], [readdress["id"]])
        reminder_day = _dt.date.fromisoformat(extended[0]["due_date"]) + _dt.timedelta(days=3)
        self._step(reminder_day.isoformat())
        (reminder,) = self._requests("reminder")
        self.assertEqual(reminder["parent_ref"], readdress["ref"])
        window_due = reminder_day + _dt.timedelta(days=14)
        self.conn.execute("UPDATE requests SET state = 'sent', sent_at = ?, receipt_date = ? WHERE id = ?",
                          (reminder_day.isoformat() + "T10:00:00Z", reminder_day.isoformat(), reminder["id"]))
        self._window(reminder, reminder_day.isoformat(), window_due.isoformat())
        escalation_day = window_due + _dt.timedelta(days=1)
        self._step(escalation_day.isoformat())
        (erasure,) = self._requests("erasure_objection")
        root = self._rows("SELECT * FROM requests WHERE id = ?", self.request["id"])[0]
        # the silence is read against the chain's current date (the extension on the readdress letter), not A's own
        self.assertEqual(followup.silence_verdict(self.conn, root, escalation_day)[0], "ok")
        self.assertIsNone(mailer.silence_gate(self.conn, erasure, escalation_day))

    def test_16b_1_a_readdress_letter_made_after_an_extension_gets_no_early_reminder(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self._msg("extension", day="2027-03-20")
        self._step("2027-03-20")  # extended to 2027-06-07 on the access letter
        readdress = self._readdress("2027-03-22", "2027-03-22")
        own = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'",
                         readdress["id"])[0]
        self.assertEqual(own["due_date"], "2027-04-22")
        self.assertEqual(followup.deadline_outcome(self.conn, own, _dt.date(2027, 4, 25))[0], "extended")
        current = followup.chain_current_response(self.conn, readdress)
        self.assertEqual((current["kind"], current["due_date"]), ("extended_response", "2027-06-07"))
        for day in ("2027-04-25", "2027-05-10", "2027-06-08"):
            self._step(day)
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._rows("SELECT reason FROM complaints WHERE status = 'ready'"), [])
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self._step("2027-06-10")  # past the extended date plus the grace: the chain's reminder is owed now
        (reminder,) = self._requests("reminder")
        self.assertEqual(reminder["parent_ref"], ACCESS_REF)

    def test_16b_1_the_superseded_readdress_row_does_not_keep_the_case_off_h023(self):
        from brokerrights import health  # noqa: PLC0415
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self._msg("extension", day="2027-03-20")
        self._step("2027-03-20")
        self._readdress("2027-03-22", "2027-03-22")
        # the chain's extended row ran out and nothing follows it: the readdress letter's superseded statutory row
        # (open for ever, outcome extended) must not hide that from H023
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE kind = 'extended_response'")
        self._today("2027-06-20")
        open_rows = self._rows("SELECT * FROM deadlines WHERE status = 'open'")
        self.assertEqual([(r["kind"], r["due_date"]) for r in open_rows], [("statutory_response", "2027-04-22")])
        self.assertEqual(followup.deadline_outcome(self.conn, open_rows[0], _dt.date(2027, 6, 20))[0], "extended")
        found = {f["code"] for f in health.check(self.conn, config.load_config())}
        self.assertIn("H023", found)

    def test_fix111_e2_a_stored_request_id_is_trusted_only_for_an_in_reply_to_link(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T10:00:00Z' WHERE id = ?", (reminder["id"],))
        for method, answered in (("ref_and_domain", reminder["ref"]), ("domain_only", reminder["ref"]),
                                 ("in_reply_to", ACCESS_REF)):
            mid = self._msg("data_provided", day="2027-04-15")  # linked to the access request by the matcher
            self.conn.execute("UPDATE messages SET match_method = ? WHERE id = ?", (method, mid))
            row = self._rows("SELECT * FROM messages WHERE id = ?", mid)[0]
            self.assertEqual(row["request_id"], self.request["id"])
            self.assertEqual(followup._reply_request(self.conn, self.case["id"], row)["ref"], answered, method)

    def test_at6_a_statutory_row_read_extended_makes_the_letter_obsolete_not_early(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        row = self._rows("SELECT * FROM deadlines WHERE request_id = ?", self.request["id"])[0]
        with mock.patch.object(followup, "chain_current_response", return_value=row), \
                mock.patch.object(followup, "deadline_outcome", return_value=("extended", None)):
            verdict, reason = followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 10))
        self.assertEqual(verdict, "obsolete")
        self.assertIn("moved to", reason)


if __name__ == "__main__":
    unittest.main()
