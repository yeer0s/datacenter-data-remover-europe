"""Tests for FIX72: the model test harness (``tests/model_invariants.py``) runs, and its checks bite."""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import model_invariants as model

DAY = _dt.date(2027, 4, 10)


class ModelHarness(unittest.TestCase):
    def test_the_generator_is_deterministic_and_covers_every_event_kind(self):
        self.assertEqual(model.generate(7), model.generate(7))
        self.assertNotEqual(model.generate(7)["events"], model.generate(8)["events"])
        kinds = set()
        for seed in range(1, 60):
            seq = model.generate(seed)
            self.assertLessEqual(len(seq["events"]), model.DEFAULT_MAX_STEPS + 2)
            self.assertTrue(1 <= len(seq["brokers"]) <= 3)
            kinds.update(event[0] for event in seq["events"])
        wanted = {name for name, _weight in model.EVENT_WEIGHTS}
        self.assertEqual(wanted - kinds, set())
        replies = {event[2] for seed in range(1, 60) for event in model.generate(seed)["events"]
                   if event[0] == "reply"}
        self.assertEqual(replies, set(model.REPLY_FIXTURE))

    def test_five_seeds_run_in_report_mode_and_leave_the_environment_alone(self):
        before = {key: os.environ.get(key) for key in model._ENV_KEYS}
        summary = model.run(5, 1, 12)
        self.assertEqual(summary["sequences"], 5)
        self.assertGreater(summary["steps"], 20)
        self.assertEqual(before, {key: os.environ.get(key) for key in model._ENV_KEYS})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = model.main(["--seeds", "5", "--base-seed", "1", "--max-steps", "12", "--report"])
        self.assertEqual(code, 0)
        self.assertIn("model_invariants: 5 sequences from seed 1", out.getvalue())
        self.assertIn("violations:", out.getvalue())

    def test_a_violation_exits_1_without_report_and_0_with_it(self):
        found = {"sequences": 1, "base_seed": 1, "steps": 3, "skipped_events": 0,
                 "by_invariant": {"I3": 1},
                 "violations": [{"seed": 1, "invariant": "I3", "step": 2, "detail": "x",
                                 "brokers": ["pt-people"], "events": [["run_real"]]}]}
        with mock.patch.object(model, "run", return_value=found):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(model.main(["--seeds", "1"]), 1)
                self.assertEqual(model.main(["--seeds", "1", "--report"]), 0)
        self.assertIn("I3 x1", out.getvalue())
        self.assertIn("shortest sequence", out.getvalue())

    def test_i1_flags_a_letter_on_a_closed_case(self):
        self.assertEqual(model.check_i1({"BR-AAAAAAAA"}, ["BR-AAAAAAAA", "BR-BBBBBBBB"]),
                         ["BR-AAAAAAAA"])
        self.assertEqual(model.check_i1({"BR-AAAAAAAA"}, ["BR-BBBBBBBB"]), [])
        for stage in ("closed_no_data", "closed_claimed_erased", "closed_by_human", "complaint_filed"):
            self.assertTrue(model.is_closed(stage), stage)
        for stage in ("access_sent", "escalation_ready", "erasure_sent", "awaiting_human"):
            self.assertFalse(model.is_closed(stage), stage)

    def test_i3_flags_a_closed_stage_that_changed(self):
        self.assertEqual(model.check_i3({"BR-A": "closed_no_data"}, {"BR-A": "closed_by_human"}),
                         ["BR-A"])
        self.assertEqual(model.check_i3({"BR-A": "complaint_filed"}, {"BR-A": "access_sent"}),
                         ["BR-A"])
        self.assertEqual(model.check_i3({"BR-A": "closed_no_data"}, {"BR-A": "closed_no_data"}), [])
        self.assertEqual(model.check_i3({"BR-A": "access_sent"}, {"BR-A": "closed_by_human"}), [])

    def test_i6_flags_a_second_reminder_for_one_request(self):
        two = [("BR-A", "BR-A-01", "sent"), ("BR-A", "BR-A-01", "planned")]
        self.assertEqual(model.check_i6(two), ["BR-A/BR-A-01"])
        self.assertEqual(model.check_i6([("BR-A", "BR-A-01", "sent"), ("BR-A", "BR-A-01", "cancelled")]), [])
        self.assertEqual(model.check_i6([("BR-A", "BR-A-01", "sent"), ("BR-A", "BR-A-02", "sent")]), [])

    def test_i2_flags_a_silence_letter_before_the_valid_date_plus_grace(self):
        due = _dt.date(2027, 4, 5)
        early = {"ref": "BR-A-02", "sent_on": due + _dt.timedelta(days=2), "valid_due": due, "paused": False}
        late = dict(early, ref="BR-A-03", sent_on=due + _dt.timedelta(days=3))
        paused = dict(late, ref="BR-A-04", paused=True)
        undated = dict(late, ref="BR-A-05", valid_due=None)
        self.assertEqual(model.check_i2([early, late, paused, undated]),
                         ["BR-A-02", "BR-A-04", "BR-A-05"])

    def test_i5_flags_a_silent_case_and_a_wrong_health_finding(self):
        quiet = {"ref": "BR-A", "stage": "access_sent", "paused": False, "open_deadline": False,
                 "pending": False, "open_task": False, "held": False}
        covered = dict(quiet, ref="BR-B", open_deadline=True)
        self.assertEqual(model.check_i5([quiet, covered], 1), ["silent case BR-A"])
        self.assertTrue(model.check_i5([quiet, covered], 0))  # H023 stays silent on a silent case
        self.assertTrue(model.check_i5([covered], 1))  # H023 fires on a healthy state
        self.assertEqual(model.check_i5([covered, dict(quiet, ref="BR-C", held=True)], 0), [])

    def test_i8_flags_a_stage_write_outside_the_one_setter(self):
        setter = "\n".join(["def _set_case(sets):", '    sets.append("stage = ?")', ""])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "followup.py").write_text(setter, encoding="utf-8")
            self.assertEqual(model.check_i8(root), [])
            (root / "mailer.py").write_text("\n".join([
                "X = 1",
                'conn.execute("UPDATE cases SET stage = ?, updated_at = ? WHERE id = ?")',
                'conn.execute("UPDATE cases SET paused_at = ? WHERE stage = ?")', ""]), encoding="utf-8")
            self.assertEqual(model.check_i8(root), ["mailer.py:2"])
            (root / "followup.py").write_text("def other():\n    pass\n", encoding="utf-8")
            self.assertIn("the setter _set_case was not found", model.check_i8(root))
        self.assertNotIn("the setter _set_case was not found", model.check_i8())

    def test_i9_flags_a_sentence_that_names_no_request_or_a_met_without_its_reply(self):
        fine = {"ref": "BR-A-01", "named": True, "said": "met", "reply_for_request": True}
        other = dict(fine, ref="BR-A-02", reply_for_request=False)
        unnamed = dict(fine, ref="BR-A-03", named=False, said=None)
        missed = dict(fine, ref="BR-A-04", said="missed", reply_for_request=False)
        self.assertEqual(model.check_i9([fine, other, unnamed, missed]),
                         ["BR-A-02: said met, but no reply to that request arrived in time",
                          "BR-A-03: no sentence names the request"])

    def test_i10_flags_a_pause_ended_by_a_more_info_task_that_predates_it(self):
        pause = _dt.date(2027, 4, 5)
        base = {"since": pause, "id_reply_sent": False, "task_days": [_dt.date(2027, 3, 1)]}
        self.assertEqual(model.check_i10({1: base}), [1])
        self.assertEqual(model.check_i10({1: dict(base, task_days=[pause])}), [])
        self.assertEqual(model.check_i10({1: dict(base, id_reply_sent=True)}), [])
        self.assertEqual(model.check_i10({1: dict(base, task_days=[])}), [])
        self.assertEqual(model.check_i10({1: dict(base, task_days=[_dt.date(2027, 3, 1), pause])}), [])

    def test_every_fixed_round_12_sequence_runs_and_its_key_events_apply(self):
        summary = model.run(0, 1, fixed=True)
        self.assertEqual(summary["fixed_sequences"], len(model.FIXED_SEQUENCES))
        self.assertGreaterEqual(len(model.FIXED_SEQUENCES), 13)
        self.assertEqual(summary["unreached"], [])
        self.assertEqual(model.run(0, 1, fixed=False)["fixed_sequences"], 0)


