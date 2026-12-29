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

from brokerrights import (classify, cli, clock, config, db, drafting, followup, inbound, paths, routine,
                          safety, subjects, tasks, util)
from brokerrights.errors import UsageError
from tools.fakesmtp import FakeSMTP
from tests import helpers

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replies"
RECEIPT = "2027-03-05"
MID_DAY = "T12:00:00Z"


def _stamp(day: str) -> str:
    """FIX126 (R19 4d): the UTC stamp of 12:00 LOCAL on *day*, as the injected clock reads it (``util.now_local`` is 12:00
    local on the test day), so a reply is never stamped in the future of the clock whatever the zone (UTC+13 included)."""
    noon = _dt.datetime.combine(_dt.date.fromisoformat(day), _dt.time(12, 0))
    noon = noon.replace(tzinfo=clock.LOCAL_TZ) if clock.LOCAL_TZ is not None else noon.astimezone()
    return noon.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _FollowupBase(unittest.TestCase):
    """One home, one broker, one case with a sent access request and its deadline."""

    #: R44: False in test_wp28_confirm_date, whose tests are the gate itself (no stand-in person)
    CONFIRMS_SHOWN_DATES = True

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
        # R44: these tests of the date arithmetic expect the letter a changed date calls for; under the owner's ruling
        # a person confirms that date first (inert when a step opened no confirm_date task; the gate: test_wp28)
        if self.CONFIRMS_SHOWN_DATES:
            confirm = helpers.person_confirms_shown_dates()
            confirm.__enter__()
            self.addCleanup(confirm.__exit__, None, None, None)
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
             _stamp(day), cls, needs_review, excerpt, json.dumps(links or []), now))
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
        # R45 (rule 2) changed this test: a paused date is a date a pause changed, so the pack states no response date
        # for it ("date_changed") instead of "suspended since"
        words = {"met": "a reply was recorded in time", "missed": "no substantive reply",
                 "open": "had not yet been closed", "cancelled": "was cancelled",
                 "date_changed": "its response date is not stated here"}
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
        agree("date_changed", "2027-04-20")
        self.conn.execute("UPDATE deadlines SET paused_from = NULL, status = 'cancelled' "
                          "WHERE id = ?", (row,))
        agree("cancelled", "2027-04-20")

    def test_fix68_a_deadline_paused_by_an_id_demand_is_told_as_not_stated_not_ended(self):
        # R45 (rule 2) changed this test: the pack said "suspended since 2 April 2027"; a date a pause changed now gets
        # no response date in the pack at all (the date arithmetic is unchanged: the row is still "paused")
        self._msg("id_request", day="2027-04-02")
        followup.handle_messages(self._ctx())
        self._today("2027-04-20")  # past the 5 April date, the program's own clock is suspended
        shown = self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]
        self.assertEqual(followup.deadline_outcome(self.conn, shown)[0], "paused")
        from brokerrights import complaints
        text = self._complaint_facts()
        self.assertIn(complaints._FACT["en"]["date_changed"], text)
        self.assertNotIn("ended on", text)
        self.assertNotIn("no substantive reply", text)
        self.assertTrue(self._timeline_detail()[0].endswith("; date_changed"))
        pt = self._complaint_facts("pt")
        self.assertIn(complaints._FACT["pt"]["date_changed"], pt)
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
        gate = mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 21))
        self.assertIsNotNone(gate)  # the incident is keyed on the root, the letter on the readdress ref (OE4)
        self.assertEqual(gate[0], "held")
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
        # the access row is met by the reply below (R20-B: a row stored met with no reply on file is not trusted, so the
        # fixture no longer forces it; the access letter left before that reply)
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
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
        # both sides read the one injected-clock stamp (``_stamp``), so the result cannot depend on the machine time zone
        self._msg("data_provided", day="2027-04-10")  # received_at = 12:00 local on the day, as UTC
        stamp = _stamp("2027-04-10")
        one_second_before = (_dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                             - _dt.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        case_id = int(self.case["id"])

        def request_sent_at(value):
            self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?",
                              (value, self.request["id"]))
            return self.conn.execute("SELECT * FROM requests WHERE id = ?",
                                     (self.request["id"],)).fetchone()

        same = request_sent_at(stamp)
        self.assertEqual(followup._substantive_replies(self.conn, case_id, same), [])
        self.assertFalse(followup._substantive_reply(self.conn, case_id, same))
        before = request_sent_at(one_second_before)
        self.assertEqual(followup._substantive_replies(self.conn, case_id, before), [stamp])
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
        self.assertEqual(followup._substantive_replies(self.conn, case_id, access), [_stamp("2027-03-10")])
        self.assertEqual(followup._substantive_replies(self.conn, case_id, erasure), [_stamp("2027-03-25")])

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


class Round42ResumeDate(_FollowupBase):
    """R42 (finding A): an ID answer ends only the pause it answers.  An open ``more_info`` task keeps the response
    date paused whatever ID answer is on file; when the task is done the date restarts from the day it was done, and
    the days of earlier pauses stay counted.  Dates: receipt 2027-03-05, response due 2027-04-05 (a Monday).  Each
    test says how it is RED on b51199f (by an assertion)."""

    def _deadline_now(self):
        return self._rows("SELECT * FROM deadlines WHERE id = ?", self.deadline)[0]

    def _step(self, day):
        os.environ["BR_TODAY"] = day
        followup.step(self._ctx())

    def _send_id_letter(self, receipt):
        letter = self._requests("id_wall_reply")[0]
        self.conn.execute("UPDATE requests SET state = 'sent', receipt_date = ? WHERE id = ?", (receipt, letter["id"]))

    def _answer_more_info(self, day, outcome="answered_by_human"):
        os.environ["BR_TODAY"] = day
        task = self._tasks("more_info")[0]
        return tasks.done(self.conn, int(task["id"]), outcome=outcome, today=util.today_local())

    def _late_letters(self):
        return self._rows("SELECT kind FROM requests WHERE kind IN ('reminder', 'erasure_objection') ORDER BY id")

    def test_a_id_answered_then_more_info_stays_paused_until_the_task_is_done(self):
        # The order of the codex report.  RED on b51199f: the step of 04-08 resumes the new pause at once (the ID
        # answer of 04-06 is read first), so paused_from is None and later steps plan a reminder
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-06")
        self._step("2027-04-07")
        first = self._deadline_now()
        self.assertEqual((first["paused_from"], first["paused_days"], first["due_date"]), (None, 4, "2027-04-09"))

        self._msg("more_info_request", day="2027-04-08")
        self._step("2027-04-08")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"]), ("2027-04-08", 4))
        self.assertEqual(len(self._tasks("more_info")), 1)

        self._step("2027-04-14")  # the old date (04-09) has passed: still paused, no letter
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-08")
        self.assertEqual(self._late_letters(), [])
        self.assertIsNone(followup._resume_date(self.conn, self._deadline_now()))

        self._answer_more_info("2027-04-15")
        row = self._deadline_now()
        # 4 days of the ID pause stay counted, 7 days (04-08 to 04-15) of this one are added
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 11, "2027-04-16"))
        self.assertEqual(self._late_letters(), [])

    def test_b_more_info_then_id_demand_waits_for_both_answers(self):
        # RED on b51199f: the sent ID letter (04-05) resumes the date on 04-06 while the more_info task is open
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("id_request", day="2027-04-03")
        self._step("2027-04-03")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")  # one pause, from the first demand
        self._send_id_letter("2027-04-05")
        self._step("2027-04-06")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self._answer_more_info("2027-04-09")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 7, "2027-04-12"))

    def test_c_more_info_answered_first_then_the_id_letter_restarts_the_date(self):
        # Guard (green on b51199f too): the task is done while the ID letter is still unsent; the later ID answer
        # restarts the date on its receipt day, the last answer of this pause
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("id_request", day="2027-04-03")
        self._step("2027-04-03")
        self._answer_more_info("2027-04-04")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")  # the ID letter is still unsent
        self._send_id_letter("2027-04-06")
        self._step("2027-04-07")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"]), (None, 4))

    def test_d_both_demands_in_one_run_wait_for_the_task(self):
        # Both demands unread until one run.  RED on b51199f once the ID letter is sent: the date resumes on its
        # receipt day with the task still open
        self._msg("id_request", day="2027-04-02")
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-03")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self._send_id_letter("2027-04-05")
        self._step("2027-04-06")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self._answer_more_info("2027-04-08")
        self.assertEqual(self._deadline_now()["paused_days"], 6)

    def test_e_a_dismissed_more_info_task_never_restarts_the_date(self):
        # RED on b51199f: the ID answer of the earlier pause resumes the new pause as soon as the task is dismissed
        # (indeed at once).  After R42 the date stays paused (Health H024 names it)
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-06")
        self._step("2027-04-07")
        self._msg("more_info_request", day="2027-04-08")
        self._step("2027-04-08")
        task = self._tasks("more_info")[0]
        tasks.dismiss(self.conn, int(task["id"]), "invented reason for the test")
        self._step("2027-04-20")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-08")
        self.assertEqual(self._late_letters(), [])

    def test_f_a_declined_more_info_task_restarts_the_date_from_the_decline(self):
        # RED on b51199f: the date restarted on 04-08 (the step that paused it), not on the day of the decline
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-06")
        self._step("2027-04-07")
        self._msg("more_info_request", day="2027-04-08")
        self._step("2027-04-08")
        self._answer_more_info("2027-04-12", outcome="declined")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-08")  # tasks done resumes only an answer
        self._step("2027-04-12")  # the next run resumes from the done task (status done, outcome declined)
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"]), (None, 8))

    def test_g_an_id_answer_before_the_pause_never_ends_it(self):
        # The unit rule.  RED on b51199f: _resume_date returns the ID receipt date (04-06) for a pause from 04-08
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-06")
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-08', paused_days = 4 WHERE id = ?",
                          (self.deadline,))
        self.assertIsNone(followup._resume_date(self.conn, self._deadline_now()))
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-06' WHERE id = ?", (self.deadline,))
        self.assertEqual(followup._resume_date(self.conn, self._deadline_now()).isoformat(), "2027-04-06")


class Round42bDamagedHome(_FollowupBase):
    """R42b: a home that v0.3.1 to v0.4.1 damaged (finding A).  The old rule restarted a paused response date while a
    ``more_info`` task of its pause was open; v0.4.2 must send no reminder, erasure letter or silence pack of that request
    while the task is open (``silence_verdict``, reason ``_HELD_BY_INFO``), pauses the date again from the task's stamp
    (``repause_early_restart``: on every run, and in ``tasks done`` / ``tasks dismiss`` before the task closes), and
    counts no day twice.  The damaged home is built as v0.4.1 left it: the R42 steps make the pause and the task, then
    the row is written restarted (``paused_from`` NULL, ``paused_days`` and ``due_date`` as ``_resume_one`` wrote them),
    task open.  Each test that is RED on R42 (this patch's parent) says how, by an assertion."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _send_id_letter = Round42ResumeDate._send_id_letter
    _answer_more_info = Round42ResumeDate._answer_more_info
    _late_letters = Round42ResumeDate._late_letters
    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder

    def _codex_home(self):
        """The codex order: ID demand 04-02, ID answer received 04-06, date restarted on 04-07 (4 days, due 04-09), more
        information asked on 04-08 (pause and task stamped 04-08).  v0.4.1's next run then restarted it on max(04-06,
        04-08) = 04-08: no day added, so ``paused_days`` 4 and due 04-09 stay as they were."""
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-06")
        self._step("2027-04-07")
        self._msg("more_info_request", day="2027-04-08")
        self._step("2027-04-08")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-08")
        self._damage(4, "2027-04-09")

    def _damage(self, paused_days, due):
        self.conn.execute("UPDATE deadlines SET paused_from = NULL, paused_days = ?, due_date = ? WHERE id = ?",
                          (paused_days, due, self.deadline))

    def test_a_the_silence_of_a_restarted_date_waits_for_the_open_task(self):
        # RED on R42: the restarted date (due 04-09) reads missed, so on 04-20 the verdict is ok and the reminder, the
        # erasure letter and the silence pack may go
        self._codex_home()
        day = _dt.date(2027, 4, 20)
        self.assertEqual(followup.silence_verdict(self.conn, self.request, day), ("early", followup._HELD_BY_INFO))
        self.assertEqual(followup.silence_verdict(self.conn, self.request, day, reminder=True)[0], "early")
        self.assertEqual(tasks._HELD_BY_INFO, followup._HELD_BY_INFO)  # the reader compares the same text
        self.assertNotEqual(followup._HELD_BY_INFO, tasks._HELD_BY_PAUSE)

    def test_b_the_next_run_pauses_the_date_again_and_sends_nothing(self):
        # RED on R42: the run of 04-14 leaves the row running, plans the reminder and writes the date missed
        self._codex_home()
        self._step("2027-04-14")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["status"]), ("2027-04-08", 4, "open"))
        self.assertEqual(self._late_letters(), [])

    def test_c_after_the_task_the_date_restarts_from_that_day_and_nothing_goes_the_same_day(self):
        # The old date (04-09) has long passed when the task is done.  RED on R42: on 04-15 the run sends the reminder at
        # once, before the broker could answer.  Now the home ends as the undamaged one does (Round42ResumeDate test_a)
        self._codex_home()
        self._step("2027-04-14")
        self._answer_more_info("2027-04-15")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 11, "2027-04-16"))
        self._step("2027-04-15")
        self.assertEqual(self._late_letters(), [])
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 15))[0], "early")

    def test_d_a_task_done_before_any_run_after_the_upgrade_restarts_the_date_from_that_day(self):
        # RED on R42: tasks done resumes only a paused row, so the row keeps (None, 4, 04-09) and the next run reminds
        self._codex_home()
        self._answer_more_info("2027-04-15")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 11, "2027-04-16"))

    def test_e_no_day_is_counted_twice_when_the_id_answer_came_after_the_demand(self):
        # More information asked 04-02, then an ID demand; the ID answer received 04-05.  v0.4.1 restarted the date on
        # 04-05 and added 3 days.  The repair takes those 3 off again, so the task done on 04-09 counts 04-02 to 04-09
        # once: 7 days, due 04-12, as in the undamaged home (Round42ResumeDate test_b).  RED on R42: 3 + 0 (the date is
        # never repaused).  A repair that kept the 3 days would end with 10.
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("id_request", day="2027-04-03")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-05")
        self._step("2027-04-06")
        self._damage(3, clock.response_due(_dt.date.fromisoformat(RECEIPT), 3).isoformat())
        self._step("2027-04-07")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"]), ("2027-04-02", 0))
        self._answer_more_info("2027-04-09")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 7, "2027-04-12"))

    def test_f_a_task_dismissed_after_the_upgrade_leaves_the_date_paused_as_in_any_home(self):
        # RED on R42: the dismissal leaves the restarted date running, and the run of 04-20 reminds
        self._codex_home()
        task = self._tasks("more_info")[0]
        tasks.dismiss(self.conn, int(task["id"]), "invented reason for the test")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-08")
        self._step("2027-04-20")
        self.assertEqual(self._late_letters(), [])

    def test_g_a_task_dismissed_before_the_upgrade_leaves_the_ordinary_rules(self):
        # Guard (green on R42 too): a task v0.4.1 already closed cannot be told from one whose date restarted rightly, so
        # nothing holds or repairs that date; the reminder follows the date the old version left
        self._codex_home()
        self.conn.execute("UPDATE human_tasks SET status = 'dismissed', done_at = ? WHERE kind = 'more_info'",
                          (util.utcnow_iso(),))
        # R44b: the row carries 4 paused days, so under the owner's ruling (R44) its silence waits for a person, not the
        # automatic "ok" of R42b; the stand-in person of _FollowupBase confirms the date the run shows, and the ordinary
        # rules then follow that date (the reminder below)
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 20)),
                         ("early", followup.AWAITS_CONFIRMATION))
        self._step("2027-04-20")
        self.assertIsNone(self._deadline_now()["paused_from"])
        self.assertEqual([r["kind"] for r in self._late_letters()], ["reminder"])

    def test_h_a_task_without_the_pause_stamp_holds_and_repairs_nothing(self):
        # Guard: a more_info task with no paused_from paused no date (it came with no open date), so the ordinary rules
        self._codex_home()
        task = self._tasks("more_info")[0]
        payload = json.loads(task["payload_json"])
        payload.pop("paused_from")
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (json.dumps(payload), task["id"]))
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 20))[0], "ok")
        self._step("2027-04-14")
        self.assertIsNone(self._deadline_now()["paused_from"])

    def test_i_a_task_of_the_access_request_never_holds_the_erasure_letters_own_date(self):
        # Guard: the erasure letter is its own request with its own date; the access request's task holds only the
        # access request's silence
        self._codex_home()
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-08", ACCESS_REF)
        self._deadline(self.case, erasure, "2027-04-05")
        day = _dt.date(2027, 4, 20)
        # R44b: the task never holds the erasure letter (no _HELD_BY_INFO); the ruling holds it instead, because the
        # erasure letter after silence belongs to the access chain whose date the pause changed (R44 design 1: the
        # access chain's date must be confirmed first).  Before R44 the guard read "ok" here.
        self.assertEqual(followup.silence_verdict(self.conn, erasure, day), ("early", followup.AWAITS_CONFIRMATION))
        self.assertNotEqual(followup.silence_verdict(self.conn, erasure, day)[1], followup._HELD_BY_INFO)
        self.assertEqual(followup.silence_verdict(self.conn, self.request, day)[0], "early")

    def test_j_a_window_held_by_the_task_does_not_follow_the_case(self):
        # The reminder v0.4.1 sent: its window has run out, and its escalation waits for the person (the task), as a
        # window held by a paused date does (R31).  RED on R42: the window reads ok, so it "follows" the case
        self._codex_home()
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-12", "2027-04-26")
        window = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'reminder_window'", reminder["id"])[0]
        self.assertFalse(tasks._window_follows(self.conn, self._case_now(), window, _dt.date(2027, 4, 28)))


class Round42eFormPause(_FollowupBase):
    """R42e (G1): a web form resubmitted while a demand about the same request is unanswered.  Before R42e the form
    cancelled the paused row (or left it missed) and opened a new date running, so the reminder could go while the
    ``more_info`` task was open (I32).  Now the new date is paused from the form's day (``followup.hold_form_date``) and
    restarts when the task is done, adding only the days from the form on.  Dates: receipt 2027-03-05, response due
    2027-04-05 (a Monday); a form on 2027-04-07 opens a date due 2027-05-07 (a Friday).  Each test that is RED on R42d
    says how, by an assertion."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _send_id_letter = Round42ResumeDate._send_id_letter
    _answer_more_info = Round42ResumeDate._answer_more_info
    _late_letters = Round42ResumeDate._late_letters

    def _form(self, day, outcome="submitted"):
        """The person submits the broker's web form (``tasks done`` of the open web_form task) on *day*."""
        os.environ["BR_TODAY"] = day
        task = self._tasks("web_form")[0]
        return tasks.done(self.conn, int(task["id"]), outcome=outcome, today=util.today_local())

    def _form_row(self):
        rows = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response' AND id != ? "
                          "ORDER BY id", self.request["id"], self.deadline)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def _payload(self):
        return json.loads(self._tasks("more_info")[0]["payload_json"])

    def _h024(self, day):
        from brokerrights import health
        found = []
        health._work(self.conn, _dt.date.fromisoformat(day), found)
        return [item["message"] for item in found if item["code"] == "H024"]

    def _info_then_form(self):
        """More information asked 04-02 (the date paused, the task stamped 04-02), the form asked for 04-04, the form
        submitted 04-07."""
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        return self._form("2027-04-07")

    def _check_held(self, effect):
        row = self._form_row()
        self.assertEqual((row["start_date"], row["due_date"]), ("2027-04-07", "2027-05-07"))
        self.assertEqual((row["paused_from"], row["paused_days"], row["status"]), ("2027-04-07", 0, "open"))
        self.assertEqual(effect["effect"].get("paused_from"), "2027-04-07")  # R42f (H1): a failure, not a KeyError
        self.assertEqual(self._payload()["form_paused_from"], ["2027-04-07"])  # R42g: a list, one day per form date
        self._step("2027-04-14")
        self.assertEqual(self._form_row()["paused_from"], "2027-04-07")
        self.assertEqual(self._late_letters(), [])

    def _check_restart(self):
        self._answer_more_info("2027-04-21")
        row = self._form_row()
        # 14 days (04-07 to 04-21), none from before the form: due 05-07 + 14 = 05-21 (a Friday)
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 14, "2027-05-21"))
        self._step("2027-05-10")  # the old new date (05-07) plus the grace has passed: nothing goes
        self.assertEqual(self._late_letters(), [])

    def test_a_more_info_then_the_form_the_new_date_waits_for_the_task(self):
        # RED on R42d: the new row runs (paused_from None) and the step of 05-10 plans the reminder
        self._check_held(self._info_then_form())
        self._check_restart()

    def test_b_the_form_asked_for_first_then_more_info_then_the_form(self):
        # The other order.  RED on R42d as test_a
        self._msg("use_form", day="2027-04-01")
        self._step("2027-04-01")
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._check_held(self._form("2027-04-07"))
        self._check_restart()

    def test_c_a_task_without_a_stamp_because_the_date_was_already_missed_holds_the_form_date(self):
        # The date was missed when the demand came (04-08), so the task paused nothing and has no stamp.  RED on R42d:
        # the form date (04-12, due 05-12) runs, and on 05-15 the silence verdict of the request is ok
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        self._msg("more_info_request", day="2027-04-08")
        self._step("2027-04-08")
        self.assertIsNone(self._payload().get("paused_from"))
        self._msg("use_form", day="2027-04-09")
        self._step("2027-04-09")
        self._form("2027-04-12")
        row = self._form_row()
        self.assertEqual((row["due_date"], row["paused_from"]), ("2027-05-12", "2027-04-12"))
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 5, 15)),
                         ("early", "the response date is paused"))
        self._answer_more_info("2027-04-19")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 7, "2027-05-19"))

    def test_d_an_extended_date_kept_by_the_form_moves_on_by_the_days_of_the_new_pause(self):
        # The paused row was the extended one (due 06-07).  The form keeps that later date, and the pause from the form
        # day moves it on, never back to a month from the form (05-21).  R43d: the 5 days that pause lasted before the
        # form (04-02 to 04-07) count too: the form keeps 06-07 + 5 = 06-12, a Saturday, so 06-14; the task done 04-21
        # adds 14: 06-07 + 19 = 06-26, a Saturday, so 06-28 (before R43d this test pinned 06-07 and 06-21, which lost
        # those 5 days).  RED on R42d: not paused, due stays 06-07
        self.conn.execute("UPDATE deadlines SET kind = 'extended_response', due_date = '2027-06-07' WHERE id = ?",
                          (self.deadline,))
        self._info_then_form()
        row = self._form_row()
        self.assertEqual((row["due_date"], row["paused_from"]), ("2027-06-14", "2027-04-07"))
        self._answer_more_info("2027-04-21")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 14, "2027-06-28"))

    def test_e_a_form_not_possible_changes_nothing(self):
        # Guard (green on R42d too): the date paused on 04-02 stays paused, no new row, the task names no form pause
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07", outcome="not_possible")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self.assertEqual(len(self._rows("SELECT 1 FROM deadlines WHERE request_id = ?", self.request["id"])), 1)
        self.assertNotIn("form_paused_from", self._payload())

    def test_f_an_id_answer_still_on_its_way_holds_the_form_date_until_it_reaches_the_broker(self):
        # ID demand 04-02 (no task; the ID letter is planned), form 04-07, the ID letter received 04-12: the form date
        # restarts that day, 5 days added (due 05-12).  RED on R42d: the form date runs, due 05-07
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        effect = self._form("2027-04-07")
        self.assertEqual(effect["effect"].get("paused_from"), "2027-04-07")  # R42f (H1): R42AN fails here, no KeyError
        self.assertEqual(self._form_row()["paused_from"], "2027-04-07")
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 5, "2027-05-12"))

    def test_g_a_dismissed_task_leaves_the_form_date_paused_and_h024_names_it(self):
        # RED on R42d: the form date runs, so there is no paused date for H024 and the reminder follows
        self._info_then_form()
        os.environ["BR_TODAY"] = "2027-04-10"
        tasks.dismiss(self.conn, int(self._tasks("more_info")[0]["id"]), "invented reason for the test")
        self._step("2027-05-20")
        self.assertEqual(self._form_row()["paused_from"], "2027-04-07")
        self.assertEqual(self._late_letters(), [])
        self.assertEqual(len(self._h024("2027-05-20")), 1)

    def test_h_a_task_about_the_access_request_never_holds_the_erasure_letters_form_date(self):
        # Guard (green on R42d too): one request's task never holds another request's date
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-08", ACCESS_REF)
        self._deadline(self.case, erasure, "2027-04-05")
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")  # the access request's own date
        case = self._case_now()
        task_id = tasks.open_task(
            self.conn, "web_form", case_id=int(case["id"]), broker_id=case["broker_id"], key="BR-ABCDEFGH-08",
            payload={"broker_id": case["broker_id"], "request_id": int(erasure["id"]), "request_ref": "BR-ABCDEFGH-08",
                     "kind": "erasure_objection", "origin": "reply_redirect"})
        os.environ["BR_TODAY"] = "2027-04-07"
        effect = tasks.done(self.conn, task_id, outcome="submitted", today=util.today_local())
        self.assertNotIn("paused_from", effect["effect"])
        row = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND status = 'open'", erasure["id"])[0]
        self.assertEqual((row["start_date"], row["paused_from"]), ("2027-04-07", None))
        self.assertNotIn("form_paused_from", self._payload())

    def _damaged(self):
        """A home from before R42e: the form date was opened running under the open task (as R42d left it)."""
        self._info_then_form()
        self.conn.execute("UPDATE deadlines SET paused_from = NULL WHERE id = ?", (self._form_row()["id"],))
        task = self._tasks("more_info")[0]
        payload = json.loads(task["payload_json"])
        payload.pop("form_paused_from", None)
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (json.dumps(payload), task["id"]))

    def test_i_a_home_from_before_r42e_has_the_form_date_paused_again_by_the_next_run(self):
        # RED on R42d: nothing pauses the running form date, so it stays (None, 0) and the step of 05-10 reminds
        self._damaged()
        self._step("2027-04-14")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"]), ("2027-04-07", 0))
        self.assertEqual(self._payload()["form_paused_from"], ["2027-04-07"])  # R42g: a list
        self._check_restart()

    def test_j_a_home_from_before_r42e_whose_task_is_done_before_any_run(self):
        # tasks done pauses it first (repause_early_restart), then restarts it from that day.  RED on R42d as test_i
        self._damaged()
        self._check_restart()


