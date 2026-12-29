"""R44 (the owner's ruling): a response date that a pause or a web form changed waits for a person.

Once a pause or a web form has changed a request's date, the program shows the date and opens a ``confirm_date`` task;
no reminder, no erasure letter on silence and no "no reply" complaint pack goes until a person confirms (``tasks done
ID --outcome confirmed``) or corrects it (``--outcome corrected --date YYYY-MM-DD``).  Ordinary silence stays automatic.

Every test here runs WITHOUT the stand-in person of test_wp13 (``CONFIRMS_SHOWN_DATES = False``).  Dates are invented:
receipt 2027-03-05, first response date 2027-04-05 (a Monday), a grace of two days.  Each test that is RED on 41fd323
says how, by an assertion (on 41fd323 there is no confirm_date task kind, no gate and no ``--date``).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import os
from unittest import mock

from brokerrights import authorities, cli, complaints, db, followup, health, mailer, tasks, util
from brokerrights.errors import UsageError
from tests import helpers
from tests.test_wp13_followup import ACCESS_REF, _FollowupBase

CASE_REF = "BR-ABCDEFGH"
NOTE = followup.AWAITS_CONFIRMATION


class _GateBase(_FollowupBase):
    """The home of test_wp13 with no stand-in person: only these tests confirm, by ``tasks.done``."""

    CONFIRMS_SHOWN_DATES = False

    # -- the clock and the run ----------------------------------------------
    def _today(self, day):
        os.environ["BR_TODAY"] = day
        return util.today_local()

    def _step(self, day):
        self._today(day)
        return followup.step(self._ctx())

    # -- the date history -----------------------------------------------------
    def _row(self, kind, start, due, status="open", paused_from=None, paused_days=0, request=None):
        now = util.utcnow_iso()
        request = request or self.request
        return int(self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, paused_from, "
            "paused_days, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'L03;E03', ?, ?, ?, ?, ?)",
            (self.case["id"], request["id"], kind, start, due, status, paused_from, paused_days, now, now)).lastrowid)

    def _set(self, row_id, **cols):
        sets = ", ".join(f"{name} = ?" for name in cols)
        self.conn.execute(f"UPDATE deadlines SET {sets} WHERE id = ?", (*cols.values(), row_id))

    def _get(self, row_id):
        return self._rows("SELECT * FROM deadlines WHERE id = ?", row_id)[0]

    def _letter(self, kind, ref, parent, state="sent", receipt="2027-04-12"):
        request = self._request(self.case, kind, ref, parent, receipt=receipt)
        if state != "sent":
            self.conn.execute("UPDATE requests SET state = ?, sent_at = NULL WHERE id = ?", (state, request["id"]))
        return self.conn.execute("SELECT * FROM requests WHERE id = ?", (request["id"],)).fetchone()

    def _window(self, reminder, start, due, status="open"):
        now = util.utcnow_iso()
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, created_at, "
            "updated_at) VALUES (?, ?, 'reminder_window', ?, ?, 'D13', ?, ?, ?)",
            (reminder["case_id"], reminder["id"], start, due, status, now, now))

    def _silence_incident(self):
        self.conn.execute(
            "INSERT INTO incidents (subject_id, broker_id, case_id, kind, source, detail_json, opened_at) VALUES "
            "(?, 'd-pt-people-example', ?, 'silence', 'deadline', ?, ?)",
            (self.subject_id, self.case["id"], json.dumps({"request_ref": ACCESS_REF, "reason": "silence_access"}),
             util.utcnow_iso()))

    # -- what went --------------------------------------------------------------
    def _silence_letters(self):
        """The reminders and erasure letters that are not cancelled, as (kind, state)."""
        return [tuple(row) for row in self._rows(
            "SELECT kind, state FROM requests WHERE kind IN ('reminder', 'erasure_objection') AND state != 'cancelled' "
            "ORDER BY id")]

    def _confirm_tasks(self, status="open"):
        return self._tasks("confirm_date", status)

    def _the_task(self):
        found = self._confirm_tasks()
        self.assertEqual(len(found), 1, [dict(row) for row in found])
        return found[0]

    def _done(self, task, day, outcome="confirmed", date=None):
        today = self._today(day)
        return tasks.done(self.conn, int(task["id"]), outcome=outcome,
                          date=None if date is None else _dt.date.fromisoformat(date), today=today)

    def _health(self, day):
        found = []
        health._work(self.conn, _dt.date.fromisoformat(day), found)
        return {item["code"]: item for item in found}

    def _run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        self.addCleanup(cli._close_logging)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    # -- the three known early dates (the owner's list; their arithmetic is NOT fixed) ------------------------
    def _fault_1(self):
        """An older-version home: a second web form over the first.  The first date (due 04-05) was replaced by a form
        of 04-07 (due 05-07, paused 7 days to 05-14), which a second form of 04-20 replaced (due 05-20).  The program
        shows 05-20; for the test the person works out 05-31 (invented)."""
        self._set(self.deadline, status="cancelled")
        self._row("statutory_response", "2027-04-07", "2027-05-14", status="cancelled", paused_days=7)
        return self._row("statutory_response", "2027-04-20", "2027-05-20")

    def _fault_2(self):
        """An extension after a form loses the days paused before the form: the first date was paused 5 days before the
        form of 04-07; the extension notice after the form opened an extended date (07-07) without those 5 days.  The
        program shows 07-07; the right date is 07-12."""
        self._set(self.deadline, status="cancelled", paused_days=5)
        self._row("statutory_response", "2027-04-07", "2027-05-07", status="cancelled")
        return self._row("extended_response", "2027-04-07", "2027-07-07")

    def _fault_3(self):
        """An extension notice during a pause rejected as late: the date paused 23 days is due 04-28, and the notice the
        broker sent within the first month was rejected, so no extended date is shown.  The right date is 06-28."""
        self._set(self.deadline, paused_days=23, due_date="2027-04-28")
        return self.deadline


class Round44KnownWrongDates(_GateBase):
    """End-to-end replays of the three known early dates: nothing goes before confirmation; after the right date is
    entered, the right letter goes once."""

    def test_a_fault_1_second_form_over_the_first(self):
        current = self._fault_1()
        self._step("2027-05-25")  # 05-20 plus the grace has passed: before R44 the reminder was planned here
        self.assertEqual(self._silence_letters(), [])  # RED on 41fd323: [('reminder', 'planned')]
        self.assertEqual(self._get(current)["status"], "open")  # an unconfirmed date is never written missed
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 5, 25)), ("early", NOTE))
        task = self._the_task()
        payload = json.loads(task["payload_json"])
        self.assertEqual((payload["shown_date"], payload["form_days"]), ("2027-05-20", ["2027-04-07", "2027-04-20"]))
        self.assertEqual(payload["request_ref"], ACCESS_REF)
        self.assertIn("MAY BE WRONG", payload["date_note"])
        self.assertIn(f"tasks done {task['id']} --outcome corrected --date YYYY-MM-DD", payload["date_note"])
        effect = self._done(task, "2027-05-25", "corrected", "2027-05-31")["effect"]
        self.assertEqual((effect["decision"], effect["date"], effect["computed"]),
                         (followup.DATE_CONFIRMED, "2027-05-31", "2027-05-20"))
        self.assertEqual(self._get(current)["due_date"], "2027-05-31")
        self._step("2027-06-02")  # 05-31 + 2: not after it
        self.assertEqual(self._silence_letters(), [])
        self._step("2027-06-03")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self._step("2027-06-03")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])  # once
        self.assertEqual(self._confirm_tasks(), [])

    def test_b_fault_2_extension_after_a_form(self):
        current = self._fault_2()
        self._step("2027-07-10")  # 07-07 plus the grace has passed
        self.assertEqual(self._silence_letters(), [])  # RED on 41fd323: the reminder is planned on the shown date
        self._done(self._the_task(), "2027-07-10", "corrected", "2027-07-12")
        self.assertEqual(self._get(current)["due_date"], "2027-07-12")
        self._step("2027-07-14")
        self.assertEqual(self._silence_letters(), [])
        self._step("2027-07-15")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])

    def test_c_fault_3_extension_rejected_during_a_pause(self):
        self._fault_3()
        self._step("2027-05-01")  # 04-28 plus the grace has passed
        self.assertEqual(self._silence_letters(), [])  # RED on 41fd323: the reminder is planned
        self.assertEqual(self._get(self.deadline)["status"], "open")
        payload = json.loads(self._the_task()["payload_json"])
        self.assertEqual((payload["shown_date"], payload["paused_days"]), ("2027-04-28", 23))
        self._done(self._the_task(), "2027-05-01", "corrected", "2027-06-28")
        self._step("2027-06-30")
        self.assertEqual(self._silence_letters(), [])
        self._step("2027-07-01")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self._step("2027-07-02")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])

    def test_d_confirming_the_shown_date_lets_the_reminder_go_once(self):
        self._fault_3()
        self._step("2027-05-01")
        self._done(self._the_task(), "2027-05-01", "confirmed")
        self.assertEqual(self._get(self.deadline)["due_date"], "2027-04-28")
        self._step("2027-05-01")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self._step("2027-05-02")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])

    def test_e_a_form_alone_without_any_pause_waits(self):
        # The second statutory row of one request is the form's trace (no pause, no state_reason)
        self._set(self.deadline, status="cancelled")
        self._row("statutory_response", "2027-04-07", "2027-05-07")
        self._step("2027-05-12")
        self.assertEqual(self._silence_letters(), [])
        self.assertEqual(len(self._confirm_tasks()), 1)


class Round44UpgradedHomes(_GateBase):
    """Homes an older version left with letters planned, drafted or sent on a changed date: held, never cancelled."""

    def _paused_once(self, status="missed"):
        # an ID demand paused the first date 4 days (due 04-09); the older version wrote it missed
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status=status)

    def test_a_a_planned_reminder_is_held_not_cancelled(self):
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, state="planned")
        self._step("2027-04-14")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])  # not cancelled
        self.assertEqual(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 14)), ("held", NOTE))
        self._done(self._the_task(), "2027-04-14", "confirmed")
        reminder = self.conn.execute("SELECT * FROM requests WHERE id = ?", (reminder["id"],)).fetchone()
        self.assertIsNone(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 14)))  # now it may go
        self._step("2027-04-15")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])  # still one

    def test_b_a_drafted_reminder_is_held_then_planned_again_after_a_later_date(self):
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, state="drafted")
        self._step("2027-04-14")
        self.assertEqual(mailer.silence_gate(self.conn, reminder, _dt.date(2027, 4, 14)), ("held", NOTE))
        effect = self._done(self._the_task(), "2027-04-14", "corrected", "2027-04-20")["effect"]
        self.assertEqual((effect["reopened"], effect["reminders_cancelled"]), (True, 1))
        self.assertEqual(self._get(self.deadline)["status"], "open")
        self._step("2027-04-22")
        self.assertEqual(self._silence_letters(), [])
        self._step("2027-04-23")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])

    def test_c_a_sent_reminder_still_holds_the_erasure_letter_and_the_pack(self):
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26")
        self._step("2027-04-28")  # the window ran out: before R44 the erasure letter was planned here
        self.assertEqual(self._silence_letters(), [("reminder", "sent")])  # RED on 41fd323: an erasure letter
        self.assertNotEqual(self._case_now()["stage"], "escalation_ready")
        self.assertEqual(len(self._confirm_tasks()), 1)
        self._step("2027-04-29")
        self.assertEqual(self._silence_letters(), [("reminder", "sent")])

    def test_d_a_queued_erasure_letter_is_held_not_cancelled(self):
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._silence_incident()
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, state="planned")
        self.conn.execute("UPDATE cases SET stage = 'erasure_queued' WHERE id = ?", (self.case["id"],))
        self._step("2027-04-28")
        self.assertEqual(mailer.silence_gate(self.conn, erasure, _dt.date(2027, 4, 28)), ("held", NOTE))
        self._step("2027-04-29")
        self.assertIn(("erasure_objection", "planned"), self._silence_letters())

    def test_e_a_sent_reminder_before_a_form_date_gets_no_window(self):
        # a reminder sent 04-06 for the first date; a form of 04-07 opened 05-07, which the older version wrote missed
        self._set(self.deadline, status="cancelled")
        self._row("statutory_response", "2027-04-07", "2027-05-07", status="missed")
        self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-06")
        self._step("2027-05-12")
        self.assertEqual(self._rows("SELECT 1 FROM deadlines WHERE kind = 'reminder_window'"), [])

    def test_f_a_held_reminder_marker_waits_and_stays(self):
        self._paused_once()
        key = followup._HELD_REMINDER_PREFIX + str(self.deadline)
        db.meta_set(self.conn, key, "1")
        self._step("2027-04-14")
        self.assertEqual(self._silence_letters(), [])
        self.assertEqual(db.meta_get(self.conn, key), "1")

    def test_g_the_silence_pack_waits(self):
        self._paused_once()
        self._silence_incident()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        self._today("2027-04-28")
        authorities.load(self.conn)
        self.assertTrue(followup.silence_pack_awaits(self.conn, self._case_now()))
        self.assertFalse(complaints.pack_owed(self.conn, self.case["id"]))
        with mock.patch.object(complaints, "build_pack") as build:  # R44b: no build is even tried
            result = complaints.build_ready(self._ctx())
        self.assertEqual(build.call_count, 0)
        self.assertEqual((result.get("awaiting_confirmation"), result["built"]), (1, 0))
        self.assertEqual(self._rows("SELECT 1 FROM complaints"), [])
        self._step("2027-04-28")
        self._done(self._the_task(), "2027-04-28", "confirmed")
        self.assertFalse(followup.silence_pack_awaits(self.conn, self._case_now()))
        self.assertTrue(complaints.pack_owed(self.conn, self.case["id"]))  # the fixture can owe a pack

    def test_h_the_window_held_for_confirmation_does_not_follow_but_the_wait_does(self):
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26")
        self._today("2027-04-28")
        window = self._rows("SELECT * FROM deadlines WHERE kind = 'reminder_window'")[0]
        self.assertFalse(tasks._window_follows(self.conn, self._case_now(), window, _dt.date(2027, 4, 28)))
        self.assertTrue(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))  # point (d)
        self.assertEqual(tasks._HELD_FOR_CONFIRMATION, followup.AWAITS_CONFIRMATION)

    def test_i_release_of_an_old_erasure_draft_is_refused_while_the_date_waits(self):
        self._paused_once()
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) VALUES "
            "('erasure_draft', ?, 'd-pt-people-example', ?, ?, 'open', ?)",
            (self.case["id"], "erasure_draft:" + CASE_REF, json.dumps({"request_ref": ACCESS_REF, "draft_path": ""}),
             util.utcnow_iso()))
        self._today("2027-04-28")
        with helpers.human_gate_passes():
            code, text = self._run_cli("cases", "release-erasure", CASE_REF)
        self.assertEqual(code, 2)
        self.assertIn("waits for your confirmation", text)
        self.assertEqual(self._requests("erasure_objection"), [])


class Round44Confirmation(_GateBase):
    """The confirmation: bound to the date history, person-only, recreated when still needed, idempotent runs."""

    def _asked(self, day="2027-04-25"):
        self._fault_3()
        self._step(day)
        return self._the_task()

    def test_a_a_later_pause_voids_the_confirmation(self):
        task = self._asked()
        old = self._done(task, "2027-04-25", "confirmed")["effect"]["fingerprint"]
        self.assertTrue(followup.date_confirmed(self.conn, self.request))
        self._msg("more_info_request", day="2027-04-26")
        self._step("2027-04-26")
        self.assertFalse(followup.date_confirmed(self.conn, self.request))
        self.assertEqual(self._confirm_tasks(), [])  # paused now: not asked until it restarts
        self._today("2027-05-03")
        more = self._tasks("more_info")[0]
        tasks.done(self.conn, int(more["id"]), outcome="answered_by_human", today=util.today_local())
        self._step("2027-05-03")
        new = json.loads(self._the_task()["payload_json"])
        self.assertNotEqual(new["fingerprint"], old)

    def test_b_a_later_form_voids_the_confirmation(self):
        self._done(self._asked(), "2027-04-25", "confirmed")
        self._set(self.deadline, status="cancelled")
        self._row("statutory_response", "2027-04-27", "2027-05-27")
        self.assertFalse(followup.date_confirmed(self.conn, self.request))
        self._step("2027-04-27")
        self.assertEqual(json.loads(self._the_task()["payload_json"])["shown_date"], "2027-05-27")

    def test_c_a_later_extension_voids_the_confirmation(self):
        self._done(self._asked(), "2027-04-25", "confirmed")
        self._set(self.deadline, status="cancelled")
        self._row("extended_response", "2027-03-05", "2027-07-05")
        self.assertFalse(followup.date_confirmed(self.conn, self.request))

    def test_d_a_changed_date_voids_it_an_ordinary_missed_does_not(self):
        self._done(self._asked(), "2027-04-25", "confirmed")
        self._set(self.deadline, status="missed")
        self.assertTrue(followup.date_confirmed(self.conn, self.request))
        self._set(self.deadline, due_date="2027-04-29")
        self.assertFalse(followup.date_confirmed(self.conn, self.request))

    def test_e_a_stale_open_task_is_voided_and_a_new_one_opened(self):
        task = self._asked()
        self._set(self.deadline, due_date="2027-04-30")
        self._step("2027-04-26")
        closed = self._rows("SELECT * FROM human_tasks WHERE id = ?", task["id"])[0]
        # R44c: read the status first, so a stale task left open (mutant R44M) fails here by an assertion; before, it
        # reached json.loads(None) and only raised (the mutant counted as errored, not killed)
        self.assertEqual(closed["status"], "done")
        self.assertIsNotNone(closed["decision_json"])
        self.assertEqual(json.loads(closed["decision_json"])["effect"]["decision"], "voided")
        self.assertEqual(json.loads(self._the_task()["payload_json"])["shown_date"], "2027-04-30")

    def test_f_confirming_a_stale_task_is_refused(self):
        task = self._asked()
        self._row("statutory_response", "2027-04-26", "2027-05-26")
        with self.assertRaises(UsageError) as caught:
            self._done(task, "2027-04-26", "confirmed")
        self.assertIn("changed since this task was opened", str(caught.exception))
        self.assertFalse(followup.date_confirmed(self.conn, self.request))

    def test_g_confirming_while_the_date_is_paused_is_refused(self):
        task = self._asked()
        self._set(self.deadline, paused_from="2027-04-26")
        with self.assertRaises(UsageError) as caught:
            self._done(task, "2027-04-26", "confirmed")
        self.assertIn("cannot be confirmed now", str(caught.exception))

    def test_h_corrected_needs_a_date_and_confirmed_keeps_the_shown_one(self):
        task = self._asked()
        with self.assertRaises(UsageError):
            self._done(task, "2027-04-25", "corrected")
        with self.assertRaises(UsageError):
            self._done(task, "2027-04-25", "confirmed", "2027-05-02")
        with self.assertRaises(UsageError):
            self._done(task, "2027-04-25", "corrected", "2027-03-01")  # before the first day
        self.assertEqual(len(self._confirm_tasks()), 1)

    def test_i_dismissal_confirms_nothing_health_names_it_and_the_next_run_asks_again(self):
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._step("2027-04-28")
        task = self._the_task()
        tasks.dismiss(self.conn, int(task["id"]), "not now")
        self.assertFalse(followup.date_confirmed(self.conn, self.request))
        self.assertEqual(followup.silence_verdict(self.conn, self.request, _dt.date(2027, 4, 28)), ("early", NOTE))
        found = self._health("2027-04-28")
        self.assertIn("H025", found)
        self.assertIn(f"{CASE_REF} ({ACCESS_REF})", found["H025"]["message"])
        self.assertIn("--outcome corrected --date YYYY-MM-DD", found["H025"]["fix"])
        self.assertNotIn("H023", found)  # the wait is named by H025, not called a stuck case
        self.assertEqual([entry["state"] for entry in followup.confirmation_view(self.conn, self.case["id"])],
                         [followup._CONFIRM_STATES["waiting"]])
        self._step("2027-04-29")
        self.assertNotEqual(int(self._the_task()["id"]), int(task["id"]))
        self.assertNotIn("H025", self._health("2027-04-29"))

    def test_j_two_runs_in_a_row_change_nothing(self):
        self._fault_1()
        self._step("2027-05-25")
        first = self._the_task()
        rows = [tuple(row) for row in self._rows("SELECT * FROM deadlines ORDER BY id")]
        self._step("2027-05-25")
        second = self._the_task()
        self.assertEqual((second["id"], second["payload_json"]), (first["id"], first["payload_json"]))
        self.assertEqual([tuple(row) for row in self._rows("SELECT * FROM deadlines ORDER BY id")], rows)
        self.assertEqual(self._silence_letters(), [])

    def test_k_the_agent_and_a_non_tty_cannot_confirm(self):
        task = self._asked()
        os.environ["BR_AGENT"] = "1"
        self.addCleanup(os.environ.pop, "BR_AGENT", None)
        code, _text = self._run_cli("tasks", "done", str(task["id"]), "--outcome", "confirmed")
        self.assertEqual(code, 30)
        code, _text = self._run_cli("tasks", "done", str(task["id"]), "--outcome", "corrected", "--date", "2027-05-02")
        self.assertEqual(code, 30)
        os.environ.pop("BR_AGENT")
        code, _text = self._run_cli("tasks", "done", str(task["id"]), "--outcome", "confirmed")  # no TTY, no word
        self.assertEqual(code, 30)
        self.assertEqual(len(self._confirm_tasks()), 1)
        self.assertFalse(followup.date_confirmed(self.conn, self.request))
        self.assertIn("tasks done", agentview_human_only())

    def test_l_the_date_option_is_refused_for_other_task_kinds(self):
        self._msg("more_info_request", day="2027-04-02")
        self._step("2027-04-02")
        more = self._tasks("more_info")[0]
        with self.assertRaises(UsageError):
            tasks.done(self.conn, int(more["id"]), outcome="answered_by_human", date=_dt.date(2027, 5, 1),
                       today=self._today("2027-04-03"))

    def test_m_a_repair_pass_leaves_a_confirmed_date_alone(self):
        # The first date (due 05-28) was replaced by a form of 04-07 (a month: 05-07): the R43 repair keeps 05-28.  The
        # person corrects it to 05-10; the repair must not move it back
        self._set(self.deadline, status="cancelled", due_date="2027-05-28")
        form = self._row("statutory_response", "2027-04-07", "2027-05-07")
        self._step("2027-05-01")
        self.assertEqual(self._get(form)["due_date"], "2027-05-28")
        self._done(self._the_task(), "2027-05-01", "corrected", "2027-05-10")
        self._step("2027-05-02")
        self.assertEqual(self._get(form)["due_date"], "2027-05-10")
        self.assertTrue(followup.date_confirmed(self.conn, self.request))
        self.assertEqual(self._confirm_tasks(), [])

    def test_n_no_task_when_silence_no_longer_matters_and_the_program_closes_it(self):
        task = self._asked()
        self.conn.execute("UPDATE deadlines SET status = 'met' WHERE id = ?", (self.deadline,))
        self._msg("data_provided", day="2027-04-26")
        self._step("2027-04-26")
        closed = self._rows("SELECT * FROM human_tasks WHERE id = ?", task["id"])[0]
        self.assertEqual(closed["status"], "done")
        self.assertEqual(json.loads(closed["decision_json"])["effect"]["decision"], "not_needed")
        self.assertEqual(self._confirm_tasks(), [])

    def test_o_cases_show_names_the_state(self):
        task = self._asked()
        view = followup.confirmation_view(self.conn, self.case["id"])
        self.assertEqual(len(view), 1)
        self.assertEqual((view[0]["request_ref"], view[0]["shown_date"], view[0]["task_id"]),
                         (ACCESS_REF, "2027-04-28", int(task["id"])))
        self._done(task, "2027-04-25", "corrected", "2027-06-28")
        view = followup.confirmation_view(self.conn, self.case["id"])
        self.assertEqual((view[0]["state"], view[0]["confirmed_date"]),
                         (followup._CONFIRM_STATES["confirmed"], "2027-06-28"))


class Round44StaysAutomatic(_GateBase):
    """The guard: a case with no pause and no form stays fully automatic (green on 41fd323 too)."""

    def test_a_ordinary_silence_plans_the_reminder_with_no_task(self):
        self.assertFalse(followup.date_changed(self.conn, self.request))
        self._step("2027-04-08")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self.assertEqual(self._rows("SELECT 1 FROM human_tasks WHERE kind = 'confirm_date'"), [])
        self.assertEqual(followup.awaiting_confirmation(self.conn, self.request), [])
        self.assertEqual(followup.confirmation_view(self.conn, self.case["id"]), [])

    def test_b_an_extension_notice_alone_changes_nothing(self):
        self._set(self.deadline, status="cancelled")
        self._row("extended_response", "2027-03-05", "2027-06-07")
        self.assertFalse(followup.date_changed(self.conn, self.request))


class Round44bFixes(_GateBase):
    """R44b: the fix round after the R44 gate.  Same ruling, same invented dates.  Each test that is RED on R44 (this
    patch's parent) says how, by an assertion; a test that would only raise on R44 turns the error into ``self.fail``."""

    def _paused_once(self, status="missed"):
        # an ID demand paused the first date 4 days (due 04-09); the older version wrote it missed
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status=status)

    def _more_info_task(self, message_id, stamp):
        payload = {"message_id": message_id, "excerpt": "invented", "paused_from": stamp}
        return int(self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) VALUES "
            "('more_info', ?, 'd-pt-people-example', '', ?, 'open', ?)",
            (self.case["id"], json.dumps(payload), util.utcnow_iso())).lastrowid)

    # -- (1) the send gate walks the whole readdress chain -------------------------------------------------------------
    def test_a_a_readdress_of_a_readdress_of_a_reminder_is_handed_to_the_person(self):
        # RED on R44: the gate followed a readdress letter only when its own parent is a reminder, so the second "we
        # moved" re-send of the reminder went on the unconfirmed date (gate None).  R45 (rule 1) changed this test: R44b
        # held both; now the program never re-sends a reminder to a new address by itself, at any depth
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        first = self._letter("readdress", "BR-ABCDEFGH-10", reminder["ref"], receipt="2027-04-13")
        second = self._letter("readdress", "BR-ABCDEFGH-11", first["ref"], state="planned")
        day = _dt.date(2027, 4, 14)
        self.assertEqual(mailer.silence_gate(self.conn, first, day), ("cancelled", followup.READDRESS_BY_HAND))
        self.assertEqual(mailer.silence_gate(self.conn, second, day), ("cancelled", followup.READDRESS_BY_HAND))

    def test_b_a_readdress_of_the_erasure_letter_is_handed_to_the_person(self):
        # RED on R44: a readdress of the erasure letter on silence was "not silence-kind" and went freely (gate None).
        # R45 (rule 1) changed this test: R44b held it until the person confirmed the date, then let it go; now the run
        # cancels it and opens the new_address task that hands it to the person, before and after the confirmation
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._silence_incident()
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, receipt="2027-04-27")
        readdress = self._letter("readdress", "BR-ABCDEFGH-11", erasure["ref"], state="planned")
        day = _dt.date(2027, 4, 28)
        self.assertEqual(mailer.silence_gate(self.conn, erasure, day), ("held", NOTE))
        self.assertEqual(mailer.silence_gate(self.conn, readdress, day), ("cancelled", followup.READDRESS_BY_HAND))
        self._step("2027-04-28")
        self.assertEqual(followup.hand_over_silence_readdresses(self.conn), 1)  # what a real run's followup step does
        row = self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0]
        self.assertEqual((row["state"], row["state_reason"]), ("cancelled", followup.READDRESS_BY_HAND))
        self._done(self._the_task(), "2027-04-28", "confirmed")
        self._step("2027-04-29")
        self.assertEqual(followup.hand_over_silence_readdresses(self.conn), 0)
        self.assertEqual([r["state"] for r in self._requests("readdress")], ["cancelled"])  # never planned again
        (task,) = self._tasks("new_address")
        self.assertEqual(task["task_key"], erasure["ref"])

    # -- (2) a scope pause never releases the pack ---------------------------------------------------------------------
    def test_c_a_case_paused_for_scope_keeps_its_pack_held_and_is_asked_once_it_resumes(self):
        self._paused_once()
        self._silence_incident()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        self._step("2027-04-28")
        self.assertEqual(len(self._confirm_tasks()), 1)
        self.conn.execute("UPDATE cases SET paused_at = ?, paused_reason = 'broker not in scope or disabled' "
                          "WHERE id = ?", (util.utcnow_iso(), self.case["id"]))
        # RED on R44: a paused case read as "silence no longer matters", so the pack did not wait (False)
        self.assertTrue(followup.silence_pack_awaits(self.conn, self._case_now()))
        with mock.patch.object(complaints, "build_pack") as build:
            result = complaints.build_ready(self._ctx())
        self.assertEqual(build.call_count, 0)  # R44: build_ready tried to build the unconfirmed pack
        self.assertEqual((result.get("awaiting_confirmation"), result["built"]), (1, 0))
        self.assertFalse(complaints.pack_owed(self.conn, self.case["id"]))
        # design 8: the task waits for the resume; cases show says why nothing can be done yet
        followup._ask_confirmations(self._ctx(), util.today_local())
        self.assertEqual(self._confirm_tasks(), [])
        self.assertEqual([entry["state"] for entry in followup.confirmation_view(self.conn, self.case["id"])],
                         [followup._CONFIRM_STATES["out_of_scope"]])
        self._step("2027-04-29")  # the broker is in scope: the run resumes the case and asks again
        self.assertIsNone(self._case_now()["paused_at"])
        self.assertEqual(len(self._confirm_tasks()), 1)
        self.assertEqual(self._rows("SELECT 1 FROM complaints"), [])

    # -- (3) a row a web form replaced while paused never wins ---------------------------------------------------------
    def test_d_a_row_a_form_replaced_while_paused_never_wins(self):
        # An extended date (due 06-07) paused from 04-02; a form of 04-07 replaced it, and an older version left it
        # missed with its pause stamp.  RED on R44: that historical row is the chain's current date (the latest due)
        self._set(self.deadline, status="cancelled")
        self._row("extended_response", "2027-03-05", "2027-06-07", status="missed", paused_from="2027-04-02")
        form = self._row("statutory_response", "2027-04-07", "2027-05-07")
        self.assertEqual(int(followup.chain_current_response(self.conn, self.request)["id"]), form)
        self._step("2027-05-12")
        task = self._the_task()  # a task, so the case is never left with no way forward
        self.assertEqual(json.loads(task["payload_json"])["shown_date"], str(self._get(form)["due_date"])[:10])
        effect = self._done(task, "2027-05-12", "confirmed")["effect"]
        self.assertEqual(effect["deadline_id"], form)

    # -- (4) the date the person enters drives the timing --------------------------------------------------------------
    def test_e_a_corrected_earlier_date_drives_the_timing(self):
        # The access date (invented: 45 paused days, due 05-20) and a readdress letter's own date (05-12).  The person
        # corrects 05-20 to 05-10.  RED on R44: the readdress row (05-12) is then the latest, so the correction is
        # ignored and no reminder is planned on 05-13
        self._set(self.deadline, paused_days=45, due_date="2027-05-20")
        readdress = self._letter("readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-04-12")
        self._row("statutory_response", "2027-04-12", "2027-05-12", request=readdress)
        self._step("2027-04-25")
        task = self._the_task()
        self.assertEqual(json.loads(task["payload_json"])["shown_date"], "2027-05-20")
        self._done(task, "2027-04-25", "corrected", "2027-05-10")
        current = followup.chain_current_response(self.conn, self.request)
        self.assertEqual((int(current["id"]), str(current["due_date"])[:10]), (self.deadline, "2027-05-10"))
        self._step("2027-05-12")  # 05-10 plus the grace: not after it
        self.assertEqual(self._silence_letters(), [])
        self._step("2027-05-13")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self.assertEqual(self._requests("reminder")[0]["parent_ref"], ACCESS_REF)

    def test_f_the_correction_is_checked_against_the_requests_first_day(self):
        # The current date is a readdress letter's own row (first day 04-12); the right date, 04-10, is after the
        # request's first day (03-05).  RED on R44: refused as "before the request's first day 2027-04-12"
        self._paused_once()
        readdress = self._letter("readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-04-12")
        self._row("statutory_response", "2027-04-12", "2027-05-12", request=readdress)
        self._step("2027-04-14")
        try:
            effect = self._done(self._the_task(), "2027-04-14", "corrected", "2027-04-10")["effect"]
        except UsageError as exc:
            self.fail(f"the right date was refused: {exc}")
        self.assertEqual(effect["date"], "2027-04-10")

    # -- (5) a demand counts only while a date ran ---------------------------------------------------------------------
    def test_g_an_id_demand_after_the_date_was_missed_changes_nothing(self):
        # The date (04-05) was missed and reminded on 04-08; the broker's ID demand came 04-12.  It paused nothing, so
        # the silence stays ordinary.  RED on R44: every ID answer letter counted as a pause (date_changed True, a task)
        self._step("2027-04-08")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self._msg("id_request", day="2027-04-12")
        self._step("2027-04-12")
        self.assertEqual(len(self._requests("id_wall_reply")), 1)
        self.assertFalse(followup.date_changed(self.conn, self.request))
        self.assertEqual(self._confirm_tasks(), [])

    def test_h_a_task_stamped_after_the_date_was_missed_changes_nothing_one_inside_the_grace_does(self):
        # A more_info task whose pause stamp (04-20) is after the date (04-05) plus the grace: no date ran then.  RED on
        # R44: it counted (date_changed True).  The same task stamped 04-07 (the last day of the grace) counts: the
        # date still ran, and an older version may have lost that pause
        self._set(self.deadline, status="missed")
        message = self._msg("more_info_request", day="2027-04-20")
        task_id = self._more_info_task(message, "2027-04-20")
        self.assertFalse(followup.date_changed(self.conn, self.request))
        self.conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?",
                          (json.dumps({"message_id": message, "excerpt": "invented", "paused_from": "2027-04-07"}),
                           task_id))
        self.assertTrue(followup.date_changed(self.conn, self.request))

    # -- the check of the task: a queued erasure letter after a correction to a later date ---------------------------
    def test_i_a_queued_erasure_letter_is_held_after_a_correction_to_a_later_date(self):
        # A form of 04-07 (due 05-07) over the first date (04-05), both written missed by an older version; reminder,
        # window and the erasure letter queued.  The person corrects 05-07 to 06-10.  RED on R44: the send gate read
        # the date as moved and CANCELLED the queued erasure letter, whose window had already ended (lost)
        self._set(self.deadline, status="missed")
        self._row("statutory_response", "2027-04-07", "2027-05-07", status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-05-10")
        self._window(reminder, "2027-05-10", "2027-05-24", status="missed")
        self._silence_incident()
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, state="planned")
        self.conn.execute("UPDATE cases SET stage = 'erasure_queued' WHERE id = ?", (self.case["id"],))
        self._step("2027-05-26")
        day = _dt.date(2027, 5, 26)
        self.assertEqual(mailer.silence_gate(self.conn, erasure, day), ("held", NOTE))
        effect = self._done(self._the_task(), "2027-05-26", "corrected", "2027-06-10")["effect"]
        self.assertTrue(effect["reopened"])
        gate = mailer.silence_gate(self.conn, erasure, day)
        self.assertEqual(gate[0], "held")
        self.assertIn("2027-06-10", gate[1])
        self.assertIn(("erasure_objection", "planned"), self._silence_letters())