class KnownFindings(unittest.TestCase):
    """FIX78: the model sees the four findings the reviewers reproduced (still report mode).

    The tests marked ``FLIP-IN-FIX77`` assert the violation against the product as it stands; the
    last step of the round turns them into "no violation" once the product is fixed.
    """

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, known=True)

    def _fired(self, invariant):
        mine = [item for item in self.summary["known_findings"] if item["invariant"] == invariant]
        self.assertTrue(mine, invariant)
        return mine

    def test_i1_fires_on_a_real_send_to_a_closed_case(self):
        # Flipped in FIX69 (the stage guard): a reply to a closed case sends nothing, no sequence fires
        mine = self._fired("I1")
        self.assertEqual(len(mine), 3)  # complaint_filed, closed_no_data, closed_claimed_erased
        for item in mine:
            self.assertFalse(item["fires"], item["name"])
            self.assertNotIn("I1: letter sent on closed case", item["detail"])

    def test_i2_fires_on_a_silence_letter_after_a_late_reviewed_extension_notice(self):
        # Flipped in FIX70 (the send gate): the silence letter waits for the extended date
        (item,) = self._fired("I2")
        self.assertFalse(item["fires"], item["name"])
        self.assertNotIn("I2: silence letter before the valid date plus grace", item["detail"])

    def test_i9_fires_when_a_late_reply_to_the_access_request_marks_the_erasure_deadline_met(self):
        # Flipped in FIX73: replies are attributed per request, so only a reply to the erasure
        # request meets its deadline
        (item,) = self._fired("I9")
        self.assertFalse(item["fires"], item["name"])
        self.assertNotIn("said met, but no reply to that request arrived in time", item["detail"])

    def test_the_known_findings_line_says_which_invariants_fire(self):
        line = model.known_findings_line(self.summary["known_findings"])
        self.assertTrue(line.startswith("known findings: I1 does not fire, I2 does not fire, "), line)
        self.assertIn("I9 does not fire", line)
        mixed = [{"invariant": "I1", "fires": True}, {"invariant": "I1", "fires": False},
                 {"invariant": "I2", "fires": False}, {"invariant": "I10", "fires": True}]
        self.assertEqual(model.known_findings_line(mixed),
                         "known findings: I1 fires in 1 of 2 sequences, I2 does not fire, I10 fires")

    def test_the_case_ref_comes_from_the_request_ref_in_the_subject(self):
        # the Subject holds [BR-XXXXXXXX-NN] (the request ref); the model looked for [BR-XXXXXXXX]
        # and never matched, so I1 could not fire (FIX78)
        raw = b"Subject: =?utf-8?q?Oposi=C3=A7=C3=A3o?= [BR-ABCDEFGH-02]\r\n\r\nBR-ZZZZZZZZ-01\r\n"
        self.assertEqual(model._case_ref_of(raw), "BR-ABCDEFGH")
        self.assertEqual(model._case_ref_of(b"Subject: no ref here\r\n"), "")

    def test_the_expensive_invariants_run_every_fifth_step_and_at_the_end(self):
        runner = model.Runner.__new__(model.Runner)
        runner.every, runner.last = 5, 11
        self.assertEqual([step for step in range(12) if runner._deep(step)], [4, 9, 11])
        runner.every = 1
        self.assertTrue(all(runner._deep(step) for step in range(12)))

    def test_progress_is_reported_every_so_many_sequences(self):
        lines = []
        with mock.patch.object(model, "PROGRESS_EVERY", 2):
            model.run(3, 1, 6, fixed=False, progress=lines.append)
        self.assertEqual(len(lines), 2)  # after sequence 2 and at the end (3)
        self.assertIn("2/3 sequences", lines[0])
        self.assertIn("3/3 sequences", lines[1])

    # -- I4: the product no longer shows the review's case, so the invariant is proved on a hand-built state
    def _check_pack(self, text_outcome, csv_outcome, reply_class=None, reply_day="2027-03-20"):
        import sqlite3
        from brokerrights import complaints, drafting
        ref, due = "BR-ABCDEFGH-01", _dt.date(2027, 4, 1)
        words = complaints._FACT["en"]
        label = complaints._DEADLINE_LABEL["en"]["statutory_response"]
        line = words["deadline"].format(ref=ref, kind=label, due=drafting.format_date(due, "en"),
                                        outcome=words[text_outcome])
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE requests (id INTEGER, ref TEXT)")
        conn.execute("CREATE TABLE messages (direction TEXT, request_id INTEGER, needs_review INTEGER, "
                     "classification TEXT, received_at TEXT)")
        conn.execute("INSERT INTO requests VALUES (1, ?)", (ref,))
        if reply_class:
            conn.execute("INSERT INTO messages VALUES ('in', 1, 0, ?, ?)",
                         (reply_class, reply_day + "T12:00:00Z"))
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp)
            (pack / "complaint.txt").write_text("The facts:\n\n- " + line + "\n", encoding="utf-8")
            (pack / "timeline.csv").write_text(
                "date,direction,kind,ref,class,detail\n"
                f"{due.isoformat()},deadline,statutory_response,{ref},,due {due.isoformat()}; {csv_outcome}\n",
                encoding="utf-8")
            return model.Runner.__new__(model.Runner)._pack_problems(conn, pack)

    def test_i4_flags_a_text_that_disagrees_with_the_timeline_or_with_a_reply_in_time(self):
        problems = self._check_pack("missed", "open")
        self.assertEqual([name for name, _text in problems], ["I4"])
        self.assertIn("timeline says open", problems[0][1])
        problems = self._check_pack("missed", "missed", reply_class="refused")
        self.assertEqual([name for name, _text in problems], ["I4"])
        self.assertIn("a reviewed substantive reply arrived in time", problems[0][1])
        # controls: text and timeline agree, and the reply in time is what makes it "met"
        self.assertEqual(self._check_pack("met", "met", reply_class="refused"), [])
        self.assertEqual(self._check_pack("missed", "missed", reply_class="refused", reply_day="2027-04-20"), [])
        # a met sentence with no reply to that request is an I9 finding
        self.assertEqual([name for name, _text in self._check_pack("met", "met")], ["I9"])


if __name__ == "__main__":
    unittest.main()