class Round42fFormPausedDate(_FollowupBase):
    """R42f (H2, old since v0.3.1): the date a form resubmission replaces while it is PAUSED.  Receipt 2027-03-05, due
    2027-04-05, more information asked 2027-04-02 (the date paused), the form submitted 2027-04-07.  Before R42f
    ``tasks._fx_web_form`` wrote that row ``missed`` (its stored date had passed), so ``deadline_outcome`` read
    ``("missed", None)`` and the facts of a complaint said the time limit "ended on 5 April 2027; no substantive reply had
    been recorded by that date", although the date was suspended since 04-02.  Now a row paused when the form is submitted
    is ``cancelled``, whatever its stored date; a row that was running and past stays ``missed`` (FIX71)."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _form = Round42eFormPause._form
    _info_then_form = Round42eFormPause._info_then_form

    def _facts(self, lang, day):
        from brokerrights import complaints
        case = self._case_now()
        return complaints._facts(self.conn, case, complaints._sent_requests(self.conn, int(case["id"])), lang,
                                 _dt.date.fromisoformat(day))

    def _check_facts(self, day):
        # R45 (rule 2) changed this check: the facts said "(one month) ended on 5 April 2027; the time limit was
        # cancelled." and "has been suspended since 7 April 2027"; a pause and a form changed this request's date, so
        # every row of it (the cancelled one and the form's) now states no response date at all
        from brokerrights import complaints
        en = self._facts("en", day)
        self.assertNotIn("no substantive reply had been recorded", en)
        self.assertNotIn("ended on", en)
        self.assertNotIn("suspended since", en)
        self.assertGreaterEqual(en.count(complaints._FACT["en"]["date_changed"]), 2)
        pt = self._facts("pt", day)
        self.assertNotIn("nenhuma resposta substancial", pt)
        self.assertNotIn("terminou em", pt)
        self.assertGreaterEqual(pt.count(complaints._FACT["pt"]["date_changed"]), 2)

    def test_a_a_date_paused_when_the_form_is_submitted_is_cancelled_and_the_complaint_never_calls_it_missed(self):
        # RED on R42e by assertion, in each of the three subtests: the row is stored missed, reads ("missed", None), and
        # the facts say "ended on 5 April 2027; no substantive reply had been recorded by that date"
        self._info_then_form()
        row = self._deadline_now()
        with self.subTest("stored"):
            self.assertEqual((row["status"], row["paused_from"]), ("cancelled", "2027-04-02"))
        with self.subTest("outcome"):
            self.assertEqual(followup.deadline_outcome(self.conn, row, _dt.date(2027, 4, 7)), ("cancelled", None))
        with self.subTest("facts"):
            self._check_facts("2027-04-07")
        self._step("2027-04-14")  # no later run writes it missed
        self.assertEqual(self._deadline_now()["status"], "cancelled")
        self._check_facts("2027-04-14")

    def test_b_a_date_running_and_past_when_the_form_is_submitted_stays_missed(self):
        # Guard (green on R42e too; FIX71): no demand, the date of 04-05 ran and passed, the form on 04-07
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        row = self._deadline_now()
        self.assertEqual((row["status"], row["paused_from"]), ("missed", None))
        self.assertEqual(followup.deadline_outcome(self.conn, row, _dt.date(2027, 4, 7)), ("missed", None))
        # R45 (rule 2) changed the facts check: the row stays missed (the arithmetic is unchanged), but a web form
        # changed this request's date, so the pack no longer says "ended on 5 April 2027; no substantive reply"
        from brokerrights import complaints
        en = self._facts("en", "2027-04-07")
        self.assertNotIn("ended on 5 April 2027", en)
        self.assertNotIn("no substantive reply", en)
        self.assertIn(complaints._FACT["en"]["date_changed"], en)
        self.assertNotIn("was cancelled", en)

    def test_c_a_home_where_an_older_version_wrote_the_paused_date_missed_reads_it_cancelled(self):
        # Only tasks._fx_web_form of v0.3.1 to R42e writes a response row missed with paused_from still set: every other
        # writer of missed reads only rows with paused_from NULL (or reminder windows, never paused), and every writer of
        # paused_from pauses an open row or reopens it.  So deadline_outcome reads that pair as cancelled.  RED on R42e:
        # ("missed", None) and the false sentence
        self._info_then_form()
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))  # as R42e wrote it
        row = self._deadline_now()
        self.assertEqual((row["status"], row["paused_from"]), ("missed", "2027-04-02"))
        self.assertEqual(followup.deadline_outcome(self.conn, row, _dt.date(2027, 4, 7)), ("cancelled", None))
        self._check_facts("2027-04-07")


class Round42gTwoFormDates(_FollowupBase):
    """R42g (J3, new in R42e): two form dates of one chain wait for the same open ``more_info`` task: the first letter's
    and its readdress letter's.  Nothing cancels the first one (a web form replaces only the dates of its own request,
    and "we moved" moves no date).  In R42e/R42f the task named ONE form day (``followup._FORM_PAUSE``), so the second
    form overwrote the first and, when the task was done, the first date was no longer "ours" and stayed paused for good;
    ``_repause_form_date`` also stopped at the first row.  Dates: more information asked 2027-04-02, the first letter's
    form 2027-04-07 (due 2027-05-07, as in Round42eFormPause), the readdress letter received 2027-04-08 (due 2027-05-10:
    05-08 is a Saturday), its form 2027-04-12 (a Monday, due 2027-05-12), the task done 2027-04-21."""

    _step = Round42ResumeDate._step
    _answer_more_info = Round42ResumeDate._answer_more_info
    _form = Round42eFormPause._form
    _payload = Round42eFormPause._payload
    _info_then_form = Round42eFormPause._info_then_form

    def _form_rows(self):
        """The first letter's form date and the readdress letter's form date (each request's one live row)."""
        first = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' ORDER BY id",
                           self.request["id"])
        second = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' ORDER BY id",
                            self.readdress["id"])
        self.assertEqual((len(first), len(second)), (1, 1), (first, second))
        return first[0], second[0]

    def _two_forms(self):
        self._info_then_form()
        self.readdress = self._request(self.case, "readdress", "BR-ABCDEFGH-07", ACCESS_REF, receipt="2027-04-08")
        own = self._deadline(self.case, self.readdress, "2027-05-10")
        self.conn.execute("UPDATE deadlines SET start_date = '2027-04-08' WHERE id = ?", (own,))
        case = self._case_now()
        task_id = tasks.open_task(
            self.conn, "web_form", case_id=int(case["id"]), broker_id=case["broker_id"], key="BR-ABCDEFGH-07",
            payload={"broker_id": case["broker_id"], "request_id": int(self.readdress["id"]),
                     "request_ref": "BR-ABCDEFGH-07", "kind": "readdress", "origin": "reply_redirect"})
        os.environ["BR_TODAY"] = "2027-04-12"
        return tasks.done(self.conn, task_id, outcome="submitted", today=util.today_local())

    def _check_both_restart(self):
        self._answer_more_info("2027-04-21")
        first, second = self._form_rows()
        # 14 days (04-07 to 04-21): 05-07 + 14 = 05-21; 9 days (04-12 to 04-21): 05-12 + 9 = 05-21 (a Friday)
        self.assertEqual((first["paused_from"], first["paused_days"], first["due_date"]), (None, 14, "2027-05-21"))
        self.assertEqual((second["paused_from"], second["paused_days"], second["due_date"]), (None, 9, "2027-05-21"))

    def test_a_both_form_dates_of_the_chain_restart_when_the_task_is_done(self):
        # RED on R42f by assertion: the task names only "2027-04-12", and after tasks done the first letter's form date
        # stays paused from 04-07 (its paused_from is not None)
        effect = self._two_forms()
        self.assertEqual(effect["effect"].get("paused_from"), "2027-04-12")
        first, second = self._form_rows()
        self.assertEqual((first["start_date"], first["paused_from"], first["status"]),
                         ("2027-04-07", "2027-04-07", "open"))
        self.assertEqual((second["start_date"], second["due_date"], second["paused_from"]),
                         ("2027-04-12", "2027-05-12", "2027-04-12"))
        self.assertEqual(self._payload()["form_paused_from"], ["2027-04-07", "2027-04-12"])
        self._check_both_restart()

    def test_b_an_older_home_whose_task_is_done_before_any_run_has_both_form_dates_paused_then_restarted(self):
        # A home from before R42e: both form dates ran under the open task.  tasks done pauses EVERY such date from its
        # first day, then restarts both.  RED on R42f by assertion: _repause_form_date pauses only the first, so the
        # readdress letter's form date stays running: (None, 0, "2027-05-12"), not (None, 9, "2027-05-21")
        self._two_forms()
        first, second = self._form_rows()
        self.conn.execute("UPDATE deadlines SET paused_from = NULL WHERE id IN (?, ?)", (first["id"], second["id"]))
        task = self._tasks("more_info")[0]
        payload = json.loads(task["payload_json"])
        payload.pop("form_paused_from", None)
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (json.dumps(payload), task["id"]))
        self._check_both_restart()
        self.assertEqual(json.loads(self._tasks("more_info", "done")[0]["payload_json"])["form_paused_from"],
                         ["2027-04-07", "2027-04-12"])