class Round44dFixes(_GateBase):
    """R44d: the fix round after the two reviews of the gate.  Same ruling: after a person confirms or corrects a date,
    THAT date and only that date drives everything.  Same invented dates.  Each test says how it is RED on R44c (this
    patch's parent), by an assertion: no test calls a function R44c lacks before its first failing assertion."""

    def _corrected_earlier_beside_a_readdress(self):
        # R44b test_e's home: the access date (45 paused days, due 05-20) and a readdress letter's own date (05-12); the
        # person corrects 05-20 to 05-10
        self._set(self.deadline, paused_days=45, due_date="2027-05-20")
        readdress = self._letter("readdress", "BR-ABCDEFGH-02", ACCESS_REF, receipt="2027-04-12")
        later = self._row("statutory_response", "2027-04-12", "2027-05-12", request=readdress)
        self._step("2027-04-25")
        self._done(self._the_task(), "2027-04-25", "corrected", "2027-05-10")
        return later

    def _pin(self, row_id, day):
        """A person's confirmation of the access chain written straight into the home (the effect ``tasks done``
        stores), for a state no ordinary sequence is known to reach; the rule is what is tested."""
        effect = {"decision": followup.DATE_CONFIRMED, "request_ref": ACCESS_REF, "date": day, "deadline_id": row_id,
                  "fingerprint": followup.date_fingerprint(self.conn, self.request)}
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at, decision_json, "
            "done_at) VALUES ('confirm_date', ?, 'd-pt-people-example', ?, '{}', 'done', ?, ?, ?)",
            (self.case["id"], ACCESS_REF, util.utcnow_iso(), json.dumps({"outcome": "corrected", "effect": effect}),
             util.utcnow_iso()))

    def _escalated_upgrade(self):
        # An older version escalated on the paused date (due 04-09): reminder sent, its window ended, stage
        # escalation_ready.  The person corrects the date to a LATER one, 05-20
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._silence_incident()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        authorities.load(self.conn)
        self._step("2027-04-28")
        self._done(self._the_task(), "2027-04-28", "corrected", "2027-05-20")

    # -- (1) a readdress row never vetoes the confirmed date -----------------------------------------------------------
    def test_a_a_later_readdress_row_does_not_take_the_reminder_of_a_corrected_date(self):
        # R44b test_e, with the first run after the correction on 05-15 instead of 05-13.  RED on R44c:
        # _later_date_in_ref_chain sees the readdress row (05-12, past its grace on 05-15) and _remind writes the
        # corrected row missed with no reminder; the readdress row is written missed as not current: no reminder, ever
        later = self._corrected_earlier_beside_a_readdress()
        self.assertFalse(followup._later_date_in_ref_chain(self.conn, self.request, self._get(self.deadline),
                                                           _dt.date(2027, 5, 15)))
        self._step("2027-05-15")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self.assertEqual(self._requests("reminder")[0]["parent_ref"], ACCESS_REF)
        self.assertEqual((self._get(self.deadline)["status"], self._get(later)["status"]), ("missed", "missed"))
        self._step("2027-05-16")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])  # once

    # -- (2) no extended row vetoes it either --------------------------------------------------------------------------
    def test_b_a_form_replaced_extended_row_extends_nothing(self):
        # R44b test_d's home: an extended date (06-14) paused from 04-02 and replaced by a form of 04-07 (05-07); an
        # older version left it missed with its pause stamp.  The person corrects 05-07 to 06-08.  RED on R44c:
        # _chain_extended reads the form row "extended" (the replaced row is dated later), so _remind skips it for ever
        self._set(self.deadline, status="cancelled")
        self._row("extended_response", "2027-03-05", "2027-06-14", status="missed", paused_from="2027-04-02")
        form = self._row("statutory_response", "2027-04-07", "2027-05-07")
        self.assertFalse(followup._chain_extended(self.conn, self._get(form)))  # also before any confirmation
        self._step("2027-05-12")
        self._done(self._the_task(), "2027-05-12", "corrected", "2027-06-08")
        self.assertEqual(followup.deadline_outcome(self.conn, self._get(form), _dt.date(2027, 6, 11))[0], "missed")
        self._step("2027-06-11")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])
        self.assertEqual(self._get(form)["status"], "missed")

    def test_c_a_live_extended_row_does_not_veto_the_pinned_statutory_row(self):
        # The pinned statutory row (paused 4 days, 06-08) beside a live extended row (06-14), the confirmation written
        # directly (_pin).  RED on R44c: _chain_extended reads the pinned row "extended", so it is never reminded
        self._set(self.deadline, paused_days=4, due_date="2027-06-08")
        self._row("extended_response", "2027-03-05", "2027-06-14")
        self._pin(self.deadline, "2027-06-08")
        self.assertEqual(int(followup.chain_current_response(self.conn, self.request)["id"]), self.deadline)
        self.assertEqual(followup.deadline_outcome(self.conn, self._get(self.deadline), _dt.date(2027, 6, 11))[0],
                         "missed")
        self._step("2027-06-11")
        self.assertEqual(self._silence_letters(), [("reminder", "planned")])

    def test_d_a_case_wide_reply_after_the_corrected_date_is_not_in_time(self):
        # The home of test_a; a refusal on 05-11, after the corrected 05-10 but before the readdress row's 05-12.  RED on
        # R44c: _chain_end reads the readdress row, so the refusal settles the case "in time" against the person's date
        self._corrected_earlier_beside_a_readdress()
        root = self.conn.execute("SELECT * FROM requests WHERE id = ?", (self.request["id"],)).fetchone()
        self.assertFalse(followup._case_wide_reply_in_time(self.conn, self.case["id"], root,
                                                           also=("2027-05-11T12:00:00Z",)))
        self.assertTrue(followup._case_wide_reply_in_time(self.conn, self.case["id"], root,
                                                          also=("2027-05-10T12:00:00Z",)))

    # -- (3) a pack never calls an unconfirmed changed date ended or answered late ---------------------------------------
    def test_e_a_refusal_pack_states_no_response_date_for_a_changed_date(self):
        # The review's M1 (known wrong date 3): 23 paused days, date shown 04-28 (the right one is 06-28); the broker
        # refuses on 05-20.  RED on R44c: _remind writes the row missed (answered late), and the pack says the limit
        # "ended on 28 April 2027; no substantive reply had been recorded by that date; a reply came late, on 20 May".
        # R45 (rule 2) changed this test: R44d's "this date has not been confirmed" wording is gone; a pack states no
        # response date at all for a request whose date a pause or a web form changed
        self._fault_3()
        self._step("2027-05-01")
        self._msg("refused", day="2027-05-20")
        self._step("2027-05-20")
        self.assertEqual(self._get(self.deadline)["status"], "open")
        case = self._case_now()
        sent = complaints._sent_requests(self.conn, int(case["id"]))
        day = _dt.date(2027, 5, 20)
        en = complaints._facts(self.conn, case, sent, "en", day)
        self.assertNotIn("no substantive reply", en)
        self.assertNotIn("came late", en)
        self.assertNotIn("ended on 28 April 2027", en)
        self.assertIn(complaints._FACT["en"]["date_changed"], en)
        pt = complaints._facts(self.conn, case, sent, "pt", day)
        self.assertNotIn("nenhuma resposta substancial", pt)
        self.assertIn(complaints._FACT["pt"]["date_changed"], pt)
        csv_text = complaints._timeline_csv(self.conn, case, sent, day)
        self.assertNotIn("due 2027-04-28", csv_text)
        self.assertIn("response date not stated: changed by a pause or a web form; date_changed", csv_text)
        self.assertEqual(self._confirm_tasks(), [])  # the silence no longer matters: nobody is asked, nothing held

    # -- (4) a later corrected date holds the older silence's pack and the release ---------------------------------------
    def test_f_the_pack_of_an_older_silence_waits_for_a_later_corrected_date(self):
        # RED on R44c: once the person entered a later date the chain is confirmed, so the "no reply" pack is built at
        # once, before the date the person just entered
        self._escalated_upgrade()
        self.assertTrue(followup.silence_pack_awaits(self.conn, self._case_now(), _dt.date(2027, 4, 28)))
        self.assertFalse(complaints.pack_owed(self.conn, self.case["id"]))
        with mock.patch.object(complaints, "build_pack") as build:
            complaints.build_ready(self._ctx())
        self.assertEqual(build.call_count, 0)
        self.assertTrue(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))  # the wait is not a dead end
        self.assertTrue(followup.silence_pack_awaits(self.conn, self._case_now(), _dt.date(2027, 5, 22)))  # the grace
        self.assertFalse(followup.silence_pack_awaits(self.conn, self._case_now(), _dt.date(2027, 5, 23)))
        self._today("2027-05-23")
        self.assertTrue(complaints.pack_owed(self.conn, self.case["id"]))

    def test_g_release_of_an_erasure_draft_waits_for_a_later_corrected_date(self):
        # RED on R44c: after the correction `cases release-erasure` goes on (here to the draft-out-of-date refusal,
        # which writes a new draft), so the erasure letter could go before the date the person entered
        self._escalated_upgrade()
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) VALUES "
            "('erasure_draft', ?, 'd-pt-people-example', ?, ?, 'open', ?)",
            (self.case["id"], "erasure_draft:" + CASE_REF, json.dumps({"request_ref": ACCESS_REF, "draft_path": ""}),
             util.utcnow_iso()))
        self._today("2027-04-28")
        with helpers.human_gate_passes():
            code, text = self._run_cli("cases", "release-erasure", CASE_REF)
        self.assertEqual(code, 2)
        self.assertIn("a person confirmed has not passed", text)
        self.assertEqual(self._requests("erasure_objection"), [])
        self.assertEqual(len(self._tasks("erasure_draft")), 1)  # the same draft task stays open

    # -- (5) the minor findings ----------------------------------------------------------------------------------------
    def test_h_a_readdress_of_a_sent_silence_erasure_letter_is_handed_to_the_person(self):
        # The review's m2 (no pause, no form): access silence, reminder, window, the erasure letter on silence sent; the
        # broker refuses the access request late (05-03); a readdress of the erasure letter an older version planned.
        # R44d let it go freely.  R45 (rule 1) changed this test: the program never re-sends an erasure letter planned on
        # silence to a new address by itself, so the gate cancels it with the hand-over reason, whatever the dates
        self._set(self.deadline, status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-08")
        self._window(reminder, "2027-04-08", "2027-04-22", status="missed")
        self._silence_incident()
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, receipt="2027-04-23")
        readdress = self._letter("readdress", "BR-ABCDEFGH-11", erasure["ref"], state="planned")
        self._msg("refused", day="2027-05-03")
        self.assertFalse(followup.date_changed(self.conn, self.request))
        self.assertEqual(mailer.silence_gate(self.conn, readdress, _dt.date(2027, 5, 4)),
                         ("cancelled", followup.READDRESS_BY_HAND))

    def test_i_the_task_note_names_the_extended_date_and_the_days_paused_before_the_form(self):
        # Known wrong date 2's home: the first date paused 5 days before the form of 04-07, then an extension notice
        # (extended date 07-07).  RED on R44c: the note said "extended date from 2027-04-07" (the extended row's first
        # day) and left the 5 days out
        self._fault_2()
        self._step("2027-07-10")
        payload = json.loads(self._the_task()["payload_json"])
        self.assertIn("an extension notice (extended date 2027-07-07)", payload["date_note"])
        self.assertIn("5 day(s) paused before a web form", payload["date_note"])
        self.assertEqual((payload.get("extended_date"), payload.get("paused_before_form")), ("2027-07-07", 5))

    def test_j_a_held_case_refusal_promises_no_new_task(self):
        # A held case is never asked (_ask_confirmations), so a refusal must not promise a task.  RED on R44c: "the
        # program opens a new task once the pause has ended"
        self._fault_3()
        self._step("2027-04-25")
        task = self._the_task()
        self.conn.execute("UPDATE cases SET held_at = ? WHERE id = ?", (util.utcnow_iso(), self.case["id"]))
        self._set(self.deadline, paused_from="2027-04-26")
        with self.assertRaises(UsageError) as caught:
            self._done(task, "2027-04-26", "confirmed")
        self.assertNotIn("opens a new task", str(caught.exception))
        self.assertIn("on hold", str(caught.exception))


