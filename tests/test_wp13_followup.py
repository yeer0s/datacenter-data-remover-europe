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
        self.assertIn("ended on 5 April 2027; the time limit had not yet been closed",
                      self._complaint_facts())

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
        self.assertEqual(self._deadline_row("reminder_window")[0]["status"], "cancelled")
        self.assertEqual(self._requests("reminder")[0]["state"], "sent")  # a sent letter stays
        self._step("2027-04-23")
        self.assertEqual(self._rows("SELECT 1 FROM complaints"), [])
        self.assertEqual(self._case_now()["stage"], "access_sent")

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
        for stage in self._CLOSED:
            for verb, extra in (("resume", ()), ("close", ("--reason", "again"))):
                with self.subTest(stage=stage, verb=verb):
                    self._close_to(stage)
                    self.conn.execute("UPDATE cases SET paused_at = ?, paused_reason = 'x'",
                                      (util.utcnow_iso(),))
                    self.conn.commit()
                    with helpers.human_gate_passes():
                        code = self._run_cli("cases", verb, "BR-ABCDEFGH", *extra)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(self._case_now()["stage"], stage)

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


if __name__ == "__main__":
    unittest.main()