class Round43KeptDate(_FollowupBase):
    """R43 (F1, MAJOR): a form resubmission keeps a later old date (an accepted extension, due 2027-06-07) for its new
    row (due a month from the form, 2027-05-07).  In v0.4.2 ``followup._resume_one`` kept that date only when the pause
    started on the form's day; a question after the form restarted the date at a month from the form plus the paused
    days, and the extension was lost.  Now every restart of the row gives the later of that and the kept date plus all
    paused days, rolled off a weekend once.  Receipt 2027-03-05; the form on 2027-04-07 (a Wednesday).  Each test that is
    RED on 487e054 says how, by an assertion."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _answer_more_info = Round42ResumeDate._answer_more_info
    _late_letters = Round42ResumeDate._late_letters
    _form = Round42eFormPause._form
    _form_row = Round42eFormPause._form_row
    _info_then_form = Round42eFormPause._info_then_form

    def _extended(self):
        """The broker's extension notice of 04-01, accepted: the extended row (receipt 03-05, due 06-07, as 06-05 is a
        Saturday) replaces the first date."""
        self._msg("extension", day="2027-04-01")
        self._step("2027-04-01")
        rows = self._rows("SELECT due_date FROM deadlines WHERE request_id = ? AND kind = 'extended_response' "
                          "AND status = 'open'", self.request["id"])
        self.assertEqual([row["due_date"] for row in rows], ["2027-06-07"])

    def _extension_form_question(self):
        """The extension (due 06-07), the form asked for 04-04 and submitted 04-07 (no demand open: the new row runs,
        due 06-07), more information asked 04-10 and answered 04-14."""
        self._extended()
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        row = self._form_row()
        self.assertEqual((row["due_date"], row["paused_from"], row["paused_days"]), ("2027-06-07", None, 0))
        self._msg("more_info_request", day="2027-04-10")
        self._step("2027-04-10")
        self.assertEqual(self._form_row()["paused_from"], "2027-04-10")
        self._answer_more_info("2027-04-14")

    def test_a_one_question_after_the_form_moves_the_kept_date_on(self):
        # 4 days (04-10 to 04-14): 06-07 + 4 = 06-11 (a Friday).  RED on 487e054: the pause did not start on the form's
        # day, so the date is a month from the form plus 4 days, 05-11
        self._extension_form_question()
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 4, "2027-06-11"))
        self._step("2027-05-14")  # the lost date (05-11) plus the grace has passed: nothing goes
        self.assertEqual(self._late_letters(), [])

    def test_b_two_questions_the_second_after_the_form_count_every_day_on_the_kept_date(self):
        # The first question (04-02) paused the extended date 5 days before the form (04-02 to 04-07, R43d: the form keeps
        # them) and holds the form date from 04-07 to 04-21: 06-07 + 19 = 06-26, a Saturday, so 06-28 (as Round42eFormPause
        # test_d).  The second (04-22 to 04-28) adds 6: 06-07 + 25 = 07-02, a Friday; the first reminder is planned on
        # 07-05 (after 07-02 plus the grace of two days).  Before R43d this test pinned 06-21, 06-28 and 07-01, which lost
        # the 5 days before the form.  RED on 487e054: the second restart gives a month from the form plus 20 days, 05-27
        self._extended()
        self._info_then_form()
        self._answer_more_info("2027-04-21")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 14, "2027-06-28"))
        self._msg("more_info_request", day="2027-04-22")
        self._step("2027-04-22")
        self.assertEqual(self._form_row()["paused_from"], "2027-04-22")
        self._answer_more_info("2027-04-28")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 20, "2027-07-02"))
        self._step("2027-07-04")
        self.assertEqual(self._late_letters(), [])
        self._step("2027-07-05")
        self.assertEqual([r["kind"] for r in self._late_letters()], ["reminder"])

    def test_c_an_ordinary_form_date_keeps_its_own_count(self):
        # Guard (green on 487e054 too): no later old date, so the question after the form gives 05-07 + 4 = 05-11
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        self._msg("more_info_request", day="2027-04-10")
        self._step("2027-04-10")
        self._answer_more_info("2027-04-14")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 4, "2027-05-11"))

    def test_d_an_extension_notice_after_the_form_owns_the_date(self):
        # Guard (green on 487e054 too): the form on 04-02 (due 05-03), the extension notice on 04-03, within the month
        # (to 04-05): it cancels the form date and opens the extended row (receipt 03-05, due 06-07), which no form kept.
        # A question 04-10 answered 04-14 moves it by its own 4 days: 06-09
        self._msg("use_form", day="2027-04-01")
        self._step("2027-04-01")
        self._form("2027-04-02")
        self._msg("extension", day="2027-04-03")
        self._step("2027-04-03")
        extended = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'extended_response' "
                              "AND status = 'open'", self.request["id"])
        self.assertEqual([row["due_date"] for row in extended], ["2027-06-07"])
        self._msg("more_info_request", day="2027-04-10")
        self._step("2027-04-10")
        self._answer_more_info("2027-04-14")
        row = self._rows("SELECT * FROM deadlines WHERE id = ?", extended[0]["id"])[0]
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 4, "2027-06-09"))

    def test_e_a_date_an_older_version_restarted_without_the_kept_date_gets_it_back_once(self):
        # A home used with v0.4.2: test_a's restart wrote 05-11.  The next run rebuilds 06-11 from the replaced row and
        # the 4 paused days, before any reminder is planned; a second run changes nothing.  RED on 487e054: nothing
        # repairs it, it stays 05-11
        self._extension_form_question()
        self.conn.execute("UPDATE deadlines SET due_date = '2027-05-11' WHERE id = ?", (self._form_row()["id"],))
        self._step("2027-04-15")
        row = self._form_row()
        self.assertEqual((row["status"], row["paused_days"], row["due_date"]), ("open", 4, "2027-06-11"))
        self._step("2027-04-16")
        self.assertEqual(self._form_row()["due_date"], "2027-06-11")
        self._step("2027-05-14")
        self.assertEqual(self._late_letters(), [])

    def test_f_a_damaged_date_already_written_missed_is_left_alone(self):
        # Guard of the repair's limit: a row an older version already wrote missed may have had its reminder sent, so
        # the repair does not touch it (a known issue in the texts)
        self._extension_form_question()
        self.conn.execute("UPDATE deadlines SET due_date = '2027-05-11', status = 'missed' WHERE id = ?",
                          (self._form_row()["id"],))
        self._step("2027-04-15")
        row = self._form_row()
        # R44b: the repair still leaves the date alone (05-11, not 06-11).  The status is the ruling's: the form changed
        # this date, so the run asks a person, and the stand-in person of _FollowupBase confirms the 05-11 shown; a
        # confirmed date that has not passed is open again (R44 design 5).  Before R44 the row stayed missed.
        self.assertEqual((row["status"], row["due_date"]), ("open", "2027-05-11"))

    # -- R43b: the fix round after the review of R43 -------------------------------------------------------------------
    def test_g_an_older_row_the_form_did_not_replace_is_not_a_kept_date(self):
        # R43b (2).  An extended row (due 06-07) already met before the form: the form keeps only the rows open when it
        # is submitted, so its date is a month from the form (05-07), and a question 04-10 answered 04-14 gives 05-11, as
        # test_c.  RED on the R43 patch: _kept_date read the met row as kept, 06-07 + 4 = 06-11
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, created_at, "
            "updated_at) VALUES (?, ?, 'extended_response', ?, '2027-06-07', 'L03;E03', 'met', ?, ?)",
            (self.case["id"], self.request["id"], RECEIPT, now, now))
        self._form("2027-04-07")
        self.assertEqual(self._form_row()["due_date"], "2027-05-07")
        self._msg("more_info_request", day="2027-04-10")
        self._step("2027-04-10")
        self.assertEqual(self._form_row()["paused_from"], "2027-04-10")
        # the run reads a met row with no reply on file as open again (settle_response_rows); it stays met here
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE request_id = ? AND kind = 'extended_response'",
                          (self.request["id"],))
        self._answer_more_info("2027-04-14")
        row = self._form_row()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 4, "2027-05-11"))

    # R43c (1): test_h (the R43b reset of paused_days, R43S) is gone with the reset: v0.4.2's double count is a known issue

    def _missed_with_drafted_reminder(self):
        """test_a's date as v0.4.2 left it: restarted on 04-14 at 05-11 (the kept date lost), written missed by the run
        that planned its reminder, the reminder drafted and not sent."""
        self._extension_form_question()
        self.conn.execute("UPDATE deadlines SET due_date = '2027-05-11', status = 'missed' WHERE id = ?",
                          (self._form_row()["id"],))
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-09", ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = 'drafted', sent_at = NULL, receipt_date = NULL WHERE id = ?",
                          (reminder["id"],))
        return reminder

    def test_i_a_damaged_missed_date_whose_reminder_did_not_leave_gets_the_kept_date_and_one_later_reminder(self):
        # R43b (4, 5).  The upgrade on 05-15, before the reminder went: the row is open again at 06-11, the drafted
        # reminder is cancelled by the send gate's rule (it does not go), and one reminder is planned after 06-11 plus
        # the grace, on 06-14, once.  RED on the R43 patch: the row stays missed at 05-11 and the reminder stays drafted
        from brokerrights import mailer

        reminder = self._missed_with_drafted_reminder()
        self._step("2027-05-15")
        row = self._form_row()
        self.assertEqual((row["status"], row["paused_days"], row["due_date"]), ("open", 4, "2027-06-11"))
        stored = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual(stored["state"], "cancelled")
        self.assertTrue(str(stored["state_reason"]).startswith("send gate: "), stored["state_reason"])
        self.assertNotIn("BR-ABCDEFGH-09", {str(r["ref"]) for r in mailer._select_sendable(self.conn)})
        self._step("2027-05-16")  # a second run changes nothing
        self.assertEqual((self._form_row()["status"], self._form_row()["due_date"]), ("open", "2027-06-11"))
        self._step("2027-06-13")  # 06-11 plus the grace has not passed
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["cancelled"])
        self._step("2027-06-14")
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["planned"])
        self._step("2027-06-15")  # planned once
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["planned"])

    def test_j_a_damaged_missed_date_whose_kept_date_passed_too_is_left_alone(self):
        # R43b (4), the limit (green on the R43 patch too): on 06-12 the restored date (06-11) has passed as well, so the
        # row stays missed at 05-11 with its drafted reminder
        reminder = self._missed_with_drafted_reminder()
        self._step("2027-06-12")
        row = self._form_row()
        self.assertEqual((row["status"], row["due_date"]), ("missed", "2027-05-11"))
        self.assertEqual(self._rows("SELECT state FROM requests WHERE id = ?", reminder["id"])[0]["state"], "drafted")


class Round43IdOnlyFormDate(_FollowupBase):
    """R43 (F2, MAJOR): a home used with v0.3.1 to v0.4.1 where the form was resubmitted while only the request's ID
    answer was open (no ``more_info`` task): the form date was opened running.  The v0.4.2 repair
    (``_repause_early_restarts``) looks at open ``more_info`` tasks only, so that date kept running and the reminder could
    go before the ID answer reached the broker.  Now each run first pauses such a date from the form's day, when the ID
    answer is (a) still on its way or (b) reached the broker after the form's day (then it restarts in the same run with
    those days added).  ID demand 2027-04-02 (the ID letter planned that day), the form asked for 04-04 and submitted
    04-07 (due 2027-05-07).  Each test that is RED on 487e054 says how, by an assertion."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _send_id_letter = Round42ResumeDate._send_id_letter
    _answer_more_info = Round42ResumeDate._answer_more_info
    _late_letters = Round42ResumeDate._late_letters
    _form = Round42eFormPause._form
    _form_row = Round42eFormPause._form_row

    def _damaged(self):
        """The ID demand, the form, and the form date running as the old version left it."""
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-02")
        self.assertEqual(len(self._requests("id_wall_reply")), 1)
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        row = self._form_row()
        self.assertEqual((row["start_date"], row["due_date"]), ("2027-04-07", "2027-05-07"))
        self.conn.execute("UPDATE deadlines SET paused_from = NULL WHERE id = ?", (row["id"],))

    def _id_letter_state(self, state, reason=None, attempts=0):
        letter = self._requests("id_wall_reply")[0]
        self.conn.execute("UPDATE requests SET state = ?, state_reason = ?, attempts = ? WHERE id = ?",
                          (state, reason, attempts, letter["id"]))

    def _row(self):
        row = self._form_row()
        return row["status"], row["paused_from"], row["paused_days"], row["due_date"]

    def _check_waiting(self):
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._step("2027-04-09")  # a second run changes nothing
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._step("2027-05-10")  # the running date (05-07) plus the grace has passed: still paused, nothing goes
        self.assertEqual(self._row()[1], "2027-04-07")
        self.assertEqual(self._late_letters(), [])

    def test_a_an_id_answer_still_planned_pauses_the_form_date_from_the_form_day(self):
        # (a).  RED on 487e054: the row stays running (None, 0) and the step of 05-10 plans the reminder
        self._damaged()
        self._check_waiting()

    def test_b_an_id_answer_whose_send_is_unknown_counts_as_on_its_way(self):
        # (a), send_unknown.  RED on 487e054 as test_a
        self._damaged()
        self._id_letter_state("send_unknown", attempts=1)
        self._check_waiting()

    def test_c_an_id_answer_waiting_for_its_tempfail_retry_counts_as_on_its_way(self):
        # (a), a tempfail with tries left.  RED on 487e054 as test_a
        self._damaged()
        self._id_letter_state("failed", "tempfail 451 invented answer", 1)
        self._check_waiting()

    def test_d_an_id_answer_that_reached_the_broker_after_the_form_adds_those_days_once(self):
        # (b): received 04-12, so the row is paused from 04-07 and restarted on 04-12 in the same run: 5 days, due 05-12.
        # A second run changes nothing (the row has its paused days now).  RED on 487e054: (None, 0, "2027-05-07")
        self._damaged()
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self.assertEqual(self._row(), ("open", None, 5, "2027-05-12"))
        self._step("2027-04-14")
        self.assertEqual(self._row(), ("open", None, 5, "2027-05-12"))
        self._step("2027-05-14")  # 05-12 plus the grace has not passed
        self.assertEqual(self._late_letters(), [])

    def test_e_an_id_answer_that_reached_the_broker_on_the_form_day_or_before_changes_nothing(self):
        # Guard (green on 487e054 too): the ID answer was received 04-06, before the form, so the form date ran rightly
        self._damaged()
        self._send_id_letter("2027-04-06")
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", None, 0, "2027-05-07"))

    def test_f_a_held_case_is_left_alone(self):
        # Guard (green on 487e054 too): a held case plans nothing by itself; its dates are not repaired
        self._damaged()
        self.conn.execute("UPDATE cases SET held_at = '2027-04-07T12:00:00Z' WHERE id = ?", (self.case["id"],))
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", None, 0, "2027-05-07"))

    def test_g_an_id_answer_to_another_request_never_holds_this_date(self):
        # Guard (green on 487e054 too): the waiting ID answer follows the erasure letter, not the access request
        self._damaged()
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-08", ACCESS_REF)
        letter = self._requests("id_wall_reply")[0]
        self.conn.execute("UPDATE requests SET parent_ref = ? WHERE id = ?", (erasure["ref"], letter["id"]))
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", None, 0, "2027-05-07"))

    def test_h_an_id_demand_after_the_form_date_passed_does_not_reopen_it(self):
        # Guard of the "already existed when the form was submitted" condition: no demand before the form, the date ran
        # and passed (the reminder planned 05-10, the row missed), the ID demand came 05-11.  The ID letter was written
        # after the form, so this row is not repaired: it stays missed and is not paused from the form's day
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        self._step("2027-05-10")
        self.assertEqual(self._row()[0], "missed")
        self.assertEqual([r["kind"] for r in self._late_letters()], ["reminder"])
        self._msg("id_request", day="2027-05-11")
        self._step("2027-05-11")
        self.assertEqual(len(self._requests("id_wall_reply")), 1)
        self._step("2027-05-12")
        self.assertEqual(self._row(), ("missed", None, 0, "2027-05-07"))

    def test_i_a_reminder_drafted_by_the_old_version_is_held_once_the_date_is_paused(self):
        # The old version wrote the running date missed and drafted the reminder; the ID answer is still planned.  The
        # repair opens the row again, paused from the form's day, so the send gate holds the reminder (R43b (5): the
        # repair has also cancelled it; test_o and test_p).  RED on 487e054: the row stays missed and the gate lets the
        # reminder go (None)
        from brokerrights import mailer

        self._damaged()
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self._form_row()["id"],))
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-09", ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = 'drafted', sent_at = NULL, receipt_date = NULL WHERE id = ?",
                          (reminder["id"],))
        self._step("2027-05-11")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        reminder = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertNotEqual(reminder["state"], "sent")
        verdict = mailer.silence_gate(self.conn, reminder, _dt.date(2027, 5, 11))
        self.assertIsNotNone(verdict)
        self.assertIn(verdict[0], ("held", "cancelled"))

    def test_j_a_reminder_already_sent_leaves_the_missed_date_alone(self):
        # Guard of the repair's limit: the old version's reminder went, so the missed row is a known issue, not repaired
        self._damaged()
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self._form_row()["id"],))
        self._request(self.case, "reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-05-10")
        self._step("2027-05-11")
        self.assertEqual(self._row(), ("missed", None, 0, "2027-05-07"))

    def test_k_kept_extension_form_id_only_repair_then_a_later_question(self):
        # F1 and F2 together.  The extension (due 06-07), the ID demand 04-02, the form 04-07 (the old version kept 06-07),
        # the form date running as the old version left it, the ID answer received 04-12.  The run of 04-13 pauses the
        # date from 04-07 and restarts it on 04-12; R43d: the 5 days the extended date was paused before the form count
        # too (the replaced row keeps its paused_from): 06-07 + 10 = 06-17, the owner's replay.  A question 04-20 answered
        # 04-27 adds 7: 06-07 + 17 = 06-24.  Before R43d this test pinned 06-14 and 06-21, which lost those 5 days.  RED
        # on 487e054: the date runs on (None, 0, "2027-06-07")
        Round43KeptDate._extended(self)
        self._damaged_keeping_06_07()
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))
        self._msg("more_info_request", day="2027-04-20")
        self._step("2027-04-20")
        self.assertEqual(self._row()[1], "2027-04-20")
        self._answer_more_info("2027-04-27")
        self.assertEqual(self._row(), ("open", None, 12, "2027-06-24"))
        self._step("2027-06-26")
        self.assertEqual(self._late_letters(), [])

    def _damaged_keeping_06_07(self):
        """R43d: the form of v0.4.3 keeps 06-14 (06-07 plus the 5 days paused before it, moved off Saturday 06-12); the
        old version kept 06-07 and opened the date running: the row is set back to that."""
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        row = self._form_row()
        self.assertEqual((row["start_date"], row["due_date"]), ("2027-04-07", "2027-06-14"))
        self.conn.execute("UPDATE deadlines SET paused_from = NULL, due_date = '2027-06-07' WHERE id = ?", (row["id"],))

    # -- R43b: the fix round after the review of R43 -------------------------------------------------------------------
    def _drafted_reminder(self):
        """The old version wrote the running form date missed and drafted its reminder (05-10), not sent."""
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self._form_row()["id"],))
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-09", ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = 'drafted', sent_at = NULL, receipt_date = NULL WHERE id = ?",
                          (reminder["id"],))
        return reminder

    def _id_and_info(self):
        """R43b (1): the ID demand 04-02 (the ID letter planned), more information asked 04-03 (the task stamped with the
        04-02 pause), the form 04-07; as the old version left it, the form date runs and the task names no form pause."""
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("more_info_request", day="2027-04-03")
        self._step("2027-04-03")
        task = self._tasks("more_info")[0]
        self.assertEqual(json.loads(task["payload_json"])["paused_from"], "2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        self.conn.execute("UPDATE deadlines SET paused_from = NULL WHERE id = ?", (self._form_row()["id"],))
        payload = json.loads(self._rows("SELECT payload_json FROM human_tasks WHERE id = ?", task["id"])[0]["payload_json"])
        payload.pop("form_paused_from", None)
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (json.dumps(payload), task["id"]))
        return task

    def _upgrade_with_both_open(self):
        """The old version wrote the date missed on 05-10 and drafted the reminder; the upgrade's run of 05-11 finds the
        ID answer planned and the task open: the date is paused from the form's day, the ID answer reaches the broker on
        05-12 and the date stays paused while the task is open."""
        task = self._id_and_info()
        self._drafted_reminder()
        self._step("2027-05-11")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._send_id_letter("2027-05-12")
        self._step("2027-05-13")
        self.assertEqual(self._row()[1], "2027-04-07")
        return task

    def test_l_the_more_info_task_open_on_the_form_day_restarts_the_repaired_date_when_done(self):
        # R43b (1, MAJOR).  The task done 05-20: 04-07 to 05-20 is 43 days, 05-07 + 43 = 06-19, a Saturday, so 06-21.
        # RED on the R43 patch: the pause names no task, so the task's end is not read and the ID answer of 05-12
        # restarts it: 35 days, 06-11
        self._upgrade_with_both_open()
        self._answer_more_info("2027-05-20")
        self.assertEqual(self._row(), ("open", None, 43, "2027-06-21"))

    def test_m_a_dismissed_task_keeps_the_repaired_date_paused_whatever_the_id_answer(self):
        # R43b (1).  The task dismissed 05-20: the date stays paused (H024), as for a date the form paused itself.  RED on
        # the R43 patch: the ID answer of 05-12 restarts the date once the task is closed
        task = self._upgrade_with_both_open()
        os.environ["BR_TODAY"] = "2027-05-20"
        tasks.dismiss(self.conn, int(task["id"]), "invented reason for the test")
        self._step("2027-05-21")
        self.assertEqual(self._row()[:2], ("open", "2027-04-07"))
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["cancelled"])  # the one the repair cancelled

    def test_n_a_task_dismissed_after_the_form_day_but_before_the_upgrade_still_counts(self):
        # R43b (1).  The old version left the date running; the task was dismissed on 04-20, after the form's day (it was
        # open when the form was submitted), before the upgrade.  The run of 04-21 names it in the pause, so the ID answer
        # of 04-25 does not restart the date.  RED on the R43 patch: the ID answer restarts it (paused_from None)
        task = self._id_and_info()
        self.conn.execute("UPDATE human_tasks SET status = 'dismissed', done_at = ? WHERE id = ?",
                          (_stamp("2027-04-20"), task["id"]))
        self._step("2027-04-21")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._send_id_letter("2027-04-25")
        self._step("2027-04-26")
        self.assertEqual(self._row()[1], "2027-04-07")

    def test_o_a_reopened_date_whose_id_answer_is_then_cancelled_leaves_no_reminder_waiting(self):
        # R43b (5).  The repair cancels the drafted reminder by the send gate's rule; the ID answer is then cancelled, so
        # the date stays paused (H024) and nothing of the program follows the case.  RED on the R43 patch: the reminder
        # stays drafted and _something_follows counts it as a letter still waiting
        self._damaged()
        reminder = self._drafted_reminder()
        self._step("2027-05-11")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        stored = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual(stored["state"], "cancelled")
        self.assertTrue(str(stored["state_reason"]).startswith("send gate: "), stored["state_reason"])
        self._id_letter_state("cancelled", "human: cancelled for the test")
        letter = self._requests("id_wall_reply")[0]
        self.assertFalse(tasks._something_follows(self.conn, int(self.case["id"]), str(letter["ref"])))

    def test_p_a_reopened_date_gets_its_reminder_planned_again_after_the_restarted_date_once(self):
        # R43b (5).  The ID answer reaches the broker on 05-12: 04-07 to 05-12 is 35 days, due 06-11; the reminder the
        # repair cancelled is planned again on 06-14 (after 06-11 plus the grace), once.  RED on the R43 patch: the
        # reminder stays drafted (never cancelled, so _remind plans nothing and the old draft is the one that goes)
        self._damaged()
        self._drafted_reminder()
        self._step("2027-05-11")
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["cancelled"])
        self._send_id_letter("2027-05-12")
        self._step("2027-05-13")
        self.assertEqual(self._row(), ("open", None, 35, "2027-06-11"))
        self._step("2027-06-13")
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["cancelled"])
        self._step("2027-06-14")
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["planned"])
        self._step("2027-06-15")
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["planned"])

    # -- R43c: the last fix round of v0.4.3 ----------------------------------------------------------------------------
    def _dismissed_on_the_form_day(self, hours):
        """R43c (2): test_n's home, but the task was dismissed on the form's day, *hours* after the moment the form was
        submitted (the form row's ``created_at``; a negative number is before it, 0 is the same second)."""
        task = self._id_and_info()
        created = _dt.datetime.fromisoformat(str(self._form_row()["created_at"]).replace("Z", "+00:00"))
        done = (created + _dt.timedelta(hours=hours)).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        local_day = followup.routine._local_date
        self.assertEqual(local_day(done), local_day(self._form_row()["created_at"]))  # the same local day (04-07)
        self.conn.execute("UPDATE human_tasks SET status = 'dismissed', done_at = ? WHERE id = ?", (done, task["id"]))

    def test_q_a_task_dismissed_earlier_on_the_form_day_is_not_named(self):
        # R43c (2).  Dismissed at 10:00, the form submitted at 12:00 the same day: the task was not open when the form was
        # submitted, so the run of 04-08 pauses the date naming no task, and the ID answer of 04-10 restarts it: 04-07 to
        # 04-10 is 3 days, 05-07 + 3 = 05-10.  RED on the R43b patch by assertion: the local days are equal, so the task
        # is named, the date stays paused (paused_from 04-07) and is frozen for good
        self._dismissed_on_the_form_day(-2)
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._send_id_letter("2027-04-10")
        self._step("2027-04-11")
        self.assertEqual(self._row(), ("open", None, 3, "2027-05-10"))

    def test_r_a_task_dismissed_later_on_the_form_day_is_named(self):
        # R43c (2), the other order (green on the R43b patch too): dismissed at 14:00, after the form of 12:00, so it was
        # open when the form was submitted; it is named and the ID answer does not restart the date (H024)
        self._dismissed_on_the_form_day(2)
        self._step("2027-04-08")
        self._send_id_letter("2027-04-10")
        self._step("2027-04-11")
        self.assertEqual(self._row()[:2], ("open", "2027-04-07"))

    def test_s_a_task_dismissed_in_the_same_second_as_the_form_is_named(self):
        # R43c (2), the tie counts (green on the R43b patch too)
        self._dismissed_on_the_form_day(0)
        self._step("2027-04-08")
        self._send_id_letter("2027-04-10")
        self._step("2027-04-11")
        self.assertEqual(self._row()[:2], ("open", "2027-04-07"))

    # -- R44c: direct killers of R43E and R43F (Main's mutation run of R44b: test_d and test_h stayed green on them) ------
    def test_t_a_form_date_that_already_has_paused_days_is_never_taken_again(self):
        # R43E.  test_a's damaged home (the ID answer still planned, so the rest of the pass would take the row), but the
        # row already restarted once and holds 3 paused days (due 05-07 + 3 = Monday 05-10).  The pass leaves it alone:
        # taking it again would pause it from the form's day and count those days a second time.  Called directly, so no
        # other pass of the run decides the outcome.  RED with the paused_days guard removed: 1 row taken, paused 04-07
        self._damaged()
        row = self._form_row()
        self.assertTrue(followup._id_answer_holds_form_date(self.conn, row))  # as test_a: the ID answer holds it
        self.conn.execute("UPDATE deadlines SET paused_days = 3, due_date = '2027-05-10' WHERE id = ?", (row["id"],))
        self.assertEqual(followup._hold_id_only_form_dates(self.conn), 0)
        self.assertEqual(self._row(), ("open", None, 3, "2027-05-10"))

    def test_u_an_id_letter_written_after_the_form_never_pauses_the_form_date(self):
        # R43F.  test_a's damaged home, with the ID letter's creation moved to the day after the form: it answers a demand
        # that came after the form, which paused the form date itself, so this pass leaves the row running.  Called
        # directly.  RED with the created_at guard removed: the letter counts (True), 1 row taken, paused 04-07
        self._damaged()
        row = self._form_row()
        self.assertTrue(followup._id_answer_holds_form_date(self.conn, row))  # written before the form, it holds
        later = "2027-04-08T11:00:00Z"
        self.assertGreater(later, str(row["created_at"]))
        letter = self._requests("id_wall_reply")[0]
        self.conn.execute("UPDATE requests SET created_at = ? WHERE id = ?", (later, letter["id"]))
        self.assertFalse(followup._id_answer_holds_form_date(self.conn, row))
        self.assertEqual(followup._hold_id_only_form_dates(self.conn), 0)
        self.assertEqual(self._row(), ("open", None, 0, "2027-05-07"))