class Round45Rules(_GateBase):
    """R45 (the owner's two rules, v0.4.3).  Rule 1: the program never re-sends a reminder or an erasure letter planned on
    silence to a new address by itself; a ``new_address`` task hands it to the person.  Rule 2: a complaint pack never
    states that a response date was missed, ended without reply or was answered late for a request whose date a pause or a
    web form changed (``followup.date_changed`` of its chain, confirmed or not, every row).  Same invented dates.  Each test
    that is RED on R44d (this patch's parent) says how, by an assertion that comes before any call of a function R44d
    lacks; the ``_unchanged`` tests are the controls (green on R44d too)."""

    NEW = "privacy@pt-people.example"
    THIRD = "desk@pt-people.example"  # R46: the address a second "we moved" reply names

    def _pin(self, row_id, day):
        """A person's confirmation of the access chain written straight into the home (as Round44dFixes._pin)."""
        effect = {"decision": followup.DATE_CONFIRMED, "request_ref": ACCESS_REF, "date": day, "deadline_id": row_id,
                  "fingerprint": followup.date_fingerprint(self.conn, self.request)}
        self.conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at, decision_json, "
            "done_at) VALUES ('confirm_date', ?, 'd-pt-people-example', ?, '{}', 'done', ?, ?, ?)",
            (self.case["id"], ACCESS_REF, util.utcnow_iso(), json.dumps({"outcome": "corrected", "effect": effect}),
             util.utcnow_iso()))

    def _escalated_upgrade(self):
        # as Round44dFixes._escalated_upgrade: paused date 04-09 missed, reminder sent, window ended, escalation_ready;
        # the person corrects the date to a LATER one, 05-20
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._silence_incident()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        authorities.load(self.conn)
        self._step("2027-04-28")
        self._done(self._the_task(), "2027-04-28", "corrected", "2027-05-20")

    def _moved_reply_on(self, letter, new=None, message_id=None):
        """A "we moved" reply naming *new* (default NEW), threaded on *letter*, handled by the follow-up engine.  A second
        reply in one test passes its own *message_id*, so the mailbox stores it as another message (R46)."""
        replacements = [
            (b"From: Privacy Team <privacy@pt-people.example>", b"From: Privacy Team <noreply@pt-people.example>"),
            (b"dpo@pt-people.example", (new or self.NEW).encode())]
        if message_id is not None:
            replacements.append((b"<fx-moved_same_domain_en@pt-people.example>", message_id))
        raw = self._reply_fixture("moved_same_domain_en", *replacements)
        pk = self._ingest(raw)
        self.conn.execute("UPDATE messages SET request_id = ?, match_method = 'in_reply_to' WHERE id = ?",
                          (letter["id"], pk))
        self.assertEqual(self._rows("SELECT classification FROM messages WHERE id = ?", pk)[0][0], "moved")
        followup.handle_messages(self._ctx())

    def _payload(self, task):
        return json.loads(task["payload_json"])

    # -- rule 1 ---------------------------------------------------------------------------------------------------------
    def test_a_a_readdress_of_a_sent_silence_erasure_letter_waits_for_no_date_and_is_handed_to_the_person(self):
        # The cross-model check's blocker: the date was corrected to a LATER one (05-20); the erasure letter on silence had
        # gone; an older version planned its readdress after a "we moved" reply.  RED on R44d: the R44d shortcut of the
        # send gate let it go at once (gate None on 04-29), before the date the person entered
        self._escalated_upgrade()
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, receipt="2027-04-27")
        readdress = self._letter("readdress", "BR-ABCDEFGH-11", erasure["ref"], state="planned")
        self.assertEqual(mailer.silence_gate(self.conn, readdress, _dt.date(2027, 4, 29)),
                         ("cancelled", followup.READDRESS_BY_HAND))
        self.assertEqual(mailer.silence_gate(self.conn, readdress, _dt.date(2027, 5, 30)),  # after the date too
                         ("cancelled", followup.READDRESS_BY_HAND))
        # a real run's follow-up step cancels it before draft and send, and opens the task that hands it over
        self.assertEqual(followup.hand_over_silence_readdresses(self.conn), 1)
        row = self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0]
        self.assertEqual((row["state"], row["state_reason"]), ("cancelled", followup.READDRESS_BY_HAND))
        (task,) = self._tasks("new_address")
        payload = self._payload(task)
        self.assertEqual(task["task_key"], erasure["ref"])
        self.assertEqual((payload["request_ref"], payload["letter_kind"], payload["by_hand"], payload["new_address"]),
                         (erasure["ref"], "erasure_objection", True, "dpo@pt-people.example"))
        self.assertIn(f"cases show {CASE_REF} --reply", payload["note"])
        # nothing plans it again, and the case is not lost: the same one task, the same one cancelled row
        self.assertEqual(followup.hand_over_silence_readdresses(self.conn), 0)
        self._step("2027-05-30")
        self.assertEqual([r["state"] for r in self._requests("readdress")], ["cancelled"])
        self.assertEqual(len(self._tasks("new_address")), 1)

    def test_b_a_moved_reply_on_a_reminder_opens_the_by_hand_task_and_plans_no_letter(self):
        # RED on R44d: the moved reply planned a readdress letter that re-sends the reminder to the new address
        self._set(self.deadline, status="missed")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-08")
        self._moved_reply_on(reminder)
        self.assertEqual(self._requests("readdress"), [])
        tasks_open = self._tasks("new_address")
        self.assertEqual(len(tasks_open), 1)
        payload = self._payload(tasks_open[0])
        self.assertEqual((tasks_open[0]["task_key"], payload["letter_kind"], payload["new_address"], payload["by_hand"]),
                         (reminder["ref"], "reminder", self.NEW, True))
        # the address itself is read as before: the new one is active, the old one replaced
        self.assertEqual(self._rows("SELECT status FROM broker_contacts WHERE id = ?", self.old_contact)[0][0], "replaced")
        # the task's commands work: readdress is refused with the two that do, written_by_hand closes it
        with self.assertRaises(UsageError) as refused:
            tasks.done(self.conn, int(tasks_open[0]["id"]), outcome="readdress", today=self._today("2027-04-12"))
        self.assertIn("--outcome written_by_hand", str(refused.exception))
        self.assertIn("tasks dismiss", str(refused.exception))
        self.assertEqual(len(self._tasks("new_address")), 1)  # still open
        self.assertEqual(self._requests("readdress"), [])
        result = tasks.done(self.conn, int(tasks_open[0]["id"]), outcome="written_by_hand", today=self._today("2027-04-12"))
        self.assertIn("planned nothing", result["effect"]["note"])
        self.assertEqual((self._tasks("new_address"), self._requests("readdress")), ([], []))

    def test_c_a_dismissed_by_hand_task_is_named_by_health_until_a_later_task_ends_it(self):
        # RED on R44d: no new_address task opened (a readdress letter was planned instead)
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-08")
        self._moved_reply_on(reminder)
        self.assertEqual(len(self._tasks("new_address")), 1)
        self.assertNotIn("H026", self._health("2027-04-12"))  # an open task shows the case
        tasks.dismiss(self.conn, int(self._tasks("new_address")[0]["id"]), "invented reason")
        found = self._health("2027-04-12")
        self.assertIn("H026", found)
        self.assertIn(f"{CASE_REF} ({reminder['ref']})", found["H026"]["message"])
        self.assertIn("cases close REF --reason TEXT", found["H026"]["fix"])

    def test_d_unchanged_a_readdress_of_the_first_request_still_goes(self):
        # Control (green on R44d too): a moved reply on the access letter plans its readdress, and the gate lets it go
        self._moved_reply_on(self.request)
        (letter,) = self._requests("readdress")
        self.assertEqual((letter["parent_ref"], letter["state"]), (ACCESS_REF, "planned"))
        self.assertIsNone(mailer.silence_gate(self.conn, letter, _dt.date(2027, 4, 12)))
        self.assertEqual(self._tasks("new_address"), [])

    # -- rule 2 ---------------------------------------------------------------------------------------------------------
    def _changed_by_a_form_and_confirmed(self):
        # The first date (04-05) ran and passed; a web form of 04-07 gave the request a second date (05-07); the person
        # confirmed it; the reminder and its window ended.  Every row of the chain is a fact of a changed request
        self._set(self.deadline, status="missed")
        form = self._row("statutory_response", "2027-04-07", "2027-05-07", status="missed")
        self._pin(form, "2027-05-07")
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-05-10")
        self._window(reminder, "2027-05-10", "2027-05-24", status="missed")
        return form

    def test_e_every_row_of_a_changed_request_states_no_date_superseded_ones_too(self):
        # The cross-model check's major.  RED on R44d: the superseded first row (and the confirmed form row) print "ended
        # on 5 April 2027; no substantive reply had been recorded by that date"
        self._changed_by_a_form_and_confirmed()
        case = self._case_now()
        sent = complaints._sent_requests(self.conn, int(case["id"]))
        day = _dt.date(2027, 5, 26)
        en = complaints._facts(self.conn, case, sent, "en", day)
        self.assertNotIn("ended on", en)
        self.assertNotIn("no substantive reply", en)
        self.assertEqual(en.count(complaints._FACT["en"]["date_changed"]), 3)  # first row, form row, reminder window
        pt = complaints._facts(self.conn, case, sent, "pt", day)
        self.assertNotIn("terminou em", pt)
        self.assertNotIn("nenhuma resposta substancial", pt)
        self.assertEqual(pt.count(complaints._FACT["pt"]["date_changed"]), 3)
        csv_text = complaints._timeline_csv(self.conn, case, sent, day)
        for due in ("2027-04-05", "2027-05-07", "2027-05-24"):
            self.assertNotIn(f"due {due}", csv_text)
        self.assertEqual(csv_text.count("; date_changed\n"), 3)

    def test_f_unchanged_an_ordinary_missed_date_prints_as_before(self):
        # Control (green on R44d too): no pause, no form: the pack says the limit ended with no substantive reply
        self._set(self.deadline, status="missed")
        case = self._case_now()
        sent = complaints._sent_requests(self.conn, int(case["id"]))
        day = _dt.date(2027, 4, 20)
        self.assertIn("ended on 5 April 2027; no substantive reply had been recorded by that date.",
                      complaints._facts(self.conn, case, sent, "en", day))
        self.assertIn("terminou em 5 de abril de 2027; não estava registada nenhuma resposta substancial nessa data.",
                      complaints._facts(self.conn, case, sent, "pt", day))
        self.assertIn("due 2027-04-05; missed", complaints._timeline_csv(self.conn, case, sent, day))
        self.assertNotIn(complaints._FACT["en"]["date_changed"], complaints._facts(self.conn, case, sent, "en", day))

    # -- the model's two new invariants ---------------------------------------------------------------------------------
    def _pack(self, line, detail, due="2027-04-09"):
        from pathlib import Path
        import tempfile
        from tests import model_invariants as model
        runner = model.Runner.__new__(model.Runner)
        runner.pack_day = {}
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp)
            (pack / "complaint.txt").write_text("The facts:\n\n- " + line + "\n", encoding="utf-8")
            (pack / "timeline.csv").write_text(
                "date,direction,kind,ref,class,detail\n"
                f"{due},deadline,statutory_response,{ACCESS_REF},,{detail}\n", encoding="utf-8")
            return runner._pack_problems(self.conn, pack, strict=True)

    def test_g_i35_flags_a_pack_that_states_a_changed_date_in_the_text_and_in_the_timeline(self):
        from brokerrights import drafting
        words, label = complaints._FACT["en"], complaints._DEADLINE_LABEL["en"]["statutory_response"]
        missed = words["deadline"].format(ref=ACCESS_REF, kind=label, due=drafting.format_date(_dt.date(2027, 4, 9), "en"),
                                          outcome=words["missed"])
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status="missed")  # a pause changed the date
        found = [text for name, text in self._pack(missed, "due 2027-04-09; missed") if name == "I35"]
        self.assertTrue(any(text.startswith("timeline row of") for text in found), found)
        self.assertTrue(any(text.startswith("the text states") for text in found), found)
        stated_not = words["deadline_changed"].format(ref=ACCESS_REF, kind=label, outcome=words["date_changed"])
        self.assertEqual(self._pack(stated_not, "response date not stated: changed by a pause or a web form; date_changed",
                                    due="2027-03-05"), [])
        # control: an unchanged date may be stated missed
        self._set(self.deadline, paused_days=0, due_date="2027-04-05")
        plain = words["deadline"].format(ref=ACCESS_REF, kind=label, due=drafting.format_date(_dt.date(2027, 4, 5), "en"),
                                         outcome=words["missed"])
        self.assertEqual([n for n, _t in self._pack(plain, "due 2027-04-05; missed", due="2027-04-05") if n == "I35"], [])

    def test_h_check_i34_needs_a_task_for_a_moved_silence_letter_and_no_readdress_of_one(self):
        from tests import model_invariants as model
        item = {"ref": "BR-A-02", "what": "moved", "made": False, "sent": False, "task": None, "named": False}
        self.assertEqual(len(model.check_i34([item])), 1)
        self.assertEqual(model.check_i34([dict(item, task="open")]), [])
        self.assertEqual(model.check_i34([dict(item, task="done")]), [])
        self.assertEqual(len(model.check_i34([dict(item, task="dismissed")])), 1)
        self.assertEqual(model.check_i34([dict(item, task="dismissed", named=True)]), [])
        letter = dict(item, what="readdress", task=None)
        self.assertEqual(model.check_i34([letter]), [])
        self.assertEqual(len(model.check_i34([dict(letter, made=True)])), 1)
        self.assertEqual(len(model.check_i34([dict(letter, sent=True)])), 1)

    # -- R46 (the owner's ruling): which task of the same letter ends H026 ------------------------------------------------
    def _two_moved_replies_on_a_reminder(self, first_outcome):
        """A sent reminder; a "we moved" reply to it naming NEW opens the by-hand task, which the person closes with
        *first_outcome* ("written_by_hand" or "dismissed"); a second "we moved" reply about the same reminder names a third
        address and opens a second task for the same letter.  Returns (reminder, first task, second task)."""
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-08")
        self._moved_reply_on(reminder)
        (first,) = self._tasks("new_address")
        if first_outcome == "dismissed":
            tasks.dismiss(self.conn, int(first["id"]), "invented reason")
        else:
            tasks.done(self.conn, int(first["id"]), outcome=first_outcome, today=self._today("2027-04-12"))
        self.assertEqual(self._tasks("new_address"), [])
        self.assertEqual("H026" in self._health("2027-04-12"), first_outcome == "dismissed")
        self._moved_reply_on(reminder, new=self.THIRD, message_id=b"<fx-moved-second@pt-people.example>")
        (second,) = self._tasks("new_address")
        self.assertGreater(int(second["id"]), int(first["id"]))
        self.assertEqual((second["task_key"], self._payload(second)["new_address"]), (reminder["ref"], self.THIRD))
        self.assertEqual(self._requests("readdress"), [])  # rule 1 still holds: nothing planned to either address
        return reminder, first, second

    def test_i_a_task_done_before_the_dismissal_does_not_hide_the_dismissed_one(self):
        # The owner's sequence.  RED on R45 (this patch's parent) by assertion: H026 was suppressed by ANY done task of
        # the letter, so the first task (the person wrote to the second address) hid the dismissed second one (third address)
        reminder, _first, second = self._two_moved_replies_on_a_reminder("written_by_hand")
        self.assertNotIn("H026", self._health("2027-04-14"))  # the open second task shows the case
        tasks.dismiss(self.conn, int(second["id"]), "invented reason")
        found = self._health("2027-04-14")
        self.assertIn("H026", found)
        self.assertIn(f"{CASE_REF} ({reminder['ref']})", found["H026"]["message"])
        self.assertTrue(found["H026"]["message"].startswith("1 letter(s)"), found["H026"]["message"])

    def test_j_the_reverse_order_a_task_done_after_the_dismissal_ends_the_warning(self):
        # The reverse order (green on R45 too): the first task is dismissed (H026 shows), a later one is opened (the open
        # task ends it) and done (it stays ended).  Kills the breaks that drop the open or the later-done half of the rule
        reminder, _first, second = self._two_moved_replies_on_a_reminder("dismissed")
        self.assertNotIn("H026", self._health("2027-04-14"))  # an open later task ends it
        tasks.done(self.conn, int(second["id"]), outcome="written_by_hand", today=self._today("2027-04-14"))
        self.assertNotIn("H026", self._health("2027-04-14"))  # a task done after the dismissal ends it
        # control inside the test: with the later task gone, the dismissed one is named again
        self.conn.execute("DELETE FROM human_tasks WHERE id = ?", (int(second["id"]),))
        self.assertIn(f"{CASE_REF} ({reminder['ref']})", self._health("2027-04-14")["H026"]["message"])