class Round43dPausedBeforeTheForm(_FollowupBase):
    """R43d (the owner's ruling: fixed in v0.4.3): the days a date was paused before a web form was submitted.  The owner's
    replay on 80e329b: the broker's extension (due 2027-06-07, a Monday), a demand on 2027-04-02 (the extended date paused),
    the form submitted on 2027-04-07 (a Wednesday), the demand answered on 2027-04-12.  80e329b wrote the extended row
    ``cancelled`` with ``paused_from`` 04-02 and ``paused_days`` 0, and the form date due 06-14 with 5 days (06-07 + 5 =
    06-12, a Saturday): the 5 days before the form were lost.  Right: 06-07 + 10 = 06-17, a Thursday.  Now a row the form
    replaced while it was paused is worth what it would have been had its pause ended on the form's day
    (``followup._resumed``, the one rule of a restart; the replaced row keeps its ``paused_from``, so a home of v0.3.1 to
    v0.4.2 is read the same way, with the newer row's ``start_date`` as the form's day).  Each test that is RED on 80e329b
    says how, by an assertion."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _send_id_letter = Round42ResumeDate._send_id_letter
    _answer_more_info = Round42ResumeDate._answer_more_info
    _late_letters = Round42ResumeDate._late_letters
    _form = Round42eFormPause._form
    _form_row = Round42eFormPause._form_row
    _extended = Round43KeptDate._extended

    def _row(self):
        row = self._form_row()
        return row["status"], row["paused_from"], row["paused_days"], row["due_date"]

    def _extended_row(self):
        rows = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'extended_response'", self.request["id"])
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def _demand(self, cls):
        """The extension (due 06-07) and the demand *cls* of 04-02, which pauses the extended date; the form asked for
        04-04."""
        self._extended()
        self._msg(cls, day="2027-04-02")
        self._step("2027-04-02")
        self.assertEqual(self._extended_row()["paused_from"], "2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")

    def _demand_then_form(self, cls):
        """``_demand``, then the form submitted 04-07 while the demand is unanswered: the extended row is cancelled with its
        pause, and the form date is paused from 04-07 (``hold_form_date``)."""
        self._demand(cls)
        self._form("2027-04-07")
        old = self._extended_row()
        self.assertEqual((old["status"], old["paused_from"], old["paused_days"]), ("cancelled", "2027-04-02", 0))

    def test_a_the_replay_with_an_id_demand_counts_the_days_before_the_form(self):
        # 04-02 to 04-07 (5 days, before the form) and 04-07 to 04-12 (5 days, after): 06-07 + 10 = 06-17.  The form keeps
        # 06-07 + 5 = 06-12, a Saturday, so 06-14.  RED on 80e329b by assertion: the form keeps 06-07 (and the restart gives
        # 06-14, the replay)
        self._demand_then_form("id_request")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-06-14"))
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))
        self._step("2027-04-14")  # a second run changes nothing
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))
        self._step("2027-06-17")  # 80e329b's date (06-14) plus the grace has passed: nothing goes
        self.assertEqual(self._late_letters(), [])

    def test_b_the_replay_with_a_request_for_more_information(self):
        # The same days with a more_info task done 04-12.  RED on 80e329b by assertion: the form keeps 06-07
        self._demand_then_form("more_info_request")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-06-14"))
        self._answer_more_info("2027-04-12")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))
        self._step("2027-06-17")
        self.assertEqual(self._late_letters(), [])

    def test_c_a_later_question_after_the_form_counts_every_day_once(self):
        # test_a, then more information asked 04-20 and answered 04-27 (7 days): 06-07 + 5 + 5 + 7 = 06-24, a Thursday.
        # RED on 80e329b by assertion: 06-07 + 12 = 06-19, a Saturday, so 06-21
        self._demand_then_form("id_request")
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self._msg("more_info_request", day="2027-04-20")
        self._step("2027-04-20")
        self.assertEqual(self._row()[1], "2027-04-20")
        self._answer_more_info("2027-04-27")
        self.assertEqual(self._row(), ("open", None, 12, "2027-06-24"))
        self._step("2027-06-26")  # 06-24 plus the grace has not passed
        self.assertEqual(self._late_letters(), [])

    def test_d_two_forms_in_a_row_count_each_day_once(self):
        # test_b's first form, then a second form on 04-09 (a Friday) that replaces the first form's date while it is
        # paused (04-07 to 04-09).  The second form keeps 06-07 + 5 + 2 = 06-14, a Monday; the task done 04-12 adds 3:
        # 06-07 + 10 = 06-17.  The first form's worth ends on the second form's day, so no day counts twice.  RED on 80e329b
        # by assertion: each form keeps the stored date of the row it replaces, 06-07
        self._demand_then_form("more_info_request")
        first = self._form_row()
        case = self._case_now()
        task_id = tasks.open_task(
            self.conn, "web_form", case_id=int(case["id"]), broker_id=case["broker_id"], key="BR-ABCDEFGH-01-second",
            payload={"broker_id": case["broker_id"], "request_id": int(self.request["id"]), "request_ref": ACCESS_REF,
                     "kind": "access", "origin": "reply_redirect"})
        os.environ["BR_TODAY"] = "2027-04-09"
        tasks.done(self.conn, task_id, outcome="submitted", today=util.today_local())
        rows = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response' AND id != ? "
                          "ORDER BY id", self.request["id"], self.deadline)
        self.assertEqual([(int(r["id"]) == int(first["id"]), r["status"], r["paused_from"]) for r in rows],
                         [(True, "cancelled", "2027-04-07"), (False, "open", "2027-04-09")])
        self.assertEqual((rows[1]["start_date"], rows[1]["due_date"]), ("2027-04-09", "2027-06-14"))
        self._answer_more_info("2027-04-12")
        second = self._rows("SELECT * FROM deadlines WHERE id = ?", rows[1]["id"])[0]
        self.assertEqual((second["paused_from"], second["paused_days"], second["due_date"]), (None, 3, "2027-06-17"))
        self._step("2027-04-13")  # a run changes nothing
        self.assertEqual(self._rows("SELECT due_date FROM deadlines WHERE id = ?", rows[1]["id"])[0][0], "2027-06-17")

    def test_e_a_replaced_row_an_older_version_wrote_missed_keeps_its_pause_days(self):
        # v0.3.1 to R42e wrote the paused extended row missed (its paused_from kept), kept its stored date 06-07 for the
        # form date and opened that date running.  The run of 04-08 pauses it again from the form's day (R42e), the task
        # done 04-12 adds 5 days, and the 5 days before the form count too: 06-17.  RED on 80e329b by assertion: 06-14
        self._demand_then_form("more_info_request")
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self._extended_row()["id"],))
        self.conn.execute("UPDATE deadlines SET paused_from = NULL, due_date = '2027-06-07' WHERE id = ?",
                          (self._form_row()["id"],))
        task = self._tasks("more_info")[0]
        payload = json.loads(task["payload_json"])
        payload.pop("form_paused_from", None)
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (json.dumps(payload), task["id"]))
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-06-07"))
        self._answer_more_info("2027-04-12")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))

    def test_f_a_damaged_home_restarted_without_the_days_before_the_form_is_repaired_once(self):
        # A home used with 80e329b: test_a's date stored 06-14 with its 5 days.  The next run rebuilds 06-17 from the
        # replaced row; a second run changes nothing.  RED on 80e329b by assertion: the repair reads 06-07 as the kept date
        # and finds 06-14 right
        self._demand_then_form("id_request")
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self.conn.execute("UPDATE deadlines SET due_date = '2027-06-14' WHERE id = ?", (self._form_row()["id"],))
        self._step("2027-04-14")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))
        self._step("2027-04-15")
        self.assertEqual(self._row(), ("open", None, 5, "2027-06-17"))

    def _answered_before_the_form(self):
        """The ID demand of 04-02; the ID answer reached the broker on 04-05 with no run since, so the extended date is
        still paused when the form is submitted on 04-07, and the form date runs (nothing is waited for)."""
        self._demand("id_request")
        self._send_id_letter("2027-04-05")
        self._form("2027-04-07")
        self.assertEqual(self._extended_row()["paused_from"], "2027-04-02")

    def test_g_a_pause_already_answered_before_the_form_is_counted_to_the_form_day_later_never_earlier(self):
        # The pause really ended on 04-05 (3 days), but nothing restarted the extended row before the form, so it counts to
        # the form's day: 06-07 + 5 = 06-12, a Saturday, so 06-14, where 06-07 + 3 = 06-10 is exact (a Minor known issue:
        # later, never earlier).  Then a home used with 80e329b, whose form kept 06-07 and never paused the form date
        # (paused_days 0): the next run gives it 06-14, a second run changes nothing.  RED on 80e329b by assertion: the
        # form keeps 06-07, and the repair skips a row with paused_days 0
        self._answered_before_the_form()
        self.assertEqual(self._row(), ("open", None, 0, "2027-06-14"))
        self.conn.execute("UPDATE deadlines SET due_date = '2027-06-07' WHERE id = ?", (self._form_row()["id"],))
        self._step("2027-04-08")
        self.assertEqual(self._row(), ("open", None, 0, "2027-06-14"))
        self._step("2027-04-09")
        self.assertEqual(self._row(), ("open", None, 0, "2027-06-14"))

    def test_h_an_ordinary_date_without_an_extension_is_unchanged(self):
        # Guard (green on 80e329b too): no extension, the ID demand 04-02 pauses the first date (due 04-05), the form 04-07
        # (due 05-07), the ID answer 04-12: the first date is worth 04-05 + 5 = 04-10, earlier than a month from the form,
        # so the date is 05-07 + 5 = 05-12; the runs after it move nothing
        self._msg("id_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        self.assertEqual(self._row(), ("open", "2027-04-07", 0, "2027-05-07"))
        self._send_id_letter("2027-04-12")
        self._step("2027-04-13")
        self.assertEqual(self._row(), ("open", None, 5, "2027-05-12"))
        self._step("2027-04-14")
        self.assertEqual(self._row(), ("open", None, 5, "2027-05-12"))

    def test_i_a_replaced_row_that_was_not_paused_keeps_its_stored_date(self):
        # Guard (green on 80e329b too): the extension, no demand before the form (04-07): the form keeps 06-07, and the
        # runs that now also read a form date with no paused day move nothing; a question 04-10 answered 04-14 gives
        # 06-07 + 4 = 06-11 (as Round43KeptDate test_a)
        self._extended()
        self._msg("use_form", day="2027-04-04")
        self._step("2027-04-04")
        self._form("2027-04-07")
        self.assertEqual(self._row(), ("open", None, 0, "2027-06-07"))
        self._step("2027-04-08")
        self._step("2027-04-09")
        self.assertEqual(self._row(), ("open", None, 0, "2027-06-07"))
        self._msg("more_info_request", day="2027-04-10")
        self._step("2027-04-10")
        self._answer_more_info("2027-04-14")
        self.assertEqual(self._row(), ("open", None, 4, "2027-06-11"))


class Round42eDismissedPause(_FollowupBase):
    """R42e (G2): one rule for a dismissed ``more_info`` task.  When the last task of a pause (same stamp) is dismissed,
    the date stays paused whatever ID answer is on file, in either order of the two demands, and health H024 names it.
    Before R42e the ID answer restarted it when information was asked first (or on the same day).  Dates as in
    Round42ResumeDate."""

    _deadline_now = Round42ResumeDate._deadline_now
    _step = Round42ResumeDate._step
    _send_id_letter = Round42ResumeDate._send_id_letter
    _answer_more_info = Round42ResumeDate._answer_more_info
    _h024 = Round42eFormPause._h024

    def _dismiss(self, day):
        os.environ["BR_TODAY"] = day
        tasks.dismiss(self.conn, int(self._tasks("more_info")[0]["id"]), "invented reason for the test")

    def _info_then_id_answered_then_dismissed(self):
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        self._msg("id_request", day="2027-04-03")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-05")
        self._dismiss("2027-04-06")
        self._step("2027-04-06")

    def test_a_information_first_then_an_answered_id_demand_and_the_task_dismissed(self):
        # RED on R42d: the ID answer (received 04-05, on or after the stamp 04-02) restarts the date on 04-05
        self._info_then_id_answered_then_dismissed()
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self.assertIsNone(followup._resume_date(self.conn, self._deadline_now()))
        self.assertEqual(len(self._h024("2027-04-06")), 1)

    def test_b_both_demands_on_one_day_and_the_task_dismissed(self):
        # The former "same day" known issue.  RED on R42d: the ID answer received 04-04 restarts the date
        self._msg("id_request", day="2027-04-02")
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-03")
        self._send_id_letter("2027-04-04")
        self._dismiss("2027-04-05")
        self._step("2027-04-06")
        self.assertEqual(self._deadline_now()["paused_from"], "2027-04-02")
        self.assertEqual(len(self._h024("2027-04-06")), 1)

    def test_c_a_task_of_the_same_pause_done_after_the_dismissed_one_restarts_the_date(self):
        # Guard: a second demand while the date is still paused opens a task with the same stamp (04-02); done on 04-09
        # it restarts the date then: the ID answer (04-05) and that task, whichever came later; 7 days, due 04-12
        self._info_then_id_answered_then_dismissed()
        self._msg("more_info_request", day="2027-04-07")
        self._step("2027-04-07")
        self.assertEqual(self._payload_of_open_task()["paused_from"], "2027-04-02")
        self._answer_more_info("2027-04-09")
        row = self._deadline_now()
        self.assertEqual((row["paused_from"], row["paused_days"], row["due_date"]), (None, 7, "2027-04-12"))

    def _payload_of_open_task(self):
        return json.loads(self._tasks("more_info")[0]["payload_json"])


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
        self.assertEqual(self._case_now()["stage"], "erasure_queued")  # FIX143 (I5): the held letter's task follows the case up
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
        # a late-reviewed reply is read by the run in the order the days came: one received after the escalation day
        # reaches the case after the silence escalated (R18-C2); on file before the run (late=False) it is read first
        for day in (sorted([reply_day, "2027-04-23"]) if late else [reply_day, "2027-04-23"]):
            self._step(day)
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
        # missed stays missed (R17 minor 3): the run that reads the late reply does not cancel the window
        self.assertEqual(window["status"], "missed")
        self.assertEqual(followup.deadline_outcome(self.conn, window, _dt.date(2027, 4, 25))[0], "missed")

    def _late_erasure_reply(self, reply_day, cls):
        """An erasure letter (04-09) and its reminder (05-14, window to 05-28); *reply_day*'s reply to the erasure
        letter is reviewed after the silence run of 05-29 escalated the erasure silence."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-04-09")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-09T10:00:00Z' WHERE id = ?", (erasure["id"],))
        self._deadline(self.case, erasure, "2027-05-10")
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE request_id = ?", (erasure["id"],))
        reminder = self._sent_reminder("BR-ABCDEFGH-02", "2027-05-14", "2027-05-28")
        self.conn.execute("UPDATE requests SET sent_at = '2027-05-14T10:00:00Z' WHERE id = ?", (reminder["id"],))
        self.mid = self._msg(cls, day=reply_day, needs_review=1)
        self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?", (erasure["id"], self.mid))
        for day in sorted([reply_day, "2027-05-29"]):  # the days in the order they came (R18-C2)
            self._step(day)
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_erasure"))
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (self.mid,))
        self._today("2027-05-31")
        followup.handle_messages(self._ctx())

    def _silence_erasure_left(self):
        return (self._rows("SELECT 1 FROM complaints WHERE reason = 'silence_erasure' AND status = 'ready'"),
                self._rows("SELECT 1 FROM human_tasks WHERE kind = 'complaint_filing' "
                           "AND task_key = 'silence_erasure' AND status = 'open'"))

    def test_r17_2_a_late_reviewed_reply_to_the_erasure_letter_in_the_window_leaves_no_silence_pack(self):
        for cls in ("erasure_confirmed", "no_data", "refused"):
            with self.subTest(cls=cls):
                self.setUp()
                self._late_erasure_reply("2027-05-20", cls)
                self.assertEqual(self._silence_erasure_left(), ([], []))
                self.assertEqual(self._silence_access_left(), ([], []))

    def test_r17_2_a_late_reviewed_reply_to_the_erasure_letter_after_the_window_keeps_the_silence_pack(self):
        for cls in ("erasure_confirmed", "no_data", "refused"):
            with self.subTest(cls=cls):
                self.setUp()
                self._late_erasure_reply("2027-05-30", cls)  # after the run of 05-29: the silence was real when it escalated
                ready, filing = self._silence_erasure_left()
                self.assertEqual((len(ready), len(filing)), (1, 1))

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

    def _moved_chain(self, receipt):
        """The access letter (response date 04-05) and a readdress letter made on *receipt* with its own, later date."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        return self._readdress(receipt, receipt)

    def test_r17_1_a_later_date_of_the_chain_makes_the_early_letter_obsolete_by_its_row_count_alone(self):
        readdress = self._moved_chain("2027-03-10")  # its own date is later than the access letter's 04-05
        current = followup.chain_current_response(self.conn, self.request)
        self.assertEqual(current["request_id"], readdress["id"])
        # the access letter has ONE row; only the chain's current row (not its own count) says the date moved on (N2)
        self.assertEqual(len(self._rows("SELECT 1 FROM deadlines WHERE request_id = ?", self.request["id"])), 1)
        verdict, reason = followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 8))
        self.assertEqual(verdict, "obsolete")
        self.assertIn(f"moved to {current['due_date']}", reason)

    def test_r17_1_the_gate_cancels_the_access_letters_reminder_when_the_readdress_row_is_missed(self):
        readdress = self._moved_chain("2027-03-06")  # own date 2027-04-06
        day = _dt.date(2027, 4, 9)  # past both dates plus the grace
        self.assertEqual(followup.silence_verdict(self.conn, self.request, day)[0], "ok")  # the date is the chain's
        verdict, reason = followup.silence_verdict(self.conn, self.request, day, reminder=True)
        self.assertEqual(verdict, "obsolete")
        self.assertIn("another letter of the chain", reason)
        self.assertEqual(followup.silence_verdict(self.conn, readdress, day, reminder=True)[0], "ok")

    def test_d4_the_send_gate_asks_for_the_reminder_verdict_of_a_reminder_letter(self):
        from brokerrights import mailer
        readdress = self._moved_chain("2027-03-06")  # own date 2027-04-06
        day = _dt.date(2027, 4, 9)
        old = self._request(self.case, "reminder", "BR-ABCDEFGH-03", ACCESS_REF, receipt="2027-04-09")
        new = self._request(self.case, "reminder", "BR-ABCDEFGH-04", readdress["ref"], receipt="2027-04-09")
        gate = mailer.silence_gate(self.conn, old, day)  # the chain's date belongs to the readdress letter, not this one
        self.assertIsNotNone(gate)
        self.assertEqual(gate[0], "cancelled")
        self.assertIn("another letter of the chain", gate[1])
        self.assertIsNone(mailer.silence_gate(self.conn, new, day))

    def test_r17_1_one_reminder_per_chain_for_a_moved_reply_in_the_planning(self):
        readdress = self._moved_chain("2027-03-06")
        self._step("2027-04-08")  # the access letter is past its grace, the readdress letter is not
        self.assertEqual(self._requests("reminder"), [])
        self._step("2027-04-09")
        (reminder,) = self._requests("reminder")
        self.assertEqual(reminder["parent_ref"], readdress["ref"])
        self._step("2027-04-10")
        self.assertEqual(len(self._requests("reminder")), 1)
        self.assertEqual(sorted(r["status"] for r in self._rows(
            "SELECT status FROM deadlines WHERE kind = 'statutory_response'")), ["missed", "missed"])

    def test_r17_1_a_resumed_case_owes_one_reminder_per_chain(self):
        readdress = self._moved_chain("2027-03-06")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        for row in self._rows("SELECT id FROM deadlines"):
            self.conn.execute("INSERT INTO meta (key, value) VALUES (?, '1')",
                              (followup._HELD_REMINDER_PREFIX + str(row["id"]),))
        self._today("2027-04-12")
        self.assertEqual(followup._remind_held(self._ctx(), frozenset()), 1)
        (reminder,) = self._requests("reminder")
        self.assertEqual(reminder["parent_ref"], readdress["ref"])

    def test_r17_1_the_send_path_sends_one_reminder_per_chain(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        readdress = self._moved_chain("2027-03-06")
        self.conn.commit()
        for day in ("2027-04-08", "2027-04-09", "2027-04-10", "2027-04-11"):
            os.environ["BR_TODAY"] = day
            routine.run(send=True, offline=True)
        reminders = self._requests("reminder")
        self.assertEqual([(r["parent_ref"], r["state"]) for r in reminders], [(readdress["ref"], "sent")])
        self.assertEqual(len(server.messages), 1)

    def test_r16_n4_a_later_dated_letter_is_not_read_extended_by_an_earlier_extension(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self._msg("extension", day="2027-03-20")
        self._step("2027-03-20")  # extended to 2027-06-07 on the access letter
        readdress = self._readdress("2027-05-20", "2027-05-20")  # its own date is later than the extended one
        own = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'",
                         readdress["id"])[0]
        self.assertGreater(own["due_date"], "2027-06-07")
        self.assertEqual(followup.deadline_outcome(self.conn, own, _dt.date(2027, 6, 10))[0], "open")
        self.assertEqual(followup.deadline_outcome(self.conn, own, _dt.date(2027, 7, 1))[0], "missed")

    def test_r16_n12_a_cancelled_row_is_never_the_chains_current_response(self):
        readdress = self._moved_chain("2027-03-10")  # its own date is later than the access letter's 04-05
        own = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'",
                         readdress["id"])[0]
        self.assertEqual(followup.chain_current_response(self.conn, self.request)["id"], own["id"])
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (own["id"],))
        current = followup.chain_current_response(self.conn, self.request)
        self.assertEqual(current["request_id"], self.request["id"])
        self.assertEqual([r["id"] for r in followup._chain_response_rows(self.conn, self.request)], [current["id"]])


class TestResubmissionAfterReminder(_FollowupBase):
    """FIX119 (R18-A): a form resubmitted after the reminder went out never leaves the new date unchased."""

    _today = TestTime._today
    _step = TestTime._step
    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder
    _readdress = TestWindowAttribution._readdress
    _moved_chain = TestWindowAttribution._moved_chain

    def _resubmitted(self, window=True):
        """Date 04-05 missed, reminder sent on 04-08 (window to 04-22), a form resubmitted on 04-12 (new date 05-12)."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        if not window:
            self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE kind = 'reminder_window'")
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, created_at, "
            "updated_at) VALUES (?, ?, 'statutory_response', '2027-04-12', '2027-05-12', 'L03;E03', 'open', ?, ?)",
            (self.case["id"], self.request["id"], now, now))
        return reminder

    def test_r18_a_the_window_follows_the_newer_statutory_date_and_the_silence_after_it_escalates(self):
        self._resubmitted()
        self._step("2027-04-23")  # the window's last day has passed, the new date has not
        window, = self._rows("SELECT * FROM deadlines WHERE kind = 'reminder_window'")
        self.assertEqual((window["status"], window["due_date"]), ("open", "2027-05-14"))
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self._step("2027-05-14")
        self.assertEqual(self._case_now()["stage"], "access_sent")  # not yet after the new date plus the grace
        self._step("2027-05-15")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        self.assertEqual(len(self._requests("erasure_objection")), 1)
        self.assertEqual(len(self._requests("reminder")), 1)  # one reminder letter exists per chain

    def test_r18_a_a_home_whose_window_was_already_cancelled_gets_one_for_the_missed_date(self):
        self._resubmitted(window=False)
        self._step("2027-05-15")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        self.assertEqual(len(self._requests("erasure_objection")), 1)

    def test_r18_a_no_window_is_opened_for_a_date_a_reminder_went_out_after_or_that_is_still_ahead(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE kind = 'reminder_window'")
        self._step("2027-04-10")  # the reminder (04-08) went out after the date (04-05): it covers it
        self.assertEqual(self._deadline_windows(), ["cancelled"])

    def _deadline_windows(self):
        return [r["status"] for r in self._rows("SELECT status FROM deadlines WHERE kind = 'reminder_window'")]

    def test_r18_a_the_send_path_ends_a_resubmission_in_the_erasure_letter(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.commit()
        day = _dt.date(2027, 4, 5)
        subjects_sent = []
        seen = 0
        while day <= _dt.date(2027, 5, 25):
            os.environ["BR_TODAY"] = day.isoformat()
            if day == _dt.date(2027, 4, 12):
                case = self._case_now()
                task_id = tasks.open_task(
                    self.conn, "web_form", case_id=int(case["id"]), broker_id=case["broker_id"], key=ACCESS_REF,
                    payload={"broker_id": case["broker_id"], "request_id": int(self.request["id"]),
                             "request_ref": ACCESS_REF, "kind": "access", "origin": "reply_redirect"})
                self.conn.commit()
                out = io.StringIO()
                with helpers.human_gate_passes(), contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(["--json", "tasks", "done", str(task_id), "--outcome", "submitted"]), 0)
            routine.run(send=True, offline=True)
            for message in server.messages[seen:]:
                subjects_sent.append((day.isoformat(),
                                      str(email.message_from_bytes(message["data_bytes"],
                                                                   policy=email.policy.default)["subject"])))
            seen = len(server.messages)
            day += _dt.timedelta(days=1)
        self.assertEqual([r["state"] for r in self._requests("reminder")], ["sent"])
        erasure, = self._requests("erasure_objection")
        self.assertEqual(erasure["state"], "sent")
        self.assertEqual(len(subjects_sent), 2, subjects_sent)  # the reminder, then the erasure letter after 05-14
        self.assertEqual(subjects_sent[0][0], "2027-04-08")
        self.assertGreaterEqual(subjects_sent[1][0], "2027-05-15")
        self.assertNotEqual(self._case_now()["stage"], "access_sent")  # no stall

    def test_d4_a_reminder_planned_for_a_letter_that_lost_the_chains_current_date_is_cancelled_at_send(self):
        server = FakeSMTP()
        server.start()
        self.addCleanup(server.stop)
        helpers.make_send_ready(self.conn, self.home, server.port, lock=False)
        self.conn.execute("UPDATE brokers SET country = 'PT'")
        readdress = self._moved_chain("2027-03-06")  # the chain's current date is 04-06, on the readdress letter
        stale = self._request(self.case, "reminder", "BR-ABCDEFGH-03", ACCESS_REF, receipt=None)
        self.conn.execute("UPDATE requests SET state = 'planned', sent_at = NULL, receipt_date = NULL WHERE id = ?",
                          (stale["id"],))
        self.conn.commit()
        os.environ["BR_TODAY"] = "2027-04-09"
        routine.run(send=True, offline=True)
        stale = self._rows("SELECT * FROM requests WHERE id = ?", stale["id"])[0]
        self.assertEqual(stale["state"], "cancelled")
        self.assertTrue(stale["state_reason"].startswith("send gate:"), stale["state_reason"])
        sent = [r for r in self._requests("reminder") if r["state"] == "sent"]
        self.assertEqual([r["parent_ref"] for r in sent], [readdress["ref"]])
        self.assertEqual(len(server.messages), 1)


class TestSilencePackByItsGround(_FollowupBase):
    """FIX120 (R18-B, R18-C): each silence pack is judged by its own ground, and a late review equals a review on arrival."""

    _today = TestTime._today
    _step = TestTime._step
    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder

    def _erasure_state(self):
        """Access letter 03-05 (date missed), erasure letter 04-09 (date 05-10 missed), its reminder 05-14 (window to 05-28)."""
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        erasure = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-04-09")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-09T10:00:00Z' WHERE id = ?", (erasure["id"],))
        self._deadline(self.case, erasure, "2027-05-10")
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE request_id = ?", (erasure["id"],))
        reminder = self._sent_reminder("BR-ABCDEFGH-02", "2027-05-14", "2027-05-28")
        self.conn.execute("UPDATE requests SET sent_at = '2027-05-14T10:00:00Z' WHERE id = ?", (reminder["id"],))
        return erasure, reminder

    def _threaded_on(self, kind, erasure, reminder):
        """The letter of *kind* a reply is threaded on: the chains' own letters, else one made for the cell."""
        if kind == "access":
            return self.request
        if kind == "erasure_objection":
            return erasure
        if kind == "reminder":
            return reminder
        parent = erasure["ref"] if kind in ("id_wall_reply", "readdress") else ""  # follow-ups continue a letter
        letter = self._request(self.case, kind, "BR-ABCDEFGH-03", parent, receipt="2027-04-09")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-09T10:00:00Z' WHERE id = ?", (letter["id"],))
        return letter

    def _cell(self, cls, kind, late, reply_day="2027-05-20"):
        """One reply of *cls* threaded on a letter of *kind*, inside the erasure window; reviewed on arrival or late."""
        self.setUp()
        erasure, reminder = self._erasure_state()
        letter = self._threaded_on(kind, erasure, reminder)
        for day in sorted({reply_day, "2027-05-29"}):  # the reply is on file from its own day, not before
            if day == reply_day:
                mid = self._msg(cls, day=reply_day, needs_review=1 if late else 0)
                self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?", (letter["id"], mid))
            self._step(day)
        if late:
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (mid,))
            self._today("2027-05-31")
            followup.handle_messages(self._ctx())
        self._step("2027-06-01")
        return self._state()

    def _state(self):
        # what is still owed or standing: the packs not closed, every window's status, the tasks still open (a pack that
        # was made and closed, and a review task that was done, are the late run's history, not an obligation)
        return {
            "packs": sorted((r["reason"], r["status"]) for r in self._rows(
                "SELECT * FROM complaints WHERE status != 'closed'")),
            # the rescan date of a closed case is a year from the day it closed, so it is the review's own day (not compared)
            "windows": sorted((r["kind"], r["status"], r["due_date"]) for r in self._rows(
                "SELECT * FROM deadlines WHERE kind != 'rescan_due'")),
            "tasks": sorted((t["kind"], t["task_key"]) for t in self._rows(
                "SELECT * FROM human_tasks WHERE status = 'open'")),
        }

    def _access_reply(self, cls, late, reply_day):
        """The access reminder went on 04-08 (window to 04-22); *cls* received on *reply_day*, reviewed on arrival or late."""
        self.setUp()
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        reminder = self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T10:00:00Z' WHERE id = ?", (reminder["id"],))
        for day in sorted({reply_day, "2027-04-23"}):  # the reply is on file from its own day, not before
            if day == reply_day:
                mid = self._msg(cls, day=reply_day, needs_review=1 if late else 0)
            self._step(day)
        if late:
            self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (mid,))
            self._today("2027-04-27")
            followup.handle_messages(self._ctx())
        self._step("2027-04-28")
        return self._state()

    def test_r18_c1_a_window_the_closed_case_leaves_behind_is_missed_for_every_reply_class(self):
        for cls in ("no_data", "erasure_confirmed", "data_provided", "refused"):
            with self.subTest(cls=cls):
                self._access_reply(cls, False, "2027-04-23")  # the day after the window's last day
                window = self._rows("SELECT status FROM deadlines WHERE kind = 'reminder_window'")
                self.assertEqual([r["status"] for r in window], ["missed"])
                self.assertEqual(self._case_now()["stage"] in ("closed_no_data", "closed_claimed_erased"),
                                 cls in ("no_data", "erasure_confirmed"))

    def test_r18_c2_a_reply_on_the_escalation_day_reviewed_late_leaves_what_a_review_on_arrival_leaves(self):
        for cls in ("data_provided", "refused", "no_data", "erasure_confirmed"):
            with self.subTest(cls=cls):
                early, late = self._access_reply(cls, False, "2027-04-23"), self._access_reply(cls, True, "2027-04-23")
                self.assertEqual(late, early)
                self.assertNotIn(("silence_access", "ready"), late["packs"])
                self.assertNotIn(("complaint_filing", "silence_access"), late["tasks"])

    def test_r18_c2_a_reply_after_the_escalation_day_leaves_the_pack_whenever_it_is_reviewed(self):
        for cls in ("data_provided", "refused", "no_data", "erasure_confirmed"):
            with self.subTest(cls=cls):
                early, late = self._access_reply(cls, False, "2027-04-24"), self._access_reply(cls, True, "2027-04-24")
                self.assertEqual(late, early)
                self.assertIn(("silence_access", "ready"), late["packs"])  # the silence was real when it escalated
                self.assertIn(("complaint_filing", "silence_access"), late["tasks"])

    def test_r18_b_a_reply_threaded_on_the_access_letter_after_the_erasure_window_keeps_the_erasure_pack(self):
        for cls in sorted(followup._CASE_WIDE):
            with self.subTest(cls=cls):
                late = self._cell(cls, "access", True, reply_day="2027-05-30")  # after the run of 05-29
                self.assertEqual(late, self._cell(cls, "access", False, reply_day="2027-05-30"))
                self.assertIn(("silence_erasure", "ready"), late["packs"])

    def test_the_table_of_reply_class_by_letter_kind_by_timing_is_generated_and_every_cell_agrees(self):
        # the cells come from the code: the classifier's classes and the letter kinds the requests table allows; a
        # class or kind added to either fails here until the table below handles it
        import re
        schema = (Path(followup.__file__).parent / "migrations" / "0001_init.sql").read_text(encoding="utf-8")
        kinds = re.search(r"CREATE TABLE requests.*?kind\s+TEXT NOT NULL CHECK \(kind IN \(([^)]*)\)", schema, re.S)
        kinds = set(re.findall(r"'(\w+)'", kinds.group(1)))
        handled_kinds = {"access", "erasure_objection", "objection_dm", "withdraw_consent", "reminder", "id_wall_reply",
                         "readdress"}
        handled_classes = {"bounce", "auto_reply", "acknowledged", "extension", "id_request", "more_info_request",
                           "use_form", "verify_link", "moved", "no_data", "data_provided", "erasure_confirmed",
                           "refused", "unknown"}
        self.assertEqual(kinds, handled_kinds)
        self.assertEqual(set(classify.CLASSES), handled_classes)
        for cls in sorted(classify.CLASSES):
            for kind in sorted(kinds):
                with self.subTest(cls=cls, kind=kind):
                    early, late = self._cell(cls, kind, False), self._cell(cls, kind, True)
                    self.assertEqual(late, early)
                    if cls in followup._CASE_WIDE:  # a reply that settles the case, in time for the erasure date
                        self.assertNotIn(("silence_erasure", "ready"), late["packs"])
                        self.assertNotIn(("complaint_filing", "silence_erasure"), late["tasks"])