#: R47: the five sequences of the long random run (invented data), replayed as found.  Four left a case with nothing (I11,
#: I28) because ``tasks._something_follows`` counted a date the R44 gate holds with no way out, so the ``dead_address``
#: task of a refused letter was accepted; the fifth (I25 first, then I33) is the listed retry of a silence letter to the
#: broker's replacement address.  Each returns a violation on R46 (this patch's parent).
R47_SEQUENCES = {
    "20872-I11": (["pt-people", "tempfail"], [["run_real"], ["reply", 0, "moved", "linked"], ["mailbox_reject", 0],
                                              ["reply", 2, "id_request", "linked"]]),
    "21444-I28": (["pt-people"], [["run_real"], ["time", 34], ["mailbox_reject", 2], ["reply", 0, "use_form", "linked"],
                                  ["run_real"], ["form_done", "submitted"]]),
    "21537-I11": (["pt-people"], [["run_real"], ["time", 28], ["reply", 0, "extension", "domain"], ["run_real"],
                                  ["time", 6], ["run_real"], ["time", 15], ["run_real"], ["review", 0, "extension"],
                                  ["reply", 0, "id_request", "linked"], ["mailbox_reject", 0]]),
    "22535-I28": (["uk-search"], [["run_real"], ["time", 34], ["mailbox_reject", 0], ["reply", 1, "use_form", "linked"],
                                  ["run_real"], ["form_done", "submitted"]]),
    "22827-I33": (["es-lists"], [["run_real"], ["mailbox_down", 1], ["time", 34], ["run_real"],
                                 ["reply", 0, "use_form", "linked"], ["run_real"], ["form_done", "submitted"],
                                 ["reply", 0, "moved", "linked"], ["run_real"]]),
}