class TestReaddressKeepsItsDate(_FollowupBase):
    """R20-A: a readdress letter whose request was answered before it left keeps its date and its reminders; only the
    complaint text says that the reply was recorded before the letter was re-sent (wording only)."""

    _today = TestTime._today
    _step = TestTime._step
    _readdress = TestWindowAttribution._readdress

    def _letter(self):
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
        return self._readdress("2027-03-07", "2027-03-07")  # left on 03-07 with its own date 2027-04-07

    def _reply_before(self, cls="data_provided", needs_review=0, day="2027-03-06"):
        return self._msg(cls, day=day, needs_review=needs_review)

    def _live_rows(self, request):
        return self._rows("SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled'", request["id"])

    def _pack_lines(self, lang="en"):
        from brokerrights import complaints
        case = self._case_now()
        facts = complaints._facts(self.conn, case, complaints._sent_requests(self.conn, int(case["id"])), lang,
                                  _dt.date(2027, 4, 20))
        return [line for line in facts.splitlines() if "BR-ABCDEFGH-02 (" in line]

    def test_the_letter_keeps_its_response_date_and_the_chain_reads_it(self):
        letter = self._letter()
        self._reply_before()
        self._step("2027-03-21")
        rows = self._live_rows(letter)
        self.assertEqual([row["due_date"] for row in rows], ["2027-04-07"])
        self.assertEqual(followup.deadline_outcome(self.conn, rows[0], _dt.date(2027, 3, 21))[0], "met")
        self.assertEqual(followup.chain_current_response(self.conn, letter)["request_id"], letter["id"])
        self.assertEqual(self._rows("SELECT state FROM requests WHERE id = ?", letter["id"])[0]["state"], "sent")

    def test_the_pack_says_the_reply_was_recorded_before_the_letter_was_re_sent(self):
        self._letter()
        self._reply_before()
        lines = self._pack_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("a reply was recorded in time", lines[0])
        self.assertIn("recorded on 6 March 2027, before this letter was re-sent", lines[0])

    def test_the_portuguese_pack_says_it_in_portuguese(self):
        self._letter()
        self._reply_before()
        lines = self._pack_lines("pt")
        self.assertEqual(len(lines), 1)
        self.assertIn("foi registada uma resposta dentro do prazo", lines[0])
        self.assertIn("antes de esta carta ser reenviada", lines[0])

    def test_no_such_sentence_for_a_reply_after_the_letter_left_or_one_not_yet_reviewed(self):
        self._letter()
        late = self._reply_before(day="2027-03-10")  # three days after the letter left (03-07)
        pending = self._reply_before(needs_review=1)
        self.assertEqual(len(self._pack_lines()), 1)
        self.assertNotIn("re-sent", self._pack_lines()[0])
        self.conn.execute("DELETE FROM messages WHERE id = ?", (late,))
        self.assertNotIn("re-sent", self._pack_lines()[0])
        self.conn.execute("UPDATE messages SET needs_review = 0 WHERE id = ?", (pending,))
        self.assertIn("re-sent", self._pack_lines()[0])

    def test_the_sentence_is_only_for_a_readdress_letter(self):
        self._letter()
        self._reply_before()
        case = self._case_now()
        from brokerrights import complaints
        facts = complaints._facts(self.conn, case, complaints._sent_requests(self.conn, int(case["id"])), "en",
                                  _dt.date(2027, 4, 20))
        self.assertEqual(sum("before this letter was re-sent" in line for line in facts.splitlines()), 1)

    def test_a_reply_stamped_the_second_a_letter_left_answers_the_earlier_request(self):  # R19, item 4a: the one boundary
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
        mid = self._reply_before(day="2027-03-05")
        self.conn.execute("UPDATE messages SET received_at = '2027-03-05T10:00:00Z' WHERE id = ?", (mid,))
        request = self._rows("SELECT * FROM requests WHERE id = ?", self.request["id"])[0]
        case_id = int(self.case["id"])
        self.assertFalse(followup._substantive_reply(self.conn, case_id, request))  # in hand when the letter went
        self.conn.execute("UPDATE messages SET received_at = '2027-03-05T10:00:01Z' WHERE id = ?", (mid,))
        self.assertTrue(followup._substantive_reply(self.conn, case_id, request))

    def test_the_send_gate_holds_back_no_readdress_letter_whatever_its_state(self):  # R19 m-1: drafted and tempfailed alike
        from brokerrights import mailer
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
        letter = self._request(self.case, "readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-03-07")
        self._reply_before(day="2027-03-08")
        self._today("2027-03-09")
        for state, reason in (("drafted", None), ("planned", None), ("failed", "tempfail 451")):
            self.conn.execute("UPDATE requests SET state = ?, state_reason = ?, attempts = 1, sent_at = NULL, "
                              "receipt_date = NULL WHERE id = ?", (state, reason, letter["id"]))
            row = self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]
            self.assertIsNone(mailer.silence_gate(self.conn, row), state)

    def test_a_form_resubmission_on_a_readdress_letter_leaves_one_open_date(self):  # R19 M-1
        from brokerrights import tasks
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
        letter = self._readdress("2027-03-07", "2027-03-07")
        mid = self._msg("use_form", day="2027-03-10")
        self.conn.execute("UPDATE messages SET request_id = ? WHERE id = ?", (letter["id"], mid))

        def run(day):
            self._today(day)
            ctx = self._ctx()
            ctx.send = True
            followup.step(ctx)
        run("2027-03-10")
        (task,) = self._tasks("web_form")
        tasks.done(self.conn, int(task["id"]), outcome="submitted", today=_dt.date(2027, 3, 12))
        for day in ("2027-03-13", "2027-04-10", "2027-04-20"):
            run(day)
        rows = self._rows("SELECT * FROM deadlines WHERE request_id = ? AND status = 'open' "
                          "AND kind = 'statutory_response'", letter["id"])
        self.assertLessEqual(len(rows), 1)  # the date the form replaced is not brought back beside the new one

    def test_the_reply_holds_back_nothing(self):
        letter = self._letter()
        self.conn.execute("UPDATE deadlines SET status = 'open' WHERE request_id = ?", (letter["id"],))
        self._reply_before(day="2027-03-06")
        self._step("2027-04-30")
        self.assertEqual(self._rows("SELECT state FROM requests WHERE id = ?", letter["id"])[0]["state"], "sent")
        self.assertEqual(len(self._live_rows(letter)), 1)


class TestResponseRowFollowsItsClasses(_FollowupBase):
    """R20-B: a response row is stored as the CURRENT classes of its replies read it, in both directions, and a
    person's class (``tasks done`` on a review, ``classify set``) is read at once, not at the next run."""

    _today = TestTime._today
    _step = TestTime._step

    def setUp(self):
        super().setUp()
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z' WHERE id = ?", (self.request["id"],))
        self.request = self.conn.execute("SELECT * FROM requests WHERE id = ?", (self.request["id"],)).fetchone()

    def _status(self):
        return self._rows("SELECT status FROM deadlines WHERE id = ?", self.deadline)[0]["status"]

    def _data_reply_applied(self):
        pk = self._msg("data_provided", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._status(), "met")
        return pk

    def _correct(self, pk, cls="acknowledged"):
        with db.transaction(self.conn):
            classify.set_class(self.conn, pk, cls)  # what a person's answer stores, and nothing else

    def test_a_met_row_whose_class_was_corrected_is_held_and_not_chased(self):  # FIX141: was "chased at the next run"
        pk = self._data_reply_applied()
        self._correct(pk)
        self.assertEqual(self._status(), "met")  # nothing read the class yet
        self._step("2027-04-10")  # five days after the response date
        self.assertEqual(self._status(), "met")  # the held case's rows are not read again
        self.assertEqual(self._requests("reminder"), [])  # and no reminder is made
        self.assertEqual(self._rows("SELECT due_date FROM deadlines WHERE id = ?", self.deadline)[0][0], "2027-04-05")

    def test_a_met_row_whose_class_was_corrected_before_its_date_stays_met_on_its_date(self):  # FIX141: was "open"
        pk = self._data_reply_applied()
        self._correct(pk)
        self._step("2027-04-03")
        self.assertEqual(self._status(), "met")
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._rows("SELECT due_date FROM deadlines WHERE id = ?", self.deadline)[0][0], "2027-04-05")

    def test_a_class_corrected_back_to_a_substantive_one_leaves_the_held_row_as_it_is(self):  # FIX141
        pk = self._data_reply_applied()
        self._correct(pk)
        self._step("2027-04-03")
        self.assertEqual(self._status(), "met")
        self._correct(pk, "data_provided")
        self._step("2027-04-03")
        self.assertEqual(self._status(), "met")

    def test_a_row_stored_open_that_the_replies_meet_is_met(self):
        self._msg("data_provided", day="2027-04-01")
        self.assertEqual(self._status(), "open")
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 3))
        self.assertEqual(self._status(), "met")

    # -- an UNHELD case still reads its rows from the classes (FIX141: a held case does not, the tests above) ---------------
    def test_an_unheld_row_stored_met_with_no_reply_to_support_it_is_opened_again(self):
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE id = ?", (self.deadline,))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 3))
        self.assertEqual(self._status(), "open")  # no reply meets it, and its date has not come
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE id = ?", (self.deadline,))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 10))
        self.assertEqual(self._status(), "open")  # also after its date: it is opened, and the run then chases it
        self._step("2027-04-10")
        self.assertEqual(self._status(), "missed")

    _window = TestTime._window
    _sent_reminder = TestTime._sent_reminder

    def test_an_unheld_reminder_window_stored_open_that_a_reply_meets_is_met(self):  # R21: the window row reads classes too
        self._sent_reminder(ACCESS_REF, "2027-04-06", "2027-04-27")
        pk = self._msg("data_provided", day="2027-04-10")
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))
        window = lambda: self._rows("SELECT status FROM deadlines WHERE kind = 'reminder_window'")[0]["status"]
        self.assertEqual(window(), "open")
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 12))
        self.assertEqual(window(), "met")

    def test_an_unheld_missed_row_that_no_reminder_covers_is_opened_so_a_reminder_is_planned(self):  # R21
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 10))
        self.assertEqual(self._status(), "open")

    def test_an_unheld_missed_row_that_a_sent_reminder_covers_stays_missed(self):  # R21
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        self._sent_reminder(ACCESS_REF, "2027-04-06", "2027-04-27")
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 10))
        self.assertEqual(self._status(), "missed")

    def test_a_met_row_stored_without_a_reply_on_a_closed_unheld_case_is_left_alone(self):
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE id = ?", (self.deadline,))
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data' WHERE id = ?", (self.case["id"],))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 3))
        self.assertEqual(self._status(), "met")

    def test_a_run_reads_the_classes_into_the_rows_of_an_unheld_case(self):
        pk = self._msg("data_provided", day="2027-04-01")
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))  # handled: no effect left
        self.assertEqual(self._status(), "open")
        self._step("2027-04-03")
        self.assertEqual(self._status(), "met")  # only the run's own settling reads the class into the row

    def test_a_late_review_of_a_waiting_reply_reads_its_class_into_the_row_at_once_and_holds_nothing(self):
        pk = self._msg("unknown", day="2027-04-01", needs_review=1)
        followup._open_task(self.conn, "review_reply", self.case, f"{pk}:erasure_data", {"message_id": pk})
        task = self._tasks("review_reply")[0]
        tasks.done(self.conn, int(task["id"]), outcome="data_provided")
        self.assertEqual(self._status(), "met")
        self.assertIsNone(self._case_now()["held_at"])  # a late review is no correction: it behaves as an on-arrival class

    def test_classify_set_on_a_waiting_reply_reads_its_class_into_the_row_at_once_and_holds_nothing(self):
        pk = self._msg("unknown", day="2027-04-01", needs_review=1)
        with helpers.human_gate_passes():
            classify.cmd_set(SimpleNamespace(message_id=pk, cls="data_provided"))
        self.assertEqual(self._status(), "met")
        self.assertIsNone(self._case_now()["held_at"])

    def test_a_missed_row_stays_missed_whatever_the_replies_read(self):
        self._msg("data_provided", day="2027-04-08")  # after the response date
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 10))
        self.assertEqual(self._status(), "missed")
        self._step("2027-04-10")
        self.assertEqual(self._status(), "missed")

    def test_a_met_row_of_a_closed_case_is_left_alone(self):
        pk = self._data_reply_applied()
        self._correct(pk)
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data' WHERE id = ?", (self.case["id"],))
        followup.settle_response_rows(self.conn, _dt.date(2027, 4, 10))
        self.assertEqual(self._status(), "met")

    def test_classify_set_reads_the_class_at_once(self):
        pk = self._data_reply_applied()
        with helpers.human_gate_passes():
            classify.cmd_set(SimpleNamespace(message_id=pk, cls="acknowledged"))
        self.assertEqual(self._status(), "met")  # FIX141: held, the row is not read again (was "open")
        self.assertIsNotNone(self._case_now()["held_at"])

    def test_a_review_task_answer_reads_the_class_at_once(self):
        pk = self._data_reply_applied()
        followup._open_task(self.conn, "review_reply", self.case, f"{pk}:erasure_data", {"message_id": pk})
        task = self._tasks("review_reply")[0]
        tasks.done(self.conn, int(task["id"]), outcome="acknowledged")
        self.assertEqual(self._status(), "met")  # FIX141: held, the row is not read again (was "open")
        self.assertIsNotNone(self._case_now()["held_at"])