class Round47StuckCases(_GateBase):
    """R47.  (1) ``tasks._something_follows`` reads the R44 gate's way out: (b) no longer counts a date the gate holds
    behind a chain whose date cannot be confirmed now (paused, or held by a ``more_info`` task), and (d) counts a pending
    confirmation only when confirming makes something act (its reminder can still go, a window or the silence pack waits
    for it).  (2) The mailer hands the retry of a silence letter whose address is no longer active to the person (rule 1)
    instead of sending it to the replacement address.  Same invented dates.  Each test RED on R46 says how."""

    NEW = "privacy@pt-people.example"

    def _paused_once(self, status="missed"):
        # an ID demand paused the first date 4 days (due 04-09); the older version wrote it missed
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", status=status)

    def _held_erasure_date(self):
        """The access date was changed by an ID demand and is paused now (its ID answer never left); the erasure letter
        went and its own date runs (due 05-27).  The gate holds that date through the access chain."""
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", paused_from="2027-04-20")
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, receipt="2027-04-27")
        return self._row("statutory_response", "2027-04-27", "2027-05-27", request=erasure)

    def test_s_a_paused_date_is_not_read_further(self):
        # R30H on its own: the R47 gate check below also rejects a paused date, so only this test sees the first line.
        self._set(self.deadline, paused_from="2027-03-20")
        today = self._today("2027-03-25")
        with mock.patch.object(tasks, "_response_date_follows", return_value=True):
            self.assertFalse(tasks._date_follows(self.conn, self._case_now(), self._get(self.deadline), today))

    def test_a_a_date_held_behind_a_paused_chain_does_not_follow(self):
        # RED on R46: (b) read the erasure date as acting (no reminder yet), so the refused letter's task was accepted
        row = self._held_erasure_date()
        today = self._today("2027-05-01")
        self.assertTrue(followup._confirm_blocked(self.conn, self.request))
        self.assertFalse(tasks._date_follows(self.conn, self._case_now(), self._get(row), today))
        self.assertFalse(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))

    def test_b_unchanged_the_same_date_follows_once_the_pause_is_over(self):
        # Control (green on R46 too): the pause ended, so the access date can be confirmed and the erasure date acts
        row = self._held_erasure_date()
        self._set(self.deadline, paused_from=None)
        today = self._today("2027-05-01")
        self.assertEqual(followup._confirm_blocked(self.conn, self.request), "")
        self.assertTrue(tasks._date_follows(self.conn, self._case_now(), self._get(row), today))

    def test_c_a_pending_confirmation_whose_only_reminder_bounced_does_not_follow(self):
        # RED on R46: (d) counted the wait, yet once confirmed the date goes missed with no reminder, window or pack
        self._paused_once()
        self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, state="bounced")
        self._today("2027-04-28")
        self.assertEqual([int(r["id"]) for r in followup.pending_confirmations(self.conn, self.case["id"])],
                         [int(self.request["id"])])
        self.assertFalse(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))
        self.assertFalse(tasks._confirmation_acts(self.conn, self._case_now(), self.request, _dt.date(2027, 4, 28)))

    def test_d_unchanged_a_pending_confirmation_with_no_reminder_yet_follows(self):
        # Control (green on R46 too): confirmed, the reminder is planned
        self._paused_once()
        self._today("2027-04-28")
        self.assertTrue(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))

    def test_e_unchanged_a_silence_pack_waiting_for_the_confirmation_follows(self):
        # Control (green on R46 too): the reminder went after the date and its window ended; the escalation_ready case's
        # pack waits for the confirmation, so the wait still follows the case
        self._paused_once()
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, receipt="2027-04-12")
        self._window(reminder, "2027-04-12", "2027-04-26", status="missed")
        self._silence_incident()
        self.conn.execute("UPDATE cases SET stage = 'escalation_ready', stage_reason = 'silence_access' WHERE id = ?",
                          (self.case["id"],))
        self._today("2027-04-28")
        self.assertTrue(followup.silence_pack_awaits(self.conn, self._case_now()))
        self.assertTrue(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))

    # -- (2) the mailer: the retry of a silence letter to a replaced address ---------------------------------------------
    def _retry_after_moved(self, kind="reminder", ref="BR-ABCDEFGH-09", parent=ACCESS_REF):
        letter = self._letter(kind, ref, parent, state="failed")
        self.conn.execute("UPDATE requests SET state_reason = 'tempfail 451', attempts = 1 WHERE id = ?",
                          (letter["id"],))
        self.conn.execute("UPDATE broker_contacts SET status = 'replaced' WHERE id = ?", (self.old_contact,))
        self._contact(self.NEW, "dpo_email")
        return self.conn.execute("SELECT * FROM requests WHERE id = ?", (letter["id"],)).fetchone()

    def _check(self, letter, dry):
        with mock.patch("brokerrights.brokers.eligible_brokers", return_value=[{"id": "d-pt-people-example"}]):
            return mailer._recipient_check(self.conn, self.cfg, letter, dry=dry)

    def test_f_the_retry_of_a_reminder_to_a_replaced_address_is_handed_to_the_person(self):
        # RED on R46: "readdressed" (the retry went to the replacement address by itself, the listed minor item)
        reminder = self._retry_after_moved()
        self.assertEqual(self._check(reminder, dry=True), "skipped")  # a dry run shows nothing to send and writes nothing
        self.assertEqual(self._rows("SELECT state FROM requests WHERE id = ?", reminder["id"])[0][0], "failed")
        self.assertEqual(self._tasks("new_address"), [])
        self.assertEqual(self._check(reminder, dry=False), "cancelled")
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual((row["state"], row["state_reason"], row["contact_id"]),
                         ("cancelled", followup.READDRESS_BY_HAND, self.old_contact))
        (task,) = self._tasks("new_address")
        payload = json.loads(task["payload_json"])
        self.assertEqual((task["task_key"], payload["letter_kind"], payload["by_hand"], payload["new_address"]),
                         (reminder["ref"], "reminder", True, self.NEW))

    def test_g_unchanged_the_retry_of_the_first_request_still_goes_to_the_new_address(self):
        # Control (green on R46 too): not a silence letter, so the retry is readdressed and stays sendable
        self.conn.execute("UPDATE requests SET state = 'failed', state_reason = 'tempfail 451', attempts = 1 "
                          "WHERE id = ?", (self.request["id"],))
        self.conn.execute("UPDATE broker_contacts SET status = 'replaced' WHERE id = ?", (self.old_contact,))
        new_id = self._contact(self.NEW, "dpo_email")
        letter = self.conn.execute("SELECT * FROM requests WHERE id = ?", (self.request["id"],)).fetchone()
        with mock.patch("brokerrights.drafting.render", return_value=("invented subject", "invented body")):
            self.assertEqual(self._check(letter, dry=False), "readdressed")
        row = self._rows("SELECT * FROM requests WHERE id = ?", self.request["id"])[0]
        self.assertEqual((row["state"], row["state_reason"], row["contact_id"]), ("failed", "tempfail 451", new_id))
        self.assertEqual(self._tasks("new_address"), [])

    # -- R47b (outside check, fault 1): a confirmation held behind another chain's paused date ---------------------------
    def _erasure_changed_by_a_form(self, paused=True):
        """The access date was changed by an ID demand and is paused now (its ID answer bounced, so nothing restarts it);
        the erasure letter went on 04-27 and a web form of 05-03 replaced its date (due 06-03), so that date waits for a
        person too.  The gate holds the erasure letter's silence through both chains (``_confirmation_roots``)."""
        self._set(self.deadline, paused_days=4, due_date="2027-04-09", paused_from="2027-04-20" if paused else None)
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, receipt="2027-04-27")
        self._row("statutory_response", "2027-04-27", "2027-05-27", status="cancelled", request=erasure)
        self._row("statutory_response", "2027-05-03", "2027-06-03", request=erasure)
        return erasure

    def test_m_confirming_an_erasure_date_held_behind_a_paused_access_date_does_not_follow(self):
        # RED on R47: (d) counted the erasure date's confirmation (its reminder "can still go"), so the refused letter's
        # task was accepted; once confirmed, that reminder stays held behind the access date, which cannot be confirmed
        erasure = self._erasure_changed_by_a_form()
        today = self._today("2027-05-05")
        self.assertEqual([int(r["id"]) for r in followup.pending_confirmations(self.conn, self.case["id"], today)],
                         [int(self.request["id"]), int(erasure["id"])])
        self.assertTrue(followup._confirm_blocked(self.conn, self.request))
        self.assertEqual(followup._confirm_blocked(self.conn, erasure), "")
        self.assertFalse(tasks._confirmation_acts(self.conn, self._case_now(), erasure, today))
        self.assertFalse(tasks._something_follows(self.conn, self.case["id"], "BR-NONE"))

    def test_n_unchanged_the_same_confirmation_acts_once_the_access_pause_is_over(self):
        # Control (green on R47 too): the access date can be confirmed now, so confirming the erasure date frees its reminder
        erasure = self._erasure_changed_by_a_form(paused=False)
        today = self._today("2027-05-05")
        self.assertEqual(followup._confirm_blocked(self.conn, self.request), "")
        self.assertTrue(tasks._confirmation_acts(self.conn, self._case_now(), erasure, today))

    # -- R47b (outside check, fault 2): a tried silence letter keeps its address through every revival -------------------
    def test_o_a_retry_the_date_gate_cancelled_and_planned_again_is_handed_to_the_person(self):
        # RED on R47: the revival after the corrected date pointed the tried reminder at the replacement address, so
        # both send gates let it go there with no new_address task
        self._paused_once()
        reminder = self._retry_after_moved()  # tried once at the old address (tempfail), then that address was replaced
        self._step("2027-04-14")  # the changed date waits for a person: the task is asked, the retry held
        effect = self._done(self._the_task(), "2027-04-14", "corrected", "2027-04-20")["effect"]
        self.assertEqual(effect["reminders_cancelled"], 1)
        self.assertTrue(str(self._rows("SELECT state_reason FROM requests WHERE id = ?",
                                       reminder["id"])[0][0]).startswith("send gate:"))
        self._step("2027-04-23")  # the corrected date and its grace passed: the same row is planned again
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual((row["state"], row["contact_id"], row["attempts"]), ("planned", self.old_contact, 1))
        self.assertEqual(self._check(row, dry=False), "cancelled")
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual((row["state"], row["state_reason"]), ("cancelled", followup.READDRESS_BY_HAND))
        (task,) = self._tasks("new_address")
        payload = json.loads(task["payload_json"])
        self.assertEqual((task["task_key"], payload["by_hand"], payload["new_address"]), (reminder["ref"], True, self.NEW))

    def test_p_a_tried_reminder_drafted_again_is_handed_to_the_person_too(self):
        # RED on R47: the guard read only a failed row, so a dry run showed the drafted retry going to the new address
        reminder = self._retry_after_moved()
        self.conn.execute("UPDATE requests SET state = 'drafted', state_reason = NULL WHERE id = ?", (reminder["id"],))
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual(self._check(row, dry=True), "skipped")
        self.assertEqual(self._tasks("new_address"), [])
        self.assertEqual(self._check(row, dry=False), "cancelled")
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual((row["state"], row["state_reason"], row["contact_id"]),
                         ("cancelled", followup.READDRESS_BY_HAND, self.old_contact))
        (task,) = self._tasks("new_address")
        self.assertEqual(json.loads(task["payload_json"])["new_address"], self.NEW)

    def test_q_a_tried_erasure_letter_planned_again_keeps_the_address_it_was_tried_at(self):
        # RED on R47: _replan_gate_cancelled_erasure pointed the tried letter at the replacement address
        erasure = self._letter("erasure_objection", "BR-ABCDEFGH-10", ACCESS_REF, state="cancelled")
        self.conn.execute("UPDATE requests SET state_reason = 'send gate: invented', attempts = 1 WHERE id = ?",
                          (erasure["id"],))
        self.conn.execute("UPDATE broker_contacts SET status = 'replaced' WHERE id = ?", (self.old_contact,))
        new_id = self._contact(self.NEW, "dpo_email")
        followup._replan_gate_cancelled_erasure(self.conn, self._case_now(), {"id": new_id})
        row = self._rows("SELECT * FROM requests WHERE id = ?", erasure["id"])[0]
        self.assertEqual((row["state"], row["contact_id"]), ("planned", self.old_contact))
        # control inside the test: a letter never tried takes the active address, as before
        self.conn.execute("UPDATE requests SET state = 'cancelled', state_reason = 'send gate: invented', attempts = 0 "
                          "WHERE id = ?", (erasure["id"],))
        followup._replan_gate_cancelled_erasure(self.conn, self._case_now(), {"id": new_id})
        self.assertEqual(self._rows("SELECT contact_id FROM requests WHERE id = ?", erasure["id"])[0][0], new_id)

    def test_r_unchanged_a_reminder_never_tried_goes_to_the_new_address(self):
        # Control (green on R47 too): a reminder that was only planned and drafted, never tried at any address, is no
        # re-send: it is readdressed and stays sendable, with no task
        reminder = self._letter("reminder", "BR-ABCDEFGH-09", ACCESS_REF, state="drafted")
        self.conn.execute("UPDATE broker_contacts SET status = 'replaced' WHERE id = ?", (self.old_contact,))
        new_id = self._contact(self.NEW, "dpo_email")
        with mock.patch("brokerrights.drafting.render", return_value=("invented subject", "invented body")):
            self.assertEqual(self._check(reminder, dry=False), "readdressed")
        row = self._rows("SELECT * FROM requests WHERE id = ?", reminder["id"])[0]
        self.assertEqual((row["state"], row["contact_id"]), ("drafted", new_id))
        self.assertEqual(self._tasks("new_address"), [])

    # -- the five sequences, end to end ----------------------------------------------------------------------------------
    def _replay(self, name):
        from tests import model_invariants as model
        slugs, events = R47_SEQUENCES[name]
        found = model.play(slugs, events, round18=True)
        self.assertIsNone(found, f"{name}: {found}")

    def test_h_20872_i11(self):
        self._replay("20872-I11")

    def test_i_21444_i28(self):
        self._replay("21444-I28")

    def test_j_21537_i11(self):
        self._replay("21537-I11")

    def test_k_22535_i28(self):
        self._replay("22535-I28")

    def test_l_22827_i33(self):
        self._replay("22827-I33")


def agentview_human_only():
    from brokerrights import agentview
    return agentview.HUMAN_ONLY