class TestReplyProvesLetterLeft(_FollowupBase):
    """R20-C: a reply In-Reply-To a letter in send_unknown proves it left and closes THAT letter's unknown_outcome
    task (found by its exact ref, never by a substring of another ref); each guard of ``_reply_proves_left`` is pinned."""

    CLAIM = "2027-04-01T09:00:00Z"

    def _unknown(self, ref):
        letter = self._request(self.case, "erasure_objection", ref, "parent-of-" + ref)
        self.conn.execute("UPDATE requests SET state = 'send_unknown', sent_at = NULL, receipt_date = NULL, "
                          "updated_at = ? WHERE id = ?", (self.CLAIM, letter["id"]))
        tasks.open_task(self.conn, "unknown_outcome", case_id=int(self.case["id"]), broker_id="d-pt-people-example",
                        key=ref, payload={"request_ref": ref, "claim_time": self.CLAIM, "reason": "interrupted run"})
        return self._rows("SELECT * FROM requests WHERE ref = ?", ref)[0]

    def _reply_to(self, letter, cls="data_provided", day="2027-04-02", method="in_reply_to"):
        pk = self._msg(cls, day=day)
        self.conn.execute("UPDATE messages SET request_id = ?, match_method = ? WHERE id = ?",
                          (letter["id"], method, pk))
        followup.handle_messages(self._ctx())
        return pk

    def _state(self, ref):
        return self._rows("SELECT state, sent_at FROM requests WHERE ref = ?", ref)[0]

    def _task_status(self, ref):
        return self._rows("SELECT status FROM human_tasks WHERE kind = 'unknown_outcome' AND task_key = ?", ref)[0]["status"]

    def test_the_task_of_a_ref_that_contains_another_ref_is_left_alone(self):
        longer = self._unknown("BR-ABCDEFGH-100")  # its payload holds "BR-ABCDEFGH-10" as a substring
        shorter = self._unknown("BR-ABCDEFGH-10")
        self.conn.execute("DELETE FROM human_tasks WHERE task_key = 'BR-ABCDEFGH-10'")  # the shorter letter has no task
        self._reply_to(shorter)
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "sent")
        self.assertEqual(self._state(longer["ref"])["state"], "send_unknown")
        self.assertEqual(self._task_status(longer["ref"]), "open")

    def test_each_of_two_refs_one_inside_the_other_closes_its_own_task(self):
        longer = self._unknown("BR-ABCDEFGH-100")
        shorter = self._unknown("BR-ABCDEFGH-10")
        self._reply_to(shorter)
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "sent")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "done")
        self.assertEqual(self._state(longer["ref"])["state"], "send_unknown")
        self.assertEqual(self._task_status(longer["ref"]), "open")

    def test_the_letter_is_sent_at_its_own_claim_time_and_its_task_is_closed(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self._reply_to(letter)
        row = self._state("BR-ABCDEFGH-10")
        self.assertEqual((row["state"], row["sent_at"]), ("sent", self.CLAIM))
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "done")
        self.assertEqual(len(self._rows("SELECT id FROM deadlines WHERE request_id = ?", letter["id"])), 1)

    def test_a_bounce_proves_nothing_about_the_letter(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self._reply_to(letter, cls="bounce")
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "send_unknown")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "open")

    def test_a_reply_that_is_not_threaded_on_the_letter_proves_nothing(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self._reply_to(letter, method="ref_and_domain")
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "send_unknown")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "open")

    def test_a_reply_from_before_the_claim_is_left_to_the_person(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self._reply_to(letter, day="2027-03-30")
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "send_unknown")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "open")

    def test_a_closed_case_gets_the_letter_marked_sent_and_no_response_date(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self.conn.execute("UPDATE cases SET stage = 'closed_by_human' WHERE id = ?", (self.case["id"],))
        self._reply_to(letter)
        self.assertEqual(self._state("BR-ABCDEFGH-10")["state"], "sent")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "done")
        self.assertEqual(self._rows("SELECT id FROM deadlines WHERE request_id = ?", letter["id"]), [])

    def test_a_reply_to_a_letter_that_is_not_in_send_unknown_changes_nothing(self):
        letter = self._unknown("BR-ABCDEFGH-10")
        self.conn.execute("UPDATE requests SET state = 'sent', sent_at = '2027-03-30T09:00:00Z' WHERE id = ?",
                          (letter["id"],))
        self._reply_to(letter)
        self.assertEqual(self._state("BR-ABCDEFGH-10")["sent_at"], "2027-03-30T09:00:00Z")
        self.assertEqual(self._task_status("BR-ABCDEFGH-10"), "open")


class TestCaseHold(_FollowupBase):
    """FIX141 (R23): a person corrects the class of a handled reply, so the case is HELD: no automatic letter, no pack,
    the unsent letters are cancelled, the dates keep their dates, one task per case, and closing it resumes nothing."""

    def _step(self, day):
        os.environ["BR_TODAY"] = day
        return followup.step(self._ctx())

    def _handled(self, cls="data_provided"):
        pk = self._msg(cls)
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))
        return pk

    def _correct(self, pk, cls):
        with db.transaction(self.conn):
            return classify.set_class(self.conn, pk, cls)

    def _hold_tasks(self, status="open"):
        return self._rows("SELECT * FROM human_tasks WHERE kind = 'review_reply' AND task_key = 'hold' AND status = ? "
                          "ORDER BY id", status)

    def _note(self, task):
        return json.loads(task["payload_json"])["note"]

    def test_a_correction_holds_the_case_and_cancels_the_letters_not_yet_sent_in_the_same_transaction(self):
        pk = self._handled()
        planned = self._request(self.case, "reminder", "BR-ABCDEFGH-02", "BR-ABCDEFGH-01")
        self.conn.execute("UPDATE requests SET state = 'planned' WHERE id = ?", (planned["id"],))
        drafted = self._request(self.case, "readdress", "BR-ABCDEFGH-03", "BR-ABCDEFGH-01")
        self.conn.execute("UPDATE requests SET state = 'drafted' WHERE id = ?", (drafted["id"],))
        retry = self._request(self.case, "id_wall_reply", "BR-ABCDEFGH-04", "BR-ABCDEFGH-01")
        self.conn.execute("UPDATE requests SET state = 'failed', state_reason = 'tempfail 451', attempts = 1 WHERE id = ?",
                          (retry["id"],))
        sending = self._request(self.case, "objection_dm", "BR-ABCDEFGH-05", "BR-ABCDEFGH-01")
        self.conn.execute("UPDATE requests SET state = 'sending' WHERE id = ?", (sending["id"],))
        self.assertIsNone(self._case_now()["held_at"])
        self._correct(pk, "acknowledged")
        self.assertIsNotNone(self._case_now()["held_at"])
        states = {r["ref"]: r["state"] for r in self._rows("SELECT ref, state FROM requests")}
        self.assertEqual([states[f"BR-ABCDEFGH-0{n}"] for n in (2, 3, 4)], ["cancelled"] * 3)
        self.assertEqual(states["BR-ABCDEFGH-05"], "sending")  # it may already have left: left alone
        self.assertEqual(states["BR-ABCDEFGH-01"], "sent")
        self.assertEqual(self._rows("SELECT due_date, status FROM deadlines")[0]["due_date"], "2027-04-05")

    def test_n6_a_correction_after_the_hold_task_was_closed_opens_a_new_hold_task_that_names_tasks_letter(self):
        pk = self._handled("data_provided")
        self._correct(pk, "acknowledged")
        (task,) = self._hold_tasks()
        self.conn.execute("UPDATE human_tasks SET status = 'done' WHERE id = ?", (task["id"],))
        self.assertEqual(self._hold_tasks(), [])
        self._correct(pk, "no_data")  # what ``classify set`` does
        (new,) = self._hold_tasks()
        self.assertNotEqual(new["id"], task["id"])
        self.assertIn(f"tasks letter {new['id']} --kind objection_dm", self._note(new))

    def test_n3_the_note_of_a_second_correction_names_what_the_engine_handled_not_the_first_correction(self):
        pk = self._handled("data_provided")
        self._correct(pk, "acknowledged")
        self._correct(pk, "no_data")
        (task,) = self._hold_tasks()
        note = self._note(task)
        self.assertIn(f"message {pk} was handled as data_provided; you set no_data", note)
        self.assertNotIn("handled as acknowledged", note)
        self.assertEqual(json.loads(task["payload_json"])["handled"], {str(pk): "data_provided"})  # kept for the next correction

    def test_n3_a_class_set_back_to_the_one_the_engine_applied_says_again_and_not_applied_is_not_claimed(self):
        pk = self._handled("data_provided")
        self._correct(pk, "acknowledged")
        self._correct(pk, "data_provided")
        (task,) = self._hold_tasks()
        note = self._note(task)
        self.assertIn(f"message {pk} was handled as data_provided; you set data_provided again.", note)
        self.assertNotIn("Not applied for data_provided", note)  # it WAS applied, at arrival

    def test_a_held_case_plans_no_reminder_and_builds_no_pack_however_long_it_waits(self):
        pk = self._handled()
        self._correct(pk, "acknowledged")
        for day in ("2027-04-20", "2027-06-01", "2027-09-01"):
            self._step(day)
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._rows("SELECT * FROM complaints"), [])
        row = self._rows("SELECT due_date, status FROM deadlines WHERE kind = 'statutory_response'")[0]
        self.assertEqual((row["due_date"], row["status"]), ("2027-04-05", "missed"))  # the date stays, and stays missed

    def test_a_held_case_that_was_ready_for_a_pack_builds_none(self):
        pk = self._handled()
        self._correct(pk, "acknowledged")
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready' WHERE id = ?", (self.case["id"],))
        from brokerrights import complaints
        self.assertEqual(complaints.build_ready(self._ctx())["built"], 0)
        self.assertEqual(self._rows("SELECT * FROM complaints"), [])

    def test_f4_a_held_closed_case_rescans_into_a_new_unheld_case_and_the_row_is_met(self):
        pk = self._msg("no_data", day="2027-04-02")
        self._step("2027-04-10")
        self.assertEqual(self._case_now()["stage"], "closed_no_data")
        self._correct(pk, "acknowledged")
        self.assertIsNotNone(self._case_now()["held_at"])
        self._step("2028-04-09")
        self.assertEqual(self._rows("SELECT 1 FROM cases WHERE round = 2"), [])
        result = self._step("2028-04-10")
        self.assertEqual(result["time"]["rescans"], 1)
        new = self._rows("SELECT * FROM cases WHERE round = 2")
        self.assertEqual(len(new), 1)
        self.assertIsNone(new[0]["held_at"])  # the new case is not held
        self.assertIsNotNone(self._case_now()["held_at"])  # the old one stays held
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE kind = 'rescan_due' AND case_id = ?",
                                    self.case["id"])[0]["status"], "met")  # no silent overdue row
        self.assertEqual(len(self._rows("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'access'", new[0]["id"])), 1)

    def test_a_reply_that_arrives_on_a_held_case_makes_no_letter(self):
        self._correct(self._handled(), "acknowledged")
        self._msg("id_request", day="2027-04-08")
        self._step("2027-04-10")
        self.assertEqual(self._requests("id_wall_reply"), [])

    def test_n4_an_id_request_on_a_held_case_opens_a_more_info_task_and_answering_it_restarts_the_clock(self):
        self._correct(self._handled(), "acknowledged")
        self._msg("id_request", day="2027-04-08")
        self._step("2027-04-10")
        row = self._rows("SELECT * FROM deadlines WHERE kind = 'statutory_response'")[0]
        self.assertIsNotNone(row["paused_from"])  # the demand pauses the date
        (task,) = self._tasks("more_info")  # nothing else could restart it: a held case sends no id_wall letter
        payload = json.loads(task["payload_json"])
        self.assertEqual(payload["paused_from"], row["paused_from"])
        self.assertIn(f"tasks done", payload["note"])
        self.assertIn("answered_by_human", payload["note"])
        self.assertIsNotNone(self._case_now()["held_at"])
        os.environ["BR_TODAY"] = "2027-04-12"
        tasks.done(self.conn, int(task["id"]), outcome="answered_by_human", today=util.today_local())
        row = self._rows("SELECT * FROM deadlines WHERE kind = 'statutory_response'")[0]
        self.assertIsNone(row["paused_from"])  # the clock restarted
        self.assertGreater(row["paused_days"], 0)

    def test_p2_the_note_after_correcting_the_new_id_request_of_a_held_case_says_only_what_the_engine_did(self):
        self._correct(self._handled(), "acknowledged")
        pk = self._msg("id_request", day="2027-04-08")
        self._step("2027-04-10")  # the engine pauses the date and opens a more_info task; it plans no id_wall letter
        self.assertEqual(self._rows("SELECT id FROM requests WHERE kind = 'id_wall_reply'"), [])
        self._correct(pk, "more_info_request")
        note = self._note(self._hold_tasks()[0])
        self.assertNotIn("id_wall letter was cancelled", note)  # none existed
        self.assertIn("the pause it took stays until its more_info task is answered", note)
        self.assertNotIn("no pause was taken", note)  # the date is paused
        self.assertIn("no new pause was taken", note)

    def test_p2_the_note_says_no_new_more_info_task_was_opened_while_a_pause_stands_on_one(self):
        self._correct(self._handled(), "acknowledged")
        pk = self._msg("id_request", day="2027-04-08")
        self._step("2027-04-10")
        self._correct(pk, "more_info_request")
        note = self._note(self._hold_tasks()[0])
        self.assertIn("no new more_info task was opened", note)
        self.assertNotIn("no more_info task was opened", note)

    def test_p2_a_letter_cancelled_is_not_said_to_be_the_id_wall_letter_when_the_case_has_none(self):
        self._correct(self._handled(), "acknowledged")
        case = self._rows("SELECT * FROM cases")[0]
        self.assertEqual(self._rows("SELECT id FROM requests WHERE kind = 'id_wall_reply'"), [])
        self.assertEqual(followup._stands(self.conn, case, "id_request", ["BR-ABCDEFGH-09"]), "")  # another letter was cancelled
        self.conn.execute("UPDATE requests SET state = 'cancelled' WHERE case_id = ? AND id = (SELECT MIN(id) FROM requests)",
                          (int(case["id"]),))
        self.conn.execute("UPDATE requests SET kind = 'id_wall_reply' WHERE case_id = ? AND id = (SELECT MIN(id) FROM requests)",
                          (int(case["id"]),))
        self.assertEqual(followup._stands(self.conn, case, "id_request", ["BR-ABCDEFGH-01"]), "its id_wall letter was cancelled above")

    def test_q8_a_second_correction_does_not_say_cancelled_above_when_no_cancel_line_is_above(self):
        self._correct(self._handled(), "acknowledged")
        case = self._rows("SELECT * FROM cases")[0]
        self.conn.execute("UPDATE requests SET state = 'cancelled', kind = 'id_wall_reply' WHERE case_id = ? "
                          "AND id = (SELECT MIN(id) FROM requests)", (int(case["id"]),))  # the first correction cancelled it
        followup._open_task(self.conn, "more_info", case, "", {"paused_from": "2027-04-08", "note": "answer the broker"})
        now = util.utcnow_iso()  # FIX174: the pause the task answers is a response date that really stands paused
        self.conn.execute("INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, paused_from, status, created_at, updated_at) "
                          "VALUES (?, ?, 'extended_response', '2027-04-05', '2027-06-07', 'L03;E05', '2027-04-08', 'open', ?, ?)",
                          (int(case["id"]), int(self.request["id"]), now, now))
        later = followup._stands(self.conn, case, "id_request", [])  # the second correction cancels nothing: no cancel line
        self.assertNotIn("cancelled above", later)
        self.assertIn("the pause it took stays until its more_info task is answered", later)
        first = followup._stands(self.conn, case, "id_request", ["BR-ABCDEFGH-01"])  # this correction cancelled it: the line is above
        self.assertTrue(first.startswith("its id_wall letter was cancelled above; the pause it took stays"))

    def test_a_moved_reply_on_a_held_case_plans_no_readdress_letter(self):
        self._correct(self._handled(), "acknowledged")
        same =self._reply_fixture(
            "moved_same_domain_en",
            (b"From: Privacy Team <privacy@pt-people.example>",
             b"From: Privacy Team <noreply@pt-people.example>"),
            (b"dpo@pt-people.example", b"privacy@pt-people.example"))
        pk = self._ingest(same)
        self.assertEqual(self._rows("SELECT classification FROM messages WHERE id = ?", pk)[0][0], "moved")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._requests("readdress"), [])  # the new address is read; no letter goes to it by itself

    def test_one_task_per_case_a_second_correction_rewrites_its_note_and_names_the_class_now(self):
        pk = self._handled()
        self._correct(pk, "acknowledged")
        (task,) = self._hold_tasks()
        self.assertIn("acknowledged", self._note(task))
        other = self._handled("no_data")
        self._correct(pk, "refused")
        self._correct(other, "extension")
        (again,) = self._hold_tasks()
        self.assertEqual(again["id"], task["id"])
        note = self._note(again)
        self.assertIn(f"tasks done {task['id']} --outcome extension", note)
        self.assertNotIn("--outcome acknowledged", note)
        self.assertEqual(json.loads(again["payload_json"])["message_id"], other)

    def test_the_command_the_note_names_closes_the_task_and_the_case_stays_held(self):
        pk = self._handled("more_info_request")
        self._correct(pk, "acknowledged")
        (task,) = self._hold_tasks()
        self.assertIn(f"tasks done {task['id']} --outcome acknowledged", self._note(task))
        self.assertNotIn("answered_by_human", self._note(task))  # the old note's command would set the class back
        tasks.done(self.conn, int(task["id"]), outcome="acknowledged", today=util.today_local())
        self.assertEqual(self._hold_tasks(), [])
        self.assertEqual(self.conn.execute("SELECT classification FROM messages WHERE id = ?", (pk,)).fetchone()[0],
                         "acknowledged")
        self.assertIsNotNone(self._case_now()["held_at"])  # closing does not resume anything
        self._step("2027-06-01")
        self.assertEqual(self._requests("reminder"), [])
        self.assertEqual(self._hold_tasks("open"), [])  # and the close is not itself a correction

    def test_a_late_review_of_a_reply_that_still_waits_is_not_a_correction(self):
        pk = self._msg("unknown", needs_review=1)
        self._correct(pk, "acknowledged")
        self.assertIsNone(self._case_now()["held_at"])
        self.assertEqual(self._hold_tasks(), [])

    def test_setting_the_class_a_message_already_has_holds_nothing(self):
        pk = self._handled()
        self._correct(pk, "data_provided")
        self.assertIsNone(self._case_now()["held_at"])


class TestWrongLettersFix142(_FollowupBase):
    """FIX142 (R23, old faults): one reminder per response date for the letters of one parent chain (I26), and no silence
    letter while the date of the letter it answers is paused (I2)."""

    def _step(self, day):
        os.environ["BR_TODAY"] = day
        return followup.step(self._ctx())

    def _letter(self, kind, ref, receipt):
        from brokerrights import mailer
        letter = self._request(self.case, kind, ref, ACCESS_REF, receipt=receipt)
        self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?", (receipt + "T10:00:00Z", letter["id"]))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0],
                              _dt.date.fromisoformat(receipt))
        return self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]

    def _after_silence(self, readdress_receipt):
        """The access letter's own date is over; an erasure letter (date 05-19) and a readdress letter hang on it."""
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")
        readdress = self._letter("readdress", "BR-ABCDEFGH-03", readdress_receipt)
        return erasure, readdress

    def test_i26_the_erasure_letter_and_the_readdress_letter_of_one_date_are_each_reminded(self):
        # R27 (Q3, D2): the erasure letter is its own request, so its date and the access readdress's equal date get a reminder each
        erasure, readdress = self._after_silence("2027-04-19")
        self.assertEqual({r["due_date"] for r in self._rows("SELECT due_date FROM deadlines WHERE status = 'open'")},
                         {"2027-05-19"})
        self._step("2027-05-24")
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([erasure["ref"], readdress["ref"]]))
        self.assertEqual(sorted(r["status"] for r in self._rows(
            "SELECT status FROM deadlines WHERE kind = 'statutory_response' AND status != 'cancelled'")),
            ["missed", "missed"])
        followup.settle_response_rows(self.conn, _dt.date(2027, 5, 24))  # a reminded row is not opened again for a reminder
        covered = self._rows("SELECT status FROM deadlines WHERE request_id = ?", readdress["id"])[0]["status"]
        self.assertEqual(covered, "missed")
        self._step("2027-05-25")  # the next run plans nothing either
        self.assertEqual(len(self._requests("reminder")), 2)

    def test_i26_a_readdress_letter_with_its_own_later_date_is_reminded_on_its_own_date(self):
        erasure, readdress = self._after_silence("2027-05-02")  # its date is 06-02
        self._step("2027-05-24")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [erasure["ref"]])
        self._step("2027-06-05")
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [erasure["ref"], readdress["ref"]])

    def test_i26_a_letter_by_hand_is_its_own_chain_and_is_reminded_though_its_date_equals_the_access_date(self):
        dm = self._letter("objection_dm", "BR-ABCDEFGH-02", RECEIPT)  # sent on the access day: the same response date
        self.assertEqual({r["due_date"] for r in self._rows("SELECT due_date FROM deadlines WHERE status = 'open'")},
                         {"2027-04-05"})
        self._step("2027-04-20")
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), [ACCESS_REF, dm["ref"]])
        self._step("2027-04-21")  # the next run plans nothing either
        self.assertEqual(len(self._requests("reminder")), 2)

    def test_i2_a_paused_date_of_the_letter_holds_the_silence_letter_whichever_date_is_current(self):
        readdress = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-05")  # a later, running date: 05-05
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-03' WHERE id = ?", (self.deadline,))
        day = _dt.date(2027, 6, 14)  # far past both dates plus the grace
        self.assertEqual(followup.chain_current_response(self.conn, self.request)["request_id"], readdress["id"])
        verdict, reason = followup.silence_verdict(self.conn, self.request, day)
        self.assertEqual((verdict, reason), ("early", "the response date is paused"))
        # R44b: its own date runs, but it is a letter of the access chain whose date a pause changed, so under the owner's
        # ruling (R44: the whole chain) its silence waits for a person; before R44 this read "ok"
        self.assertEqual(followup.silence_verdict(self.conn, readdress, day), ("early", followup.AWAITS_CONFIRMATION))
        self.conn.execute("UPDATE deadlines SET paused_from = NULL WHERE id = ?", (self.deadline,))
        self.assertEqual(followup.silence_verdict(self.conn, self.request, day)[0], "ok")  # resumed: silence again

    def test_i2_the_send_gate_holds_a_silence_erasure_while_the_access_date_is_paused(self):
        from brokerrights import mailer
        self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-05")
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-03", "2027-06-14")
        self.conn.execute(
            "INSERT INTO incidents (subject_id, broker_id, case_id, kind, source, detail_json, opened_at) VALUES "
            "(?, 'd-pt-people-example', ?, 'silence', 'deadline', ?, ?)",
            (self.subject_id, self.case["id"], json.dumps({"request_ref": ACCESS_REF, "reason": "silence_access"}),
             util.utcnow_iso()))
        self.conn.execute("UPDATE deadlines SET paused_from = '2027-04-03' WHERE id = ?", (self.deadline,))
        gate = mailer.silence_gate(self.conn, erasure, _dt.date(2027, 6, 14))
        self.assertEqual(gate, ("held", "the response date is paused"))


class TestSilentCasesFix143(_FollowupBase):
    """FIX143 (R23, old faults): a case that waits on a held erasure draft, a second silence or a letter the person
    cancelled says so in its stage, so the task or the pack follows it up (I5, I16)."""

    def test_i5_a_data_reply_in_draft_mode_queues_the_erasure_stage_so_its_draft_task_follows_the_case_up(self):
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self._msg("data_provided", day="2027-04-02")
        followup.handle_messages(self._ctx())
        task, = self._tasks("erasure_draft")
        self.assertTrue(task["task_key"].startswith("erasure_draft:"))
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(self._case_now()["stage"], "erasure_queued")

    def _two_packs(self, *, second):
        """Escalated on the access silence (04-23); the erasure silence has its own ready pack when *second*."""
        authority = self.conn.execute("SELECT code FROM authorities ORDER BY code").fetchone()
        if authority is None:
            from brokerrights import authorities
            authorities.load(self.conn)
            authority = self.conn.execute("SELECT code FROM authorities ORDER BY code").fetchone()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        self.conn.execute(
            "INSERT INTO incidents (subject_id, broker_id, case_id, kind, source, detail_json, opened_at) VALUES "
            "(?, 'd-pt-people-example', ?, 'silence', 'deadline', ?, '2027-04-23T09:00:00Z')",
            (self.subject_id, self.case["id"], json.dumps({"request_ref": ACCESS_REF, "reason": "silence_access"})))
        for reason in ("silence_access",) + (("silence_erasure",) if second else ()):
            self.conn.execute(
                "INSERT INTO complaints (case_id, authority_code, reason, pack_dir, pack_sha256, status, created_at) "
                "VALUES (?, ?, ?, 'pack', 'x', 'ready', '2027-04-23T09:00:00Z')",
                (self.case["id"], authority["code"], reason))
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) VALUES "
            "('complaint_filing', ?, 'd-pt-people-example', 'silence_access', '{}', 'open', '2027-04-23T09:00:00Z')",
            (self.case["id"],))

    def test_i5_a_reply_that_withdraws_one_silence_pack_leaves_the_case_escalated_on_the_other(self):
        self._two_packs(second=True)
        followup._withdraw_silence_pack(self.conn, self._case_now(), self.request, "2027-04-12T10:00:00Z")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_erasure"))
        self.assertEqual([r["reason"] for r in self._rows("SELECT reason FROM complaints WHERE status = 'ready'")],
                         ["silence_erasure"])
        self.assertEqual(self._tasks("complaint_filing"), [])

    def test_i5_a_reply_that_withdraws_the_only_silence_pack_still_moves_the_case_back(self):
        self._two_packs(second=False)
        followup._withdraw_silence_pack(self.conn, self._case_now(), self.request, "2027-04-12T10:00:00Z")
        self.assertEqual(self._case_now()["stage"], "access_sent")

    def _erasure_queued(self, *, letter_state=None, draft=False):
        self.conn.execute("UPDATE cases SET stage = 'erasure_queued' WHERE id = ?", (self.case["id"],))
        if letter_state:
            letter = self._request(self.case, "erasure_objection", "BR-ABCDEFGH-02", ACCESS_REF)
            self.conn.execute("UPDATE requests SET state = ? WHERE id = ?", (letter_state, letter["id"]))
        if draft:
            self.conn.execute(
                "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) VALUES "
                "('erasure_draft', ?, 'd-pt-people-example', ?, '{}', 'open', '2027-04-23T09:00:00Z')",
                (self.case["id"], f"erasure_draft:{ACCESS_REF}"))
        with helpers.human_gate_passes(), contextlib.redirect_stdout(io.StringIO()),                 contextlib.redirect_stderr(io.StringIO()):
            self.addCleanup(cli._close_logging)
            return cli.main(["cases", "cancel-pending", "BR-ABCDEFGH"])

    def test_i16_cancelling_the_queued_erasure_letter_does_not_leave_a_stage_that_claims_it(self):
        self.assertEqual(self._erasure_queued(letter_state="planned"), 0)
        case = self._case_now()
        self.assertEqual(case["stage"], "access_sent")
        self.assertEqual(self._rows("SELECT state FROM requests WHERE kind = 'erasure_objection'")[0]["state"], "cancelled")

    def test_i16_cancelling_leaves_the_stage_while_a_draft_task_or_a_sent_letter_stands_behind_it(self):
        self.assertEqual(self._erasure_queued(draft=True), 0)
        self.assertEqual(self._case_now()["stage"], "erasure_queued")

    def test_i16_cancelling_with_a_sent_erasure_letter_leaves_the_stage_alone(self):
        self.assertEqual(self._erasure_queued(letter_state="sent"), 0)
        self.assertEqual(self._case_now()["stage"], "erasure_queued")


class TestOldFaultsFix149(_FollowupBase):
    """FIX149 (R24): one reminder for the one current date of a parent chain even when two letters' dates differ by two days
    (I26, seed 22845), and a hard bounce never leaves a case with a missed date and nothing to do (I28, seed 22705)."""

    def _step(self, day):
        os.environ["BR_TODAY"] = day
        return followup.step(self._ctx())

    def _letter(self, kind, ref, receipt, parent=ACCESS_REF):
        from brokerrights import mailer
        letter = self._request(self.case, kind, ref, parent, receipt=receipt)
        self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?", (receipt + "T10:00:00Z", letter["id"]))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0],
                              _dt.date.fromisoformat(receipt))
        return self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]

    def test_i26_two_letters_of_dates_two_days_apart_get_one_reminder_on_the_newest_date(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-19")  # date 05-19 (ONE request: two readdress letters, R26)
        readdress = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21", erasure["ref"])  # date 05-21, a reply moved the request
        self._step("2027-05-26")  # both are past the grace on this one run
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [readdress["ref"]])
        self.assertEqual(sorted(r["status"] for r in self._rows(
            "SELECT status FROM deadlines WHERE kind = 'statutory_response' AND status != 'cancelled'")),
            ["missed", "missed"])
        self._step("2027-05-27")  # the older row is not opened again for a reminder it never gets
        self.assertEqual(len(self._requests("reminder")), 1)
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE request_id = ?", erasure["id"])[0]["status"], "missed")

    def test_i26_settling_the_rows_does_not_open_the_older_date_again_while_a_later_date_of_the_chain_is_due(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-19")
        self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21", erasure["ref"])
        self._step("2027-05-26")  # both dates are missed; the reminder is planned for the newer one
        self.conn.execute("UPDATE requests SET state = 'cancelled', state_reason = 'send gate: test' WHERE kind = 'reminder'")
        followup.settle_response_rows(self.conn, _dt.date(2027, 5, 27))  # no live reminder covers the chain now
        self.assertEqual(self._rows("SELECT status FROM deadlines WHERE request_id = ?", erasure["id"])[0]["status"], "missed")

    def test_d2_the_erasure_letter_and_a_readdress_two_days_later_are_two_requests_each_reminded_on_its_own_date(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")  # date 05-19
        readdress = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21")  # date 05-21
        self._step("2027-05-26")  # both are past the grace on this one run: one reminder each, never one for ONE date twice
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([erasure["ref"], readdress["ref"]]))
        self._step("2027-05-27")
        self.assertEqual(len(self._requests("reminder")), 2)

    def test_d2_a_readdress_date_is_not_held_back_by_a_later_erasure_date_of_the_same_chain(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        readdress = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-19")  # date 05-19
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-03", "2027-04-21")  # date 05-21
        self._step("2027-05-26")
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([readdress["ref"], erasure["ref"]]))

    def test_i26_a_later_date_still_inside_its_grace_does_not_hold_the_older_date_back(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")  # date 05-19, grace to 05-21
        self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21")  # date 05-21, grace to 05-23
        self._step("2027-05-22")  # the older date is past its grace, the newer one is not: the older is reminded on its own date
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [erasure["ref"]])

    def test_i26_a_letter_by_hand_is_its_own_chain_so_its_later_date_does_not_hold_the_older_date_back(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")
        by_hand = self._letter("objection_dm", "BR-ABCDEFGH-03", "2027-04-21")  # a letter by hand: its own chain
        self._step("2027-05-26")
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([erasure["ref"], by_hand["ref"]]))

    def test_n1_a_date_weeks_later_does_not_take_the_erasure_letters_own_reminder_whatever_the_run_spacing(self):
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")  # date 05-19
        self._letter("readdress", "BR-ABCDEFGH-03", "2027-06-20")  # date 07-20, a review moved the access date weeks later
        self._step("2027-07-30")  # one run after a gap: both dates are past the grace
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([erasure["ref"], "BR-ABCDEFGH-03"]))

    def _missed_with_the_reminder(self, state, reason=None):
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        reminder = self._request(self.case, "reminder", "BR-ABCDEFGH-02", ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = ?, state_reason = ? WHERE id = ?", (state, reason, reminder["id"]))
        self._contact("privacy@pt-people.example", "privacy_email")  # another address: the bounce does not mark needs_address

    def test_i28_a_hard_bounce_after_the_person_cancelled_the_only_reminder_opens_a_task(self):
        self._missed_with_the_reminder("cancelled", "cancelled by a person (cases cancel-pending)")
        inbound.apply_bounce(self.conn, self.request, hard=True, source="test")
        tasks_open = self._tasks("new_address")
        self.assertEqual([t["case_id"] for t in tasks_open], [self.case["id"]])
        self.assertEqual(json.loads(tasks_open[0]["payload_json"])["request_ref"], ACCESS_REF)
        self.assertEqual(self._case_now()["stage"], "access_sent")  # another address exists: not needs_address
        followup.task_if_stalled_after_bounce(self.conn, self.request)  # asking again opens no second task
        self.assertEqual(len(self._tasks("new_address")), 1)
        tasks.done(self.conn, tasks_open[0]["id"], outcome="readdress")  # the way out: the letter to the other address
        self.assertEqual([r["state"] for r in self._requests("readdress")], ["planned"])

    def test_i28_no_task_while_a_reminder_is_on_its_way_or_a_date_is_open_or_the_case_is_held(self):
        self._missed_with_the_reminder("planned")
        inbound.apply_bounce(self.conn, self.request, hard=True, source="test")
        self.assertEqual(self._tasks("new_address"), [])  # the planned reminder follows the case up
        self.conn.execute("UPDATE requests SET state = 'cancelled' WHERE kind = 'reminder'")
        self.conn.execute("UPDATE deadlines SET status = 'open' WHERE id = ?", (self.deadline,))
        inbound.apply_bounce(self.conn, self.request, hard=True, source="test")
        self.assertEqual(self._tasks("new_address"), [])  # the date is still open: it will be missed and reminded
        self.conn.execute("UPDATE deadlines SET status = 'missed' WHERE id = ?", (self.deadline,))
        self.conn.execute("UPDATE cases SET held_at = '2027-04-09T09:00:00Z' WHERE id = ?", (self.case["id"],))
        inbound.apply_bounce(self.conn, self.request, hard=True, source="test")
        self.assertEqual(self._tasks("new_address"), [])  # a held case is the person's own: nothing opens by itself


if __name__ == "__main__":
    unittest.main()
