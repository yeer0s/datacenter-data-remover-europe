"""Tests for FIX72: the model test harness (``tests/model_invariants.py``) runs, and its checks bite."""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import itertools
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from brokerrights import db, followup, mailer, routine, util
from tests import helpers
from tests import model_invariants as model
from tests import test_wp13_followup as wp13

DAY = _dt.date(2027, 4, 10)


class ModelHarness(unittest.TestCase):
    def test_the_generator_is_deterministic_and_covers_every_event_kind(self):
        self.assertEqual(model.generate(7), model.generate(7))
        self.assertNotEqual(model.generate(7)["events"], model.generate(8)["events"])
        kinds = set()
        for seed in range(1, 60):
            seq = model.generate(seed)
            self.assertLessEqual(len(seq["events"]), model.DEFAULT_MAX_STEPS + 5)  # FIX175, R42: the late stream adds up to three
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
        # FIX89: the reply attribution reads the case, the send time and the parent of each request
        conn.execute("CREATE TABLE requests (id INTEGER, ref TEXT, case_id INTEGER, sent_at TEXT, "
                     "parent_ref TEXT, kind TEXT)")
        conn.execute("CREATE TABLE messages (direction TEXT, case_id INTEGER, request_id INTEGER, "
                     "needs_review INTEGER, classification TEXT, received_at TEXT)")
        conn.execute("INSERT INTO requests VALUES (1, ?, 1, '2027-03-01T12:00:00Z', '', 'access')", (ref,))
        if reply_class:
            conn.execute("INSERT INTO messages VALUES ('in', 1, 1, 0, ?, ?)",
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


class Round13Checks(unittest.TestCase):
    """FIX79: the model goes deeper and is less polite (I11, I4 dates, unlinked replies, refusals)."""

    def test_i11_flags_an_open_case_with_no_outcome_even_when_only_h023_sees_it(self):
        stuck = {"ref": "BR-A", "stage": "access_sent", "paused": False, "pending": False,
                 "open_task": False, "has_pack": False}
        self.assertEqual(len(model.check_i11([stuck])), 1)
        self.assertIn("H023", model.check_i11([stuck], health_silent=1)[0])
        for name, change in (("closed", {"stage": "closed_no_data"}), ("filed", {"stage": "complaint_filed"}),
                             ("paused", {"paused": True}), ("a letter pending", {"pending": True}),
                             ("an open task", {"open_task": True}),
                             ("a pack", {"stage": "escalation_ready", "has_pack": True})):
            self.assertEqual(model.check_i11([dict(stuck, **change)]), [], name)
        # escalation_ready without a pack or task is not an outcome
        self.assertEqual(len(model.check_i11([dict(stuck, stage="escalation_ready")])), 1)

    def test_i4_flags_an_ended_on_date_after_the_texts_own_date(self):
        day = _dt.date(2027, 4, 10)
        line = "The time limit for BR-A-01 (access) ended on 20 April 2027; no reply."
        bad = model.check_i4_ended([("BR-A-01", _dt.date(2027, 4, 20), day, line)])
        self.assertEqual(len(bad), 1)
        self.assertIn("after the text's own date", bad[0])
        self.assertEqual(model.check_i4_ended([("BR-A-01", day, day, line)]), [])
        # a sentence that does not say "ended on" is not this check's business
        self.assertEqual(model.check_i4_ended([("BR-A-01", _dt.date(2027, 4, 20), day, "it ends later")]), [])
        pt = "O prazo do pedido BR-A-01 (acesso) terminou em 20 de abril de 2027; sem resposta."
        self.assertEqual(len(model.check_i4_ended([("BR-A-01", _dt.date(2027, 4, 20), day, pt)])), 1)

    def test_i4_flags_met_without_a_substantive_reply_dated_in_time(self):
        due = _dt.date(2027, 4, 1)
        self.assertEqual(len(model.check_i4_met([("BR-A-01", due, "met", [])])), 1)
        self.assertEqual(len(model.check_i4_met([("BR-A-01", due, "met", [_dt.date(2027, 4, 2)])])), 1)
        self.assertEqual(model.check_i4_met([("BR-A-01", due, "met", [_dt.date(2027, 4, 2), due])]), [])
        self.assertEqual(model.check_i4_met([("BR-A-01", due, "missed", [])]), [])

    def test_a_kind_refused_every_time_is_a_failure_but_a_rare_one_is_not(self):
        table = {"resume": [14, 14], "review": [17, 14], "unknown_confirm": [3, 3], "run_real": [90, 0]}
        self.assertEqual(model.refusal_failures(table), ["resume"])
        self.assertEqual(model.refusal_failures(table, min_tries=3), ["resume", "unknown_confirm"])

    def test_a_run_reports_refusals_per_event_kind_and_fails_on_a_kind_always_refused(self):
        summary = model.run(3, 1, 8, fixed=False)
        self.assertEqual(summary["refusals"]["run_real"][1], 0)
        self.assertGreater(summary["refusals"]["run_real"][0], 3)
        with mock.patch.object(model, "refusal_failures", return_value=["resume"]):
            failed = model.run(1, 1, 4, fixed=False)
        self.assertEqual(failed["by_invariant"].get("R1"), 1)
        self.assertIn("resume", failed["violations"][-1]["detail"])

    def test_the_generator_makes_unlinked_replies_late_reviews_and_early_replies(self):
        replies = [event for seed in range(1, 300) for event in model.generate(seed, 12)["events"]
                   if event[0] in ("reply", "reply_erasure")]
        self.assertEqual({event[3] for event in replies}, {"linked", "ref", "domain"})
        late = early = added = 0
        for seed in range(1, 300):
            full = model.generate(seed, 12)["events"]
            # R31 (part 3.2): judged on the drawn sequence; _late_events may add up to 3 LATE_KINDS events after the draw (R42)
            events = [event for event in full if event[0] not in model.LATE_KINDS]
            added = max(added, len(full) - len(events))
            self.assertLessEqual(len(events), 14)
            if events[1][0] == "reply":  # a reply right after the first run, before any later letter
                early += 1
            late += sum(1 for a, b in zip(events, events[1:]) if a[0] == "time" and b[0] == "review")
        self.assertLessEqual(added, 3)  # R42: info_after_id is the third late event
        self.assertGreater(early, 5)
        self.assertGreater(late, 2)

    def test_unlink_fixture_drops_the_threading_and_names_the_case_or_nothing(self):
        raw = (model.REPLIES / "data_provided_en_csv.eml").read_bytes()
        by_ref = model.unlink_fixture(raw, "BR-ABCDEFGH")
        self.assertNotIn(b"In-Reply-To", by_ref)
        self.assertNotIn(b"References:", by_ref)
        self.assertNotIn(model.helpers.FIXTURE_PLACEHOLDER_ID.encode(), by_ref)
        self.assertIn(b"Subject: Re: Data access request [BR-ABCDEFGH]", by_ref)
        by_domain = model.unlink_fixture(raw)
        self.assertNotIn(b"[BR-", by_domain)
        self.assertNotIn(b"In-Reply-To", by_domain)
        self.assertIn(b"From: Privacy Team <privacy@pt-people.example>", by_domain)

    def test_every_sequence_ends_with_a_drain_past_every_date(self):
        self.assertEqual(model.DRAIN[0], ("enable_all",))
        self.assertGreaterEqual(sum(event[1] for event in model.DRAIN if event[0] == "time"), 200)
        self.assertEqual(model.DRAIN[-1], ("run_real",))

    def test_the_sequences_that_hit_the_replies_apply_with_every_link_mode(self):
        """An unlinked reply really reaches the product with the match the mode names."""
        seen = {}
        original = model.Runner.check_state

        def spy(self, step):
            original(self, step)
            conn = self._conn()
            try:
                for row in conn.execute("SELECT match_method FROM messages WHERE direction = 'in'"):
                    seen[row[0]] = seen.get(row[0], 0) + 1
            finally:
                conn.close()
        # a class that leaves the case open, so each reply still finds an open case to match
        events = [("run_real",), ("reply", 0, "other", "linked"), ("run_real",),
                  ("reply", 0, "other", "ref"), ("run_real",), ("reply", 0, "other", "domain"),
                  ("run_real",)]
        with mock.patch.object(model.Runner, "check_state", spy), \
                mock.patch.object(model, "KNOWN_FINDINGS", [("I1", "link modes", ["pt-people"], events)]):
            model.run(0, 1, fixed=False, known=True)
        for method in ("in_reply_to", "ref_and_domain", "domain_only"):
            self.assertIn(method, seen)


class Round13Findings(unittest.TestCase):
    """FIX79: the Codex experiments, as fixed sequences.  Since FIX89 none fires against the product.

    The third experiment (an extension notice received in time but
    reviewed after the reminder) does not stall the case in the model: it runs as a fixed regression
    sequence (``FIXED_SEQUENCES``) and must stay clean.
    """

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round13=True)

    def _item(self, invariant):
        (item,) = [i for i in self.summary["round13_findings"] if i["invariant"] == invariant]
        return item

    def test_unlinked_data_provided_before_the_erasure_request_no_longer_marks_it_met(self):
        # flipped in FIX81: the effect attributes the reply by date, like _substantive_replies
        item = self._item("I9")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_erasure_planned_on_silence_then_a_late_data_provided_leaves_a_silent_case(self):
        # flipped in FIX89: a letter whose last allowed attempt tempfails opens a dead_address task
        item = self._item("I5")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_the_late_reviewed_extension_notice_runs_as_a_clean_fixed_sequence(self):
        names = [name for name, _brokers, _events, _must in model.FIXED_SEQUENCES]
        self.assertIn("reminder sent, then the extension notice received in time but reviewed late", names)
        self.assertEqual(len(self.summary["round13_findings"]), 2)


class Fix88Checks(unittest.TestCase):
    """FIX88: seeded mid-life states, the table of legal human acts, reach statistics, I12, I5 and the person."""

    def test_the_table_of_legal_human_acts(self):
        facts = {"stage": "access_sent", "paused": False, "ready_pack": None, "open_draft": False}

        def legal(kind, **change):
            return model.human_act_legal(kind, dict(facts, **change))
        # close: any stage that is not closed_*, a filed complaint included
        for stage in ("new", "access_sent", "escalation_ready", "erasure_queued", "needs_address",
                      "complaint_filed"):
            self.assertTrue(legal("close", stage=stage), stage)
        for stage in ("closed_by_human", "closed_no_data", "closed_claimed_erased"):
            self.assertFalse(legal("close", stage=stage), stage)
        # record a filed complaint: whenever a pack waits, on any stage
        self.assertFalse(legal("complaint_filed"))
        for stage in ("escalation_ready", "closed_by_human", "complaint_filed", "access_sent"):
            self.assertTrue(legal("complaint_filed", ready_pack="/x/BR-A", stage=stage), stage)
        # release a held erasure: an open draft task on an open case
        self.assertFalse(legal("release_erasure"))
        self.assertTrue(legal("release_erasure", open_draft=True, stage="escalation_ready"))
        self.assertFalse(legal("release_erasure", open_draft=True, stage="closed_by_human"))
        # resume: a paused open case
        self.assertFalse(legal("resume"))
        self.assertTrue(legal("resume", paused=True))
        self.assertFalse(legal("resume", paused=True, stage="complaint_filed"))
        self.assertTrue(legal("cancel_pending", stage="complaint_filed"))
        with self.assertRaises(ValueError):
            model.human_act_legal("explode", facts)
        self.assertEqual(set(model.HUMAN_KINDS), {"close", "cancel_pending", "resume", "complaint_filed",
                                                  "release_erasure"})

    def test_i5_does_not_count_the_silence_the_person_caused_with_cancel_pending(self):
        quiet = {"ref": "BR-A", "stage": "access_sent", "paused": False, "open_deadline": False,
                 "pending": False, "open_task": False, "held": False}
        other = dict(quiet, ref="BR-B")
        self.assertEqual(model.check_i5([quiet], 1), ["silent case BR-A"])
        self.assertEqual(model.check_i5([quiet], 1, ["BR-A"]), [])  # H023 fires on it, and that is fine
        self.assertEqual(model.check_i5([quiet], 0, ["BR-A"]), [])
        # a second, product-made silent case is still reported, and H023 must count it
        self.assertEqual(model.check_i5([quiet, other], 2, ["BR-A"]), ["silent case BR-B"])
        self.assertTrue(model.check_i5([quiet, other], 1, ["BR-A"]))  # H023 silent on BR-B

    def test_i12_flags_an_erasure_a_reply_justified_that_never_left(self):
        base = {"ref": "BR-A", "stage": "erasure_queued", "paused": False, "erasure_owed": True,
                "erasure_state": "sent", "open_task": False}
        self.assertEqual(model.check_i12([base]), [])
        for state in (None, "planned", "failed", "drafted"):
            found = model.check_i12([dict(base, erasure_state=state)])
            self.assertEqual(len(found), 1, state)
            self.assertIn("erasure letter is " + (state or "missing"), found[0])
        for name, change in (("closed", {"stage": "closed_by_human"}), ("filed", {"stage": "complaint_filed"}),
                             ("paused", {"paused": True}), ("a held draft", {"open_task": True}),
                             ("nothing owed", {"erasure_owed": False})):
            self.assertEqual(model.check_i12([dict(base, erasure_state="planned", **change)]), [], name)

    def test_reach_failures_name_the_key_states_under_two_percent(self):
        counts = {key: 10 for key in model.KEY_STATES}
        self.assertEqual(model.reach_failures(counts, 100), [])
        counts["extension"], counts["gate_cancellation"] = 1, 2
        self.assertEqual(model.reach_failures(counts, 100), ["extension (1 of 100)"])  # 2 of 100 is 2%
        del counts["erasure_held"]
        self.assertEqual(model.reach_failures(counts, 100),
                         ["extension (1 of 100)", "erasure_held (0 of 100)"])
        self.assertEqual(model.reach_failures({}, 0), [])
        line = model.reach_line(counts, 100)
        self.assertTrue(line.startswith("REACH STATISTICS (100 sequences): reminder_sent 10 (10.0%)"), line)
        self.assertIn("erasure_held 0 (0.0%)", line)

    def test_at_least_four_in_ten_sequences_start_from_a_mid_life_state(self):
        starts = {}
        drafts = 0
        kinds = set()
        added = 0
        for seed in range(1, 301):
            seq = model.generate(seed, 12)
            # R31 (part 3.2): judged on the drawn sequence; _late_events may add up to 3 LATE_KINDS events after the draw (R42)
            events = [event for event in seq["events"] if event[0] not in model.LATE_KINDS]
            added = max(added, len(seq["events"]) - len(events))
            self.assertLessEqual(len(events), 14)
            kinds.update(event[0] for event in events)
            drafts += bool(seq["draft"])
            # the longest seeded prefix the sequence starts with (reminder_sent is a prefix of escalated)
            matches = [(len(prefix), name) for name, (prefix, draft) in model.SEEDED_STATES.items()
                       if events[:len(prefix)] == prefix and seq["draft"] == draft]
            if matches:
                name = max(matches)[1]
                starts[name] = starts.get(name, 0) + 1
        self.assertLessEqual(added, 3)  # R42: info_after_id is the third late event
        self.assertGreaterEqual(sum(starts.values()), 120, starts)  # 40% of 300
        self.assertEqual(set(starts), set(model.SEEDED_STATES), starts)
        self.assertGreater(drafts, 20)  # draft mode: the held erasure
        self.assertTrue({"reply_reminder", "release_erasure"} <= kinds, kinds)
        # a seeded sequence leads with an address-bearing broker, and the others sort after it
        for seed in range(1, 80):
            seq = model.generate(seed, 12)
            if seq["events"][:3] == [("run_real",), ("time", 34), ("run_real",)]:
                lead = model.BROKERS[seq["brokers"][0]]
                self.assertTrue(all(model.BROKERS[slug] > lead for slug in seq["brokers"][1:]), seq["brokers"])

    def test_every_seeded_state_reaches_the_key_state_it_is_named_for(self):
        """The seeds really build the state (a prefix that did not would only look like coverage)."""
        wanted = {"reminder_sent": "reminder_sent", "escalated": "escalated", "pack_ready": "pack_ready",
                  "filed": "complaint_filed", "extension_accepted": "extension",
                  "gate_cancelled": "gate_cancellation", "erasure_held": "erasure_held"}
        for name, key in wanted.items():
            prefix, draft = model.SEEDED_STATES[name]
            reached = {}

            def probe(runner, step, event, reached=reached):
                if step == runner.reach_at:
                    conn = runner._conn()
                    try:
                        reached["now"] = runner._reach(conn)
                    finally:
                        conn.close()
            model.play(["pt-people"], prefix, probe, draft)
            self.assertIn(key, reached.get("now", set()), f"{name}: {reached.get('now')}")

    def test_a_run_counts_the_reach_of_its_random_sequences(self):
        summary = model.run(4, 1, 12, fixed=False, reach_check=False)
        self.assertEqual(summary["reach_total"], 4)
        self.assertTrue(set(summary["reach"]) <= set(model.KEY_STATES))
        self.assertGreater(sum(summary["reach"].values()), 0)
        # R3 is judged from REACH_MIN_SEQUENCES sequences on, and only when asked
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 3), \
                mock.patch.object(model, "reach_failures", return_value=["extension (0 of 4)"]):
            judged = model.run(4, 1, 12, fixed=False)
            skipped = model.run(4, 1, 12, fixed=False, reach_check=False)
        self.assertEqual(judged["by_invariant"].get("R3"), 1)
        self.assertIn("extension (0 of 4)", [v for v in judged["violations"] if v["invariant"] == "R3"][0]["detail"])
        self.assertNotIn("R3", skipped["by_invariant"])

    def test_the_command_prints_the_reach_statistics_and_the_fix88_findings(self):
        out = io.StringIO()
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 1000), contextlib.redirect_stdout(out):
            code = model.main(["--seeds", "2", "--base-seed", "1", "--max-steps", "8", "--report"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("REACH STATISTICS (2 sequences): reminder_sent", text)
        self.assertIn("FIX88: R2 does NOT fire", text)  # FIX85: closing a filed case works


class Fix88Findings(unittest.TestCase):
    """FIX88: the human-act and extension findings; since FIX89 none fires against the product.

    The two R2 tests are "no violation" because the person can record a filed complaint on a closed case
    and close a case whose complaint was filed.  The I5 test is "no violation" because the product keeps
    following up a case whose reminder was sent before the extension notice was reviewed.
    """

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, fix88=True)

    def _items(self, invariant):
        found = [i for i in self.summary["fix88_findings"] if i["invariant"] == invariant]
        self.assertTrue(found, invariant)
        return found

    def test_a_legal_human_act_the_product_refuses_is_r2(self):
        items = self._items("R2")
        self.assertEqual(len(items), 2)
        # FIX84 done: recording a filed complaint on a closed case now works, so the first no longer fires
        self.assertFalse(items[0]["fires"], items[0])
        # FIX85 done: a person may close a filed case (one open-case predicate), so neither fires
        self.assertFalse(items[1]["fires"], items[1])

    def test_the_third_codex_scenario_is_seen_by_i5_though_i2_cannot_see_it(self):
        # FLIP-IN-FIX80 (done): a sent reminder, then the extension notice reviewed late; the window is
        # re-dated, the case is followed up, and I5 no longer fires
        (item,) = self._items("I5")
        self.assertFalse(item["fires"], item)
        i2 = [i for i in model.KNOWN_FINDINGS if i[0] == "I2"][0]
        self.assertEqual(i2[3], [i for i in model.FIX88_FINDINGS if i[0] == "I5"][0][3])


class HumanActs(unittest.TestCase):
    """FIX88 (3): a human command that is legal in the state succeeds (no R2) and does its work."""

    def _play(self, events, draft=False, slugs=("pt-people",), probe=None):
        found = model.play(list(slugs), events, probe, draft)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_close_on_an_open_stage_closes_the_case(self):
        seen = {}

        def probe(runner, step, event):
            if event == ("close", 0):
                conn = runner._conn()
                try:
                    seen[step] = [c["stage"] for c in runner._cases(conn)]
                finally:
                    conn.close()
        self._play([("run_real",), ("close", 0), ("run_real",)], probe=probe)
        self.assertEqual(list(seen.values()), [["closed_by_human"]])
        seen.clear()
        self._play(model._ESCALATE + [("close", 0), ("run_real",)], probe=probe)  # a pack waits
        self.assertEqual(list(seen.values()), [["closed_by_human"]])

    def test_release_erasure_on_a_held_draft_queues_the_letter_and_the_next_run_sends_it(self):
        seen = {}

        def probe(runner, step, event):
            if event == ("run_real",):
                conn = runner._conn()
                try:
                    seen["erasure"] = [r["state"] for r in conn.execute(
                        "SELECT state FROM requests WHERE kind = 'erasure_objection'")]
                    seen["draft_task"] = [r["status"] for r in conn.execute(
                        "SELECT status FROM human_tasks WHERE kind = 'erasure_draft'")]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",)]
        self._play(events + [("release_erasure", 0), ("run_real",)], draft=True, probe=probe)
        self.assertEqual(seen["erasure"], ["sent"])
        self.assertEqual(seen["draft_task"], ["done"])
        # held and not released, the draft waits: nothing was sent, and it is a task (I5, I11)
        seen.clear()
        self._play(events + [("run_real",)], draft=True, probe=probe)
        self.assertEqual(seen["erasure"], [])
        self.assertEqual(seen["draft_task"], ["open"])

    def test_resume_on_a_paused_case_and_cancel_pending_succeed(self):
        counted = {}

        def probe(runner, step, event):
            if event[0] in ("resume", "cancel_pending"):  # the probe runs after the event was counted
                counted[event[0]] = (runner.applied.get(event[0], 0), runner.refused.get(event[0], 0))
        self._play([("run_real",), ("scope", 0, 0), ("run_real",), ("resume", 0), ("cancel_pending", 0)],
                   probe=probe)
        self.assertEqual(counted, {"resume": (1, 0), "cancel_pending": (1, 0)})

    def test_a_refusal_of_an_illegal_act_is_not_a_finding(self):
        # close on a closed case, resume of a case that is not paused: the product is right to refuse
        self._play([("run_real",), ("close", 0), ("close", 0), ("resume", 0)])


class MutationKillers(unittest.TestCase):
    """FIX88: one test per product mutation of ``tools/mutate_check.py``.  Each passes on the product as it
    stands and FAILS, on an assertion, when its mutation is applied to a copy (``mutate_check`` proves it).
    """

    ACCESS = ("SELECT * FROM requests WHERE kind = 'access' ORDER BY id LIMIT 1")

    def _play(self, slugs, events, probe, draft=False):
        return model.play(slugs, events, probe, draft)

    def test_m1(self):
        """M1, the stage guard: a hard bounce that leaves a filed case without an address moves nothing."""
        found = self._play(["es-lists"], model._ESCALATE + [("complaint_filed", 0), ("reply", 0, "bounce"),
                                                           ("run_real",)], None)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_m2(self):
        """M2, the grace: a silence letter is early on the two days after the response date, ok on the third."""
        verdicts = []

        def probe(runner, step, event):
            if step == 0:
                conn = runner._conn()
                try:
                    parent = conn.execute(self.ACCESS).fetchone()
                    due = _dt.date.fromisoformat(conn.execute(
                        "SELECT due_date FROM deadlines WHERE request_id = ?", (parent["id"],)).fetchone()[0][:10])
                    verdicts.extend(followup.silence_verdict(conn, parent, due + _dt.timedelta(days=n))[0]
                                    for n in (0, 1, 2, 3))
                finally:
                    conn.close()
        self._play(["pt-people"], [("run_real",)], probe)
        self.assertEqual(verdicts, ["early", "early", "early", "ok"])

    def test_m2b(self):
        """M2b, the send gate is called on a real run: a reminder that waits for a retry is cancelled once the
        request is answered, and nothing goes out."""
        seen = {}

        def probe(runner, step, event):
            if step == 5:
                conn = runner._conn()
                try:
                    seen["reminder"] = [tuple(r) for r in conn.execute(
                        "SELECT state, state_reason FROM requests WHERE kind = 'reminder'")]
                    seen["mails"] = len(runner.server.messages) - runner.fake_mark
                finally:
                    conn.close()
        events = [("run_real",), ("time", 34), ("mailbox_down", 0), ("run_real",),
                  ("reply", 0, "data_provided"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        (state, reason), = seen["reminder"]
        self.assertEqual(state, "cancelled")
        self.assertTrue(reason.startswith("send gate: the request was answered"), reason)
        self.assertEqual(seen["mails"], 1)  # the access letter only: the reminder never left

    def test_m3(self):
        """M3, the window end: a late reply that names the case (no threading) answers the request that was
        current when it came, not the access request the erasure request had already replaced."""
        seen = {}

        def probe(runner, step, event):
            if step == len(model._ESCALATE) + 2:
                conn = runner._conn()
                try:
                    access = conn.execute(self.ACCESS).fetchone()
                    seen["data"] = conn.execute(
                        "SELECT COUNT(*) FROM messages WHERE direction = 'in' AND classification = "
                        "'data_provided' AND needs_review = 0 AND match_method = 'ref_and_domain'").fetchone()[0]
                    seen["access"] = followup._substantive_replies(conn, access["case_id"], access)
                finally:
                    conn.close()
        # a day later: a reply stamped in the second the erasure letter left belongs to the letter before it (m1, FIX104)
        self._play(["pt-people"], model._ESCALATE + [("time", 1), ("reply", 0, "data_provided", "ref"), ("run_real",)],
                   probe)
        self.assertEqual(seen["data"], 1)  # the reply really arrived, matched by case and domain
        self.assertEqual(seen["access"], [])

    def test_m3b(self):
        """M3b, a reply threaded to the access request answers it, even after the erasure request went out."""
        seen = {}

        def probe(runner, step, event):
            if step == len(model._ESCALATE) + 2:
                conn = runner._conn()
                try:
                    access = conn.execute(self.ACCESS).fetchone()
                    seen["access"] = followup._substantive_replies(conn, access["case_id"], access)
                finally:
                    conn.close()
        # a day later, so that the date alone would give the reply to the erasure letter (m1, FIX104)
        self._play(["pt-people"], model._ESCALATE + [("time", 1), ("reply", 0, "data_provided", "linked"),
                                                     ("run_real",)], probe)
        self.assertEqual(len(seen["access"]), 1)

    def test_m4(self):
        """M4, an accepted extension cancels the reminder that has not gone out, and says why."""
        seen = {}

        def probe(runner, step, event):
            if step == 8:
                conn = runner._conn()
                try:
                    seen["reminder"] = [tuple(r) for r in conn.execute(
                        "SELECT state, state_reason FROM requests WHERE kind = 'reminder'")]
                    seen["extended"] = conn.execute(
                        "SELECT COUNT(*) FROM deadlines WHERE kind = 'extended_response'").fetchone()[0]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 29), ("reply", 0, "extension", "linked"), ("run_real",),
                  ("mailbox_down", 0), ("time", 5), ("run_real",), ("review", 0, "extension"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        self.assertEqual(seen["extended"], 1)  # the notice was accepted
        (state, reason), = seen["reminder"]
        self.assertEqual(state, "cancelled")
        self.assertTrue(reason.startswith("send gate: an extension notice moved the response date"), reason)

    def test_m5(self):
        """M5 (FIX80), the re-date: a reminder that already went out keeps its one window, moved to the
        extended date plus the grace, when the extension notice is reviewed late."""
        seen = {}

        def probe(runner, step, event):
            if step == 8:
                conn = runner._conn()
                try:
                    seen["windows"] = [tuple(r) for r in conn.execute(
                        "SELECT d.due_date, d.status FROM deadlines d JOIN requests r ON r.id = d.request_id "
                        "WHERE d.kind = 'reminder_window' AND r.state = 'sent'")]
                    seen["extended"] = [r[0] for r in conn.execute(
                        "SELECT due_date FROM deadlines WHERE kind = 'extended_response' AND status != 'cancelled'")]
                finally:
                    conn.close()
        events = [x for x in model.FIX88_FINDINGS if x[0] == "I5"][0][3]
        found = self._play(["pt-people"], events, probe)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        (extended,) = seen["extended"]
        due = (_dt.date.fromisoformat(extended[:10]) + _dt.timedelta(days=followup._REMINDER_GRACE_DAYS))
        self.assertEqual(seen["windows"], [(due.isoformat(), "open")])

    def test_m6(self):
        """M6 (FIX82), the data-driven tag: an erasure letter planned on silence, then justified by a data
        reply, is not cancelled by the send gate as a silence letter; it is tried (and the mailbox is down)."""
        seen = {}

        def probe(runner, step, event):
            if step == 7:
                conn = runner._conn()
                try:
                    seen["erasure"] = [tuple(r) for r in conn.execute(
                        "SELECT state, state_reason FROM requests WHERE kind = 'erasure_objection'")]
                finally:
                    conn.close()
        # the reminder goes out, the mailbox goes down, the erasure letter (planned on silence) tempfails,
        # then the data reply to the access request arrives and the next run retries the letter
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("mailbox_down", 0),
                  ("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        self.assertEqual(seen["erasure"], [("failed", "tempfail 451")])

    def test_m7(self):
        """M7 (FIX84), the mark-filed allowance: the person can record a filed complaint on a case they
        closed by hand (R2 when the product refuses)."""
        found = self._play(["pt-people"], model._ESCALATE + [("close", 0), ("complaint_filed", 0),
                                                            ("run_real",)], None)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_m8(self):
        """M8 (FIX86), the chain root: a data reply to the reminder answers the access request, so the
        erasure request follows."""
        seen = {}

        def probe(runner, step, event):
            if step == 4:
                conn = runner._conn()
                try:
                    seen["erasure"] = conn.execute(
                        "SELECT COUNT(*) FROM requests WHERE kind = 'erasure_objection'").fetchone()[0]
                finally:
                    conn.close()
        self._play(["pt-people"], [("run_real",), ("time", 34), ("run_real",),
                                   ("reply_reminder", 0, "data_provided"), ("run_real",)], probe)
        self.assertEqual(seen["erasure"], 1)

    def test_m9(self):
        """M9 (FIX89), the last tempfail attempt: a letter that failed on every allowed attempt opens a
        dead_address task, so the case is not left silent (I5)."""
        seen = {}

        def probe(runner, step, event):
            if step == 11:
                conn = runner._conn()
                try:
                    seen["tasks"] = [tuple(r) for r in conn.execute(
                        "SELECT kind, status FROM human_tasks WHERE kind = 'dead_address'")]
                    seen["erasure"] = [tuple(r) for r in conn.execute(
                        "SELECT state, attempts FROM requests WHERE kind = 'erasure_objection'")]
                finally:
                    conn.close()
        events = [x for x in model.ROUND13_FINDINGS if x[0] == "I5"][0][3]
        found = self._play(["pt-people"], events, probe)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(seen["erasure"], [("failed", 3)])
        self.assertEqual(seen["tasks"], [("dead_address", "open")])

    # -- FIX97: the review's mutants and one per round-14 fix.  A fixed sequence that must stay clean, or a
    # state read by a probe; each fails on an assertion when its mutation is applied (``mutate_check`` proves it).
    # N2, N7, N9 and N10 of the review are not in ``mutate_check`` (N7 is FIX101's, N10 is N5 through a guard).

    def _clean(self, slugs, events, draft=False, round14=True):
        found = model.play(slugs, events, None, draft, round14=round14)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    @staticmethod
    def _finding(table, invariant, start):
        return [i for i in table if i[0] == invariant and i[1].startswith(start)][0]

    def test_n1(self):
        """N1 (FIX82), the release exemption: the person's release marks the silence behind the letter as no longer
        its only ground, so the gate cannot hold or cancel it as a silence letter."""
        seen = {}

        def probe(runner, step, event):
            if event[0] == "release_erasure":
                conn = runner._conn()
                try:
                    seen["silence"] = [json.loads(r[0]).get("data_driven", False) for r in conn.execute(
                        "SELECT detail_json FROM incidents WHERE kind = 'silence'")]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("release_erasure", 0),
                  ("run_real",)]
        self._play(["pt-people"], events, probe, draft=True)
        self.assertEqual(seen["silence"], [True])

    def test_n3(self):
        """N3 (FIX81), attribution by date: a reply that arrived on day 2 and was reviewed after the reminder and the
        erasure letter went out answers the ACCESS request, not the newest one."""
        seen = {}

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    access = conn.execute(self.ACCESS).fetchone()
                    seen["access"] = followup._substantive_replies(conn, access["case_id"], access)
                finally:
                    conn.close()
        events = [("run_real",), ("time", 2), ("reply", 0, "data_provided", "domain"), ("run_real",), ("time", 32),
                  ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        self.assertEqual(len(seen["access"]), 1, seen)

    def test_n4(self):
        """N4 (FIX87), the escalation reason: a note (an acknowledgement) that arrives after the silence escalated
        does not overwrite the reason, so it never makes a second pack."""
        seen = {}

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    seen["case"] = [tuple(r) for r in conn.execute("SELECT stage, stage_reason FROM cases")]
                    seen["packs"] = [r[0] for r in conn.execute("SELECT reason FROM complaints")]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",),
                  ("reply", 0, "other", "linked"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        self.assertEqual(seen["case"], [("escalation_ready", "silence_access")], seen)
        self.assertEqual(seen["packs"], ["silence_access"], seen)

    def test_n5(self):
        """N5 (FIX87/FIX98), the replay: an extension accepted after the silence escalated withdraws that silence, so
        the stale erasure draft of that silence cannot be released and sent before the extended date (model, F2)."""
        (item,) = [i for i in model.ROUND14_PART2 if i["name"].startswith("F2")]
        found = model.play(item["brokers"], item["events"], None, item["draft"], round14=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_n6(self):
        """N6 (FIX82, gate side): the gate honours ``data_driven`` (the same sequence as M6)."""
        self.test_m6()

    def test_n8(self):
        """N8 (FIX85): ``cases close`` on a closed case is refused, and the model sees the product accept it (R2)."""
        self._clean(["pt-people"], [("run_real",), ("close", 0), ("close", 0)], round14=False)

    def test_r14b1(self):
        """B1 (FIX92): a readdress letter and its parent get one erasure letter between them, and every letter of the
        chain is keyed on its first letter (a reminder of the readdress letter answers for the access request)."""
        _inv, _name, slugs, events = self._finding(model.ROUND14_FINDINGS, "I13", "B1")
        seen = {}

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    first = conn.execute(self.ACCESS).fetchone()["ref"]
                    seen["roots"] = {r["ref"]: followup._chain_root_ref(conn, r) for r in conn.execute(
                        "SELECT * FROM requests WHERE kind IN ('readdress', 'reminder')")}
                    seen["first"] = first
                finally:
                    conn.close()
        found = model.play(slugs, events, probe, False, round14=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertTrue(seen["roots"], seen)
        self.assertEqual(set(seen["roots"].values()), {seen["first"]}, seen)
        _inv, _name, slugs, events = self._finding(model.ROUND14_FINDINGS, "I5", "M2")  # and a case still followed up
        self._clean(slugs, events)

    def test_r14m3(self):
        """M3 (FIX93): the stage says erasure_queued only when an erasure letter is still to go out (I16); a late data
        reply to a case whose silence erasure letter already went out leaves the stage where the escalation put it."""
        _inv, _name, slugs, events = self._finding(model.ROUND14_FINDINGS, "I16", "M3")
        self._clean(slugs, events)
        seen = {}

        def probe(runner, step, event):
            if step == len(late) - 1:
                conn = runner._conn()
                try:
                    seen["stage"] = conn.execute("SELECT stage FROM cases").fetchone()[0]
                    seen["letters"] = [r[0] for r in conn.execute(
                        "SELECT state FROM requests WHERE kind = 'erasure_objection'")]
                finally:
                    conn.close()
        # a day after the escalation run (FIX120, R18-C2: a reply on the escalation day itself withdraws the silence and
        # puts the stage back to erasure_sent, which no longer reaches the guard this test is about)
        late = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 1),
                ("reply", 0, "data_provided", "linked"), ("run_real",)]
        self._play(["pt-people"], late, probe)
        self.assertEqual(seen["letters"], ["sent"], seen)
        self.assertNotEqual(seen["stage"], "erasure_queued", seen)

    def test_r14m2(self):
        """M2 (FIX98): an extension accepted after the escalation re-opens the sent reminder's window, so a window
        follows the extended date (I5)."""
        _inv, _name, slugs, events = self._finding(model.ROUND14_FINDINGS, "I5", "M2")
        seen = {}
        review_at = [i for i, event in enumerate(events) if event[0] == "review"][0]

        def probe(runner, step, event):
            if step == review_at + 1:  # the run after the review applies its effect
                conn = runner._conn()
                try:
                    seen["windows"] = [tuple(r) for r in conn.execute(
                        "SELECT d.status, d.due_date FROM deadlines d JOIN requests r ON r.id = d.request_id "
                        "WHERE d.kind = 'reminder_window' AND r.state = 'sent'")]
                finally:
                    conn.close()
        found = model.play(slugs, events, probe, False, round14=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        (status, due), = seen["windows"]
        self.assertEqual(status, "open", seen)
        self.assertGreater(due, "2027-05-01", seen)  # dated from the extended date, not from the old one

    def test_r14m4(self):
        """M4 (FIX98): ``complaint mark-filed`` takes a pack the person filed and the product then closed (R2)."""
        _inv, _name, slugs, events = self._finding(model.ROUND14_FINDINGS, "R2", "M4")
        self._clean(slugs, events)

    def test_r14m6(self):
        """m6 (FIX93): a data reply to a case whose erasure letter went out leaves the stage at erasure_sent (I17)."""
        events = [("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",), ("run_real",),
                  ("reply", 0, "data_provided", "linked"), ("run_real",)]
        seen = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                seen[step] = conn.execute("SELECT stage FROM cases").fetchone()[0]
            finally:
                conn.close()
        found = model.play(["pt-people"], events, probe, False, round14=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(seen[5], "erasure_sent", seen)

    def test_r14i4(self):
        """FIX97, I4: a data reply that arrived in time and was reviewed after the silence escalated withdraws that
        silence's pack (closed, its task dismissed) at the next run."""
        seen = {}

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    seen["packs"] = [tuple(r) for r in conn.execute("SELECT reason, status FROM complaints")]
                    seen["tasks"] = [tuple(r) for r in conn.execute(
                        "SELECT task_key, status FROM human_tasks WHERE kind = 'complaint_filing'")]
                    seen["stage"] = conn.execute("SELECT stage FROM cases").fetchone()[0]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
                  ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",)]
        self._play(["pt-people"], events, probe)
        self.assertEqual(seen["packs"], [("silence_access", "closed")], seen)
        self.assertEqual(seen["tasks"], [("silence_access", "dismissed")], seen)
        self.assertEqual(seen["stage"], "erasure_sent", seen)

    def test_r14i19(self):
        """FIX97, I19: closing a case that is not filed, after a deadline passed, leaves that deadline missed."""
        seen = {}

        def probe(runner, step, event):
            if event[0] == "close":
                conn = runner._conn()
                try:
                    seen["status"] = [r[0] for r in conn.execute("SELECT status FROM deadlines ORDER BY id")]
                finally:
                    conn.close()
        events = [("run_real",), ("time", 40), ("close", 0)]
        found = model.play(["pt-people"], events, probe, False, round14=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(seen["status"], ["missed"], seen)


class Fix89Model(unittest.TestCase):
    """FIX89: a correction of the model itself."""

    def test_i11_and_i12_excuse_a_case_whose_letters_the_person_cancelled_or_took_out_of_scope(self):
        stuck = {"ref": "BR-A", "stage": "access_sent", "paused": False, "pending": False,
                 "open_task": False, "has_pack": False}
        self.assertEqual(len(model.check_i11([stuck])), 1)
        self.assertEqual(model.check_i11([stuck], 0, ["BR-A"]), [])
        self.assertEqual(len(model.check_i11([stuck, dict(stuck, ref="BR-B")], 0, ["BR-A"])), 1)
        owed = {"ref": "BR-A", "stage": "erasure_queued", "paused": False, "erasure_owed": True,
                "erasure_state": "cancelled", "open_task": False}
        self.assertEqual(len(model.check_i12([owed])), 1)
        self.assertEqual(model.check_i12([owed], ["BR-A"]), [])

    def test_a_reply_stamped_at_the_instant_of_the_send_does_not_answer_the_request(self):
        # the test clock stands still within a day, so the reply and the send carry the same time
        # stamp; the product (F3) and the model both read that as "not after the send"
        events = [("run_real",), ("reply", 2, "data_provided", "linked"), ("run_real",)]
        found = model.play(["uk-search", "de-adr"], events, None, False)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_a_resubmitted_request_has_two_deadline_rows_and_each_is_read_against_its_own_sentence(self):
        # The form task is done: the old deadline row is cancelled, a new one opens, and both have the same
        # ref, kind and due date.  The text has one sentence per row (cancelled, then missed); the I4 check
        # used to compare every row with the first sentence and called the pack inconsistent.
        events = [("run_real",), ("reply", 1, "use_form", "linked"), ("run_real",), ("form_done", "submitted")]
        found = model.play(["es-lists", "uk-search"], events, None, False)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")


class Fix97Model(unittest.TestCase):
    """FIX97: the strict suite tier found six things the round-14 model had not yet seen, and each is fixed (two in
    the product, four in the model); the seeds that found them stay as regression tests."""

    def test_i16_accepts_a_letter_that_failed_its_last_attempt_and_one_the_person_cancelled(self):
        # seed 9: the dead_address task is the follow-up of the failed letter; seed 86: the person cancelled it
        for slugs, events in ((["pt-people", "tempfail"], [("run_real",), ("mailbox_down", 0),
                                                           ("reply", 0, "data_provided", "linked")]),
                              (["pt-people"], [("run_real",), ("mailbox_down", 0),
                                               ("reply", 0, "data_provided", "linked"), ("run_real",),
                                               ("cancel_pending", 0)])):
            found = model.play(slugs, events, None, False, round14=True)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_i16_excuses_a_case_whose_letters_the_person_cancelled_like_i11_and_i12(self):
        base = {"ref": "BR-A", "stage": "erasure_queued", "erasure_states": ["cancelled"], "open_draft": False}
        self.assertEqual(len(model.check_i16([base])), 1)
        self.assertEqual(model.check_i16([base], ["BR-A"]), [])
        self.assertEqual(len(model.check_i16([base, dict(base, ref="BR-B")], ["BR-A"])), 1)

    def test_i18_reads_the_attribution_on_its_own_and_an_instant_of_send_answers_nobody(self):
        # a reply that arrives after the reminder of a letter by hand answers that letter's chain (E2); and one stamped
        # at the very instant a reminder left answers no request (F3), so neither is "the answer to the access request"
        events = [("run_real",), ("time", 35), ("reply", 1, "use_form", "domain"), ("run_real",),
                  ("review", 0, "data_provided")]
        found = model.play(["es-lists"], events, None, False, round14=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_c1_does_not_compare_two_runs_when_the_late_one_had_already_sent_a_letter_the_other_never_planned(self):
        events = [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
                  ("run_real",), ("time", 15), ("run_real",), ("review", 0, "extension"), ("run_real",)]
        found = model.play(["pt-people"], events, None, False, round14=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_c1_still_compares_when_nothing_was_sent_in_the_meantime(self):
        # the review's own scenario (draft mode, nothing sent after the reminder) is still judged
        item = [i for i in model.ROUND14_PART2 if i["invariant"] == "C1"][0]
        events = item["events"]
        twin = model.commutation_twin(events)
        self.assertIsNotNone(twin)
        self.assertEqual(model.check_c1(frozenset({("pack", 0, "silence_access", "ready")}), frozenset()),
                         ["only with the late review: ('pack', 0, 'silence_access', 'ready')"])

    def test_i4_reads_a_pack_at_the_step_it_first_shows_whatever_the_check_interval(self):
        # reviewing the reply between two sparse checks must not make an old pack's text look wrong
        events = [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
                  ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided")]
        seen = []
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, model.FakeSMTP() as server:
            saved = {k: os.environ.get(k) for k in model._ENV_KEYS}
            original_pairs, original_connect = model.drafting._template_pairs, model.db.connect
            model.drafting._template_pairs = model._cached_template_pairs()
            _old, model.db.connect = model._unsynced_connect()
            try:
                for every in (1, model.EXPENSIVE_EVERY):
                    runner = model.Runner(model.build_template(Path(tmp) / str(every), server.port), server,
                                          Path(tmp) / str(every))
                    seq = {"seed": 182, "brokers": ["pt-people"], "events": events, "draft": False, "round14": True}
                    found = runner.execute(seq, every)
                    seen.append(None if found is None else (found.invariant, found.detail))
            finally:
                model.drafting._template_pairs, model.db.connect = original_pairs, original_connect
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        self.assertEqual(seen, [None, None], seen)


class Round14Checks(unittest.TestCase):
    """FIX91: the round-14 invariants I13 to I17 (the brief's I12 to I16; I12 was taken) and the events."""

    @staticmethod
    def _letter(ref, kind, parent="", sent=True, root=None):
        return {"ref": ref, "kind": kind, "parent": parent, "sent": sent, "root": root or "BR-A-01"}

    def test_the_chain_root_follows_the_parent_ref_whatever_the_kind(self):
        parents = {"BR-A-01": "", "BR-A-02": "BR-A-01", "BR-A-03": "BR-A-02", "BR-A-04": "BR-A-02"}
        self.assertEqual(model.chain_root(parents, "BR-A-04"), "BR-A-01")
        self.assertEqual(model.chain_root(parents, "BR-A-01"), "BR-A-01")
        self.assertEqual(model.chain_root({"x": "y", "y": "x"}, "x") in ("x", "y"), True)  # a loop ends
        self.assertEqual(model.chain_root({"b": "gone"}, "b"), "b")  # a parent that is not there ends it

    def test_i13_flags_two_erasure_letters_sent_in_one_chain_whatever_their_parent(self):
        two = [self._letter("BR-A-04", "erasure_objection", "BR-A-02"),
               self._letter("BR-A-05", "erasure_objection", "BR-A-01")]
        self.assertEqual(len(model.check_i13(two)), 1)
        self.assertIn("BR-A-04", model.check_i13(two)[0])
        self.assertEqual(model.check_i13(two[:1]), [])
        self.assertEqual(model.check_i13([two[0], dict(two[1], sent=False)]), [])  # a planned one is not sent
        self.assertEqual(model.check_i13([two[0], dict(two[1], root="BR-B-01")]), [])  # another chain
        self.assertEqual(model.check_i13([two[0], dict(two[1], kind="reminder")]), [])

    def test_i14_allows_one_follow_up_per_parent_and_one_other_letter_per_chain(self):
        rem = self._letter("BR-A-03", "reminder", "BR-A-01")
        self.assertEqual(model.check_i14([rem, self._letter("BR-A-04", "reminder", "BR-A-02")]), [])  # two parents
        self.assertEqual(len(model.check_i14([rem, self._letter("BR-A-05", "reminder", "BR-A-01")])), 1)
        self.assertEqual(len(model.check_i14([self._letter("BR-A-01", "access"),
                                              self._letter("BR-A-06", "access", root="BR-A-01")])), 1)
        self.assertEqual(model.check_i14([rem, dict(rem, ref="BR-A-05", sent=False)]), [])
        self.assertEqual(len(model.check_i14([self._letter("BR-A-02", "readdress", "BR-A-01"),
                                              self._letter("BR-A-07", "readdress", "BR-A-01")])), 1)

    def test_i15_flags_a_letter_sent_after_the_person_filed(self):
        self.assertEqual(model.check_i15({"BR-A": {1, 2}}, {"BR-A": {1, 2}}), [])
        bad = model.check_i15({"BR-A": {1, 2}}, {"BR-A": {1, 2, 5}})
        self.assertEqual(len(bad), 1)
        self.assertIn("[5]", bad[0])
        self.assertEqual(model.check_i15({}, {"BR-A": {1, 2, 5}}), [])  # no filing, no finding

    def test_i16_flags_erasure_queued_with_no_letter_behind_it(self):
        base = {"ref": "BR-A", "stage": "erasure_queued", "erasure_states": ["cancelled", "failed"],
                "open_draft": False}
        self.assertEqual(len(model.check_i16([base])), 1)
        for state in ("planned", "drafted", "sending", "send_unknown", "sent"):
            self.assertEqual(model.check_i16([dict(base, erasure_states=["cancelled", state])]), [], state)
        self.assertEqual(model.check_i16([dict(base, open_draft=True)]), [])  # the held draft of draft mode
        self.assertEqual(model.check_i16([dict(base, stage="access_sent")]), [])

    def test_i17_flags_a_stage_that_moves_back_from_erasure_sent(self):
        self.assertEqual(len(model.check_i17({"BR-A": "erasure_sent"}, {"BR-A": "access_sent"})), 1)
        self.assertEqual(len(model.check_i17({"BR-A": "erasure_sent"}, {"BR-A": "erasure_queued"})), 1)
        for now in ("erasure_sent", "escalation_ready", "needs_address", "closed_no_data", "complaint_filed"):
            self.assertEqual(model.check_i17({"BR-A": "erasure_sent"}, {"BR-A": now}), [], now)
        self.assertEqual(model.check_i17({"BR-A": "access_sent"}, {"BR-A": "access_sent"}), [])
        self.assertEqual(model.check_i17({}, {"BR-A": "access_sent"}), [])

    def test_the_default_generator_is_unchanged_and_the_round_14_one_adds_its_events(self):
        for seed in (1, 7, 40):
            self.assertEqual(model.generate(seed, 12), model.generate(seed, 12, round14=False))
            self.assertNotIn("round14", model.generate(seed, 12))
        kinds, starts = set(), 0
        for seed in range(1, 201):
            seq = model.generate(seed, 12, round14=True)
            self.assertTrue(seq["round14"])
            self.assertEqual(seq, model.generate(seed, 12, round14=True))
            kinds.update(event[0] for event in seq["events"])
            starts += any(seq["events"][:len(prefix)] == prefix
                          for prefix, _draft, _lead in model.ROUND14_STATES.values())
        self.assertTrue({"hard_bounce", "new_address", "reply_readdress", "file_outside"} <= kinds, kinds)
        self.assertGreaterEqual(starts, 30, starts)  # a quarter of 200 start from a round-14 state

    def test_the_round_14_events_apply_where_they_fit_and_are_refused_where_they_do_not(self):
        seen = {}

        def probe(runner, step, event):
            seen[step] = (runner.applied.get(event[0], 0), runner.refused.get(event[0], 0))
        # no ready pack yet, so file_outside does not apply; a hard bounce on es-lists leaves it without an
        # address, the person gives a new one, and the readdress letter goes out with its parent in the chain
        events = [("file_outside", 0), ("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0),
                  ("run_real",)]
        model.play(["es-lists"], events, probe, False, round14=False)  # the drain that follows is B1's, not asked here
        self.assertEqual(seen[0], (0, 1))  # file_outside: refused
        self.assertEqual(seen[2], (1, 0))  # hard_bounce: applied
        self.assertEqual(seen[4], (1, 0))  # new_address: applied


class Round14Findings(unittest.TestCase):
    """FIX91 (model first), flipped in FIX92 to FIX98: the round-14 scenarios no longer fire against the product."""

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round14=True)

    def _item(self, invariant, start):
        (item,) = [i for i in self.summary["round14_findings"]
                   if i["invariant"] == invariant and i["name"].startswith(start)]
        return item

    def test_b1_a_readdress_letter_and_its_parent_both_get_an_erasure_letter(self):
        # flipped in FIX92: the erasure is keyed on the chain root, so the sequence is clean
        item = self._item("I13", "B1")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_m2_an_extension_accepted_after_the_escalation_leaves_nothing_to_follow_the_case_up(self):
        # flipped in FIX98: a late review replays the silence, so a window follows the extended date
        item = self._item("I5", "M2")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_m3_the_stage_says_erasure_queued_with_no_erasure_letter(self):
        # flipped in FIX93: the stage is set only when a letter exists, so the sequence is clean
        item = self._item("I16", "M3")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_m4_recording_a_filing_the_person_made_is_refused_after_the_pack_was_closed(self):
        # flipped in FIX98: a pack the person really filed can still be marked filed after a supersede
        item = self._item("R2", "M4")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_the_round_14_sequences_run_only_when_asked_and_the_command_prints_them(self):
        self.assertEqual(len(self.summary["round14_findings"]), len(model.ROUND14_FINDINGS))
        self.assertEqual(model.run(0, 1, fixed=False)["round14_findings"], [])
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round14_findings": self.summary["round14_findings"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        self.assertEqual(out.getvalue().count("round 14: "), 4)
        self.assertIn("round 14: I13 does NOT fire", out.getvalue())


class Round14Part2Checks(unittest.TestCase):
    """FIX91b: the pure checks and the model's own corrections (a refusal that is the guard, R2 both ways, R5)."""

    def test_task_is_live_only_while_the_silence_it_belongs_to_is_the_cases_state(self):
        for kind, stage, live in (("complaint_filing", "escalation_ready", True),
                                  ("complaint_filing", "erasure_sent", False),
                                  ("complaint_filing", "access_sent", False),
                                  ("erasure_draft", "escalation_ready", True),
                                  ("erasure_draft", "erasure_queued", True),
                                  ("erasure_draft", "access_sent", False),
                                  ("review_reply", "access_sent", True), ("more_info", "erasure_sent", True),
                                  ("dead_address", "access_sent", True)):
            self.assertEqual(model.task_is_live(kind, stage), live, (kind, stage))

    def test_run_failures_names_a_bad_exit_code_a_step_error_and_a_run_error(self):
        for code in (0, 10, 50):
            self.assertEqual(model.run_failures(code, {"steps": {"send": {"sent": 1}}}), [], code)
        self.assertEqual(model.run_failures(0, None), [])
        self.assertEqual(model.run_failures(1, {}), ["exit code 1"])
        self.assertEqual(model.run_failures(30, {}), ["exit code 30"])
        self.assertEqual(model.run_failures(0, {"error": "unexpected error, see log"}),
                         ["run error: unexpected error, see log"])
        found = model.run_failures(50, {"steps": {"followup": {"error": "boom"}, "send": {"sent": 0}}})
        self.assertEqual(found, ["step followup: boom"])

    def test_c1_names_what_only_one_of_the_two_runs_still_owes(self):
        both = ("window", 0, "extended_response", "2027-06-01")
        late = frozenset({both, ("pack", 0, "silence_access", "ready")})
        early = frozenset({both, ("letter", 0, "reminder", "waiting")})
        self.assertEqual(model.check_c1(late, late), [])
        found = model.check_c1(late, early)
        self.assertEqual(len(found), 2, found)
        self.assertTrue(found[0].startswith("only with the late review: ('pack'"), found)
        self.assertTrue(found[1].startswith("only with the review on arrival: ('letter'"), found)

    def test_the_twin_moves_the_one_late_review_to_just_after_the_run_that_read_the_reply(self):
        run, ext = ("run_real",), ("reply", 0, "extension", "domain")
        review = ("review", 0, "extension")
        events = [run, ext, run, ("time", 33), run, review, run]
        self.assertEqual(model.commutation_twin(events), ([run, ext, run, review, ("time", 33), run, run], 6))
        for name, bad in (("two reviews", events + [review, run]), ("no time between", [run, ext, run, review, run]),
                          ("no reply", [run, run, ("time", 3), review, run]), ("no run after", events[:-1]),
                          ("the review comes first", [review, run, ext, run, ("time", 3), run])):
            self.assertIsNone(model.commutation_twin(bad), name)

    def test_i18_flags_a_reply_the_effect_took_for_the_answer_that_the_deadline_does_not_count(self):
        counted = {"case": "BR-A", "at": "2027-04-04T11:03:00Z", "counted": True}
        self.assertEqual(model.check_i18([counted]), [])
        found = model.check_i18([counted, dict(counted, counted=False)])
        self.assertEqual(len(found), 1)
        self.assertIn("case BR-A", found[0])

    def test_the_refusal_of_a_stale_draft_is_the_guard_and_the_second_try_must_work(self):
        # seed 20080: a tasks letter took the next reference after the erasure draft was written, so the draft
        # was out of date and the first release was refused (the product then writes a new draft and asks again).
        # The model called that R2 although the act is legal; it now tries once more, as the message says.
        events = [("run_real",), ("time", 28), ("time", 40), ("run_real",), ("time", 40), ("run_real",),
                  ("tasks_letter", 2), ("release_erasure", 2), ("run_real",), ("review", 2, "erasure_confirmed")]
        found = model.play(["pt-people", "uk-search", "tempfail"], events, None, True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_a_refusal_that_repeats_after_the_retry_is_still_r2(self):
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("release_erasure", 0)]

        def always_stale(args):
            raise model.BrError("the erasure draft for case X was out of date (the draft file changed)")
        with mock.patch.object(followup, "cmd_cases_release_erasure", always_stale):
            found = model.play(["pt-people"], events, None, True)
        self.assertIsNotNone(found)
        self.assertEqual(found.invariant, "R2")
        self.assertIn("is a legal human act and the product refused it", found.detail)

    def test_an_illegal_human_act_the_product_accepts_is_r2(self):
        # mutant N8 of the review: ``cases close`` accepted on a closed case.  The stand-in runs the real command
        # and swallows its refusal, which is what a product that accepted the act would look like from outside.
        real = followup.cmd_cases_close

        def lax(args):
            try:
                real(args)
            except model.BrError:
                pass
        events = [("run_real",), ("close", 0), ("close", 0)]
        with mock.patch.object(followup, "cmd_cases_close", lax):
            found = model.play(["pt-people"], events, None, False)
        self.assertIsNotNone(found)
        self.assertEqual(found.invariant, "R2")
        self.assertIn("is not a legal human act and the product accepted it", found.detail)
        self.assertIn("closed_by_human", found.detail)

    def test_an_unexpected_error_of_a_run_is_r5_in_a_round_14_run_only(self):
        failed = (1, {"error": "unexpected error, see log", "steps": {}}, None)
        with mock.patch.object(model.routine, "_execute", return_value=failed):
            found = model.play(["pt-people"], [("run_real",)], None, False, round14=True)
            self.assertIsNone(model.play(["pt-people"], [("run_real",)], None, False))  # as before FIX91b
        self.assertIsNotNone(found)
        self.assertEqual((found.invariant, found.step), ("R5", 0))
        self.assertIn("exit code 1", found.detail)
        self.assertIn("unexpected error, see log", found.detail)
        stepped = (0, {"steps": {"followup": {"error": "boom"}}}, None)
        with mock.patch.object(model.routine, "_execute", return_value=stepped):
            found = model.play(["pt-people"], [("run_real",)], None, False, round14=True)
        self.assertEqual(found.invariant, "R5")
        self.assertIn("step followup: boom", found.detail)


class Round14Part2Runner(unittest.TestCase):
    """FIX91b: what a round-14 run does differently from a plain one, read from the home a sequence leaves."""

    def test_the_round_14_clock_puts_a_reply_on_the_day_of_the_send_after_the_send(self):
        seen = {}

        def probe(runner, step, event):
            if step == 2:
                conn = runner._conn()
                try:
                    seen["row"] = tuple(conn.execute(
                        "SELECT m.received_at, r.sent_at FROM messages m JOIN requests r ON r.id = m.request_id "
                        "WHERE m.direction = 'in' AND r.kind = 'access'").fetchone())
                finally:
                    conn.close()
        events = [("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",)]
        model.play(["pt-people"], events, probe, False, round14=True)
        received, sent = seen["row"]
        self.assertGreater(received, sent, seen)  # a minute later, the same day
        self.assertEqual(received[:10], sent[:10])
        seen.clear()
        model.play(["pt-people"], events, probe, False)
        received, sent = seen["row"]
        self.assertEqual(received, sent)  # the plain run is unchanged: one instant per day
        self.assertEqual(model.util.now_local.__module__, "brokerrights.util")  # and the clock is put back

    def test_a_cancel_pending_excuse_ends_with_the_next_reply_a_plain_run_keeps_it_for_good(self):
        seen = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                seen[step] = (runner._excused(conn), set(runner.person_silenced))
            finally:
                conn.close()
        events = [("run_real",), ("cancel_pending", 0), ("reply", 0, "no_data"), ("run_real",)]
        model.play(["pt-people"], events, probe, False, round14=True)
        self.assertEqual(len(seen[1][0]), 1, seen)  # the person's choice explains the silence for now
        self.assertEqual(seen[3][0], set(), seen)  # a reply arrived: it is a new obligation
        self.assertEqual(len(seen[3][1]), 1)  # the sticky set is still there (the plain run's excuse)
        seen.clear()
        model.play(["pt-people"], events, probe, False)
        self.assertEqual(seen[3][0], seen[3][1])
        self.assertEqual(len(seen[3][0]), 1, seen)

    def test_a_broker_taken_out_of_scope_and_put_back_no_longer_hides_a_stall(self):
        # B1 with the scope toggled on day 0: the plain run excuses the case for good and sees nothing; the
        # round-14 run ends the excuse when the broker is back in scope, and since FIX98 (the late review leaves a
        # window after the extended date) it finds nothing either, as without the toggle
        events = [("run_real",), ("scope", 0, 0), ("scope", 0, 1), ("time", 2), ("reply", 0, "extension", "domain"),
                  ("run_real",), ("time", 32), ("run_real",), ("time", 15), ("mailbox_down", 0), ("run_real",),
                  ("review", 0, "extension"), ("run_real",), ("time", 3), ("run_real",)]
        plain = model.play(["pt-people"], events, None, False)
        self.assertIsNone(plain, None if plain is None else f"{plain.invariant}: {plain.detail}")
        strict = model.play(["pt-people"], events, None, False, round14=True)
        self.assertIsNone(strict, None if strict is None else f"{strict.invariant}: {strict.detail}")

    def test_i12_sees_data_that_answers_the_reminder_and_data_tied_to_no_request(self):
        owed = {}

        def capture(cases, silenced=()):
            owed["cases"] = [dict(case) for case in cases]
            return []
        for name, events in (("reminder", [("run_real",), ("time", 34), ("run_real",),
                                           ("reply_reminder", 0, "data_provided", "linked"), ("run_real",)]),
                             ("unlinked", [("run_real",), ("reply", 0, "data_provided", "ref"), ("run_real",)])):
            for round14, expected in ((True, True), (False, False)):
                owed.clear()
                with mock.patch.object(model, "check_i12", capture):
                    found = model.play(["pt-people"], events + [("time", 35), ("run_real",)], None, False,
                                       round14=round14)
                # (until FIX97 the round-14 clock gave the reply and the letter its run sends the same instant, which
                # the product reads as "answers nobody", so I18 stopped the "unlinked" run here; now the letter is
                # stamped after the reply and the run goes on to the drain, where I12 reads it)
                self.assertTrue(found is None or found.invariant != "I18", found)
                # the last call is the one after the drain; the plain model looks only at a reply to the access request
                self.assertEqual(owed["cases"][0]["erasure_owed"], expected, (name, round14, owed))

    def test_i11_and_i5_do_not_take_a_stale_task_for_the_follow_up_of_the_silence(self):
        # F6 and the held draft of F1 left a pack or a draft of a silence an accepted extension had superseded as
        # the only open task; the plain model counted any open task, the round-14 one the live ones.  Since FIX98
        # the review withdraws that pack or draft, so neither model has a stale task to count
        for item in model.ROUND14_PART2:
            if item["name"].startswith(("F6", "F1 held")):
                plain = model.play(item["brokers"], item["events"], None, item["draft"])
                self.assertIsNone(plain, (item["name"], plain))
                strict = model.play(item["brokers"], item["events"], None, item["draft"], round14=True)
                self.assertTrue(strict is None or strict.invariant == "C1",  # F6: the sent erasure letter stays
                                (item["name"], None if strict is None else strict.detail))

    def test_a_late_review_that_changes_nothing_commutes(self):
        events = [("run_real",), ("reply", 0, "extension"), ("run_real",), ("time", 33), ("run_real",),
                  ("review", 0, "extension"), ("run_real",), ("time", 40), ("run_real",)]
        found = model.play(["pt-people"], events, None, False, round14=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")


class Round14Part2Findings(unittest.TestCase):
    """FIX91b, flipped in FIX97: the scenarios of the second review no longer fire against the product."""

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round14=True)

    def _item(self, start):
        (item,) = [i for i in self.summary["round14_part2"] if i["name"].startswith(start)]
        return item

    def test_every_scenario_names_its_invariant_and_runs_in_a_round_14_run_only(self):
        self.assertEqual(len(self.summary["round14_part2"]), len(model.ROUND14_PART2))
        self.assertEqual([i["name"] for i in self.summary["round14_part2"]], [i["name"] for i in model.ROUND14_PART2])
        self.assertEqual(model.run(0, 1, fixed=False)["round14_part2"], [])
        self.assertEqual({i["invariant"] for i in model.ROUND14_PART2}, {"I2", "I5", "I18", "I19", "C1"})
        self.assertEqual(len({i["name"] for i in model.ROUND14_PART2}), len(model.ROUND14_PART2))

    def test_f1_the_extension_reviewed_after_the_silence_escalation_leaves_a_silent_case(self):
        # flipped in FIX98: tempfail, capped (three tempfails) and held (draft mode) leave a window after the date
        for start in ("F1 tempfail", "F1 capped", "F1 held"):
            item = self._item(start)
            self.assertFalse(item["fires"], item)
            self.assertNotIn("silent case", item["detail"], item)

    def test_f2_a_stale_erasure_draft_released_after_the_extension_is_a_letter_before_its_date(self):
        # flipped in FIX98: the draft is withdrawn with the silence, so there is nothing to release
        item = self._item("F2")
        self.assertFalse(item["fires"], item)
        self.assertNotIn("silence letter before the valid date plus grace", item["detail"])

    def test_f5_a_redated_window_and_an_id_pause_leave_a_silent_case(self):
        # flipped in FIX98: the window follows the date a pause moved
        item = self._item("F5")
        self.assertFalse(item["fires"], item)
        self.assertNotIn("silent case", item["detail"])

    def test_f6_an_access_extension_after_the_erasure_silence_leaves_a_stale_pack_as_the_only_task(self):
        # flipped in FIX98: the access extension withdraws the access silence only; the erasure pack stays
        item = self._item("F6")
        self.assertFalse(item["fires"], item)
        self.assertNotIn("silent case", item["detail"])
        scenario = [i for i in model.ROUND14_PART2 if i["name"].startswith("F6")][0]
        plain = model.play(scenario["brokers"], scenario["events"], None, scenario["draft"])
        self.assertIsNone(plain, None if plain is None else f"{plain.invariant}: {plain.detail}")

    def test_c1_reviewing_the_extension_late_and_on_arrival_leave_different_obligations(self):
        # flipped in FIX98: the late review replays the silence, so the two runs end in the same state
        item = self._item("C1")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "C1: ")  # no difference to name

    def test_e2_a_data_reply_the_effect_reads_as_the_answer_counts_for_nobody_in_the_deadline(self):
        # flipped in FIX97: since FIX99 the effect and the deadline read one attribution, and the reply that arrives
        # after the reminder of a letter by hand answers that letter, not the access request (the model's I18 now
        # applies the same rule on its own and no longer takes every unlinked reply for the access answer)
        item = self._item("E2")
        self.assertFalse(item["fires"], item)
        self.assertNotIn("is the answer to the access request for the reply effect", item["detail"])

    def test_i18_still_flags_a_reply_to_the_access_request_that_the_deadline_does_not_count(self):
        # a reply tied to the access request (or its reminder) that the deadline ignores is still a finding
        def ignoring(conn, case_id, request):
            return []
        events = [("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",)]
        with mock.patch.object(followup, "_substantive_replies", ignoring):
            found = model.play(["pt-people"], events, None, False, round14=True)
        self.assertIsNotNone(found)
        self.assertEqual(found.invariant, "I18", found)

    def test_b3_closing_a_filed_case_after_a_deadline_passed_turns_missed_into_cancelled(self):
        # flipped in FIX101: closing a filed case records a passed date missed before it cancels the rest
        item = self._item("B3")
        self.assertFalse(item["fires"], item)
        self.assertNotIn("missed before the case was closed, cancelled after", item["detail"])

    def test_i19_names_a_missed_deadline_that_is_no_longer_missed_and_nothing_else(self):
        self.assertEqual(model.check_i19({1: "missed", 2: "open"}, {1: "cancelled", 2: "cancelled"}),
                         ["deadline 1: missed before the case was closed, cancelled after"])
        self.assertEqual(model.check_i19({1: "missed"}, {1: "missed"}), [])
        self.assertEqual(model.check_i19({1: "met"}, {1: "cancelled"}), [])

    def test_the_command_prints_each_scenario(self):
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round14_part2": self.summary["round14_part2"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertEqual(text.count("round 14 part 2: "), len(model.ROUND14_PART2))
        self.assertIn("round 14 part 2: C1 does NOT fire", text)
        self.assertIn("REACH OF THE ROUND 13 AND 14 CODE PATHS", text)


class Round14Reach(unittest.TestCase):
    """FIX91b: every code path of rounds 13 and 14 is reached in at least 2% of the round-14 sequences."""

    #: the mid-life start that builds each path, and the path it is named for
    STARTS = {"redated": "fix80_redate", "closed_then_filed": "fix84_filed_after_close",
              "filed_then_closed": "fix85_close_filed", "reminder_data": "fix86_reminder_data",
              "superseded": "fix87_supersede", "readdressed": "readdress",
              "extension_reviewed": "extension_after_escalation"}

    def test_the_paths_and_their_sql_agree(self):
        self.assertEqual(set(model.PATH_SQL), set(model.KEY_PATHS))
        self.assertEqual(set(self.STARTS.values()), set(model.KEY_PATHS))
        self.assertEqual(model.reach_failures({k: 2 for k in model.KEY_PATHS}, 100, keys=model.KEY_PATHS), [])
        self.assertEqual(model.reach_failures({k: 2 for k in model.KEY_PATHS[1:]}, 100, keys=model.KEY_PATHS),
                         [f"{model.KEY_PATHS[0]} (0 of 100)"])

    def test_every_mid_life_start_builds_the_path_it_is_named_for(self):
        for name, path in self.STARTS.items():
            prefix, draft, lead = model.ROUND14_STATES[name]
            seen = {}

            def probe(runner, step, event, prefix=prefix, seen=seen, path=path):
                if step == len(prefix) - 1:
                    conn = runner._conn()
                    try:
                        seen["hit"] = conn.execute(model.PATH_SQL[path]).fetchone() is not None
                    finally:
                        conn.close()
            model.play([lead], prefix, probe, draft, round14=True)
            self.assertTrue(seen.get("hit"), f"{name} does not build {path}")

    def test_the_generator_starts_from_each_of_them_in_at_least_two_percent_of_the_sequences(self):
        starts = dict.fromkeys(self.STARTS, 0)
        for seed in range(1, 401):
            events = model.generate(seed, 12, round14=True)["events"]
            for name in starts:
                prefix = model.ROUND14_STATES[name][0]
                starts[name] += events[:len(prefix)] == prefix
        self.assertEqual([name for name, n in starts.items() if n < 0.02 * 400], [], starts)

    def test_a_round_14_run_reaches_every_path_in_two_percent_and_prints_the_table(self):
        import concurrent.futures
        counts, total = {}, 0
        pool = concurrent.futures.ProcessPoolExecutor(  # FIX117: spawn, stacks printed at the limit, no unbounded wait
            max_workers=2, mp_context=helpers.pool_context(), initializer=helpers.watch_worker,
            initargs=(helpers.POOL_LIMIT,))
        try:
            jobs = [pool.submit(model.run, 25, first, 12, fixed=False, round14=True, refusal_check=False,
                                reach_check=False) for first in (1, 26)]
            for job in jobs:
                summary = helpers.result_within(job, helpers.POOL_LIMIT, "round-14 reach run")
                total += summary["reach_total"]
                for key, number in summary["reach"].items():
                    counts[key] = counts.get(key, 0) + number
        finally:
            helpers.shutdown_pool(pool)
        print("\n" + model.reach_line(counts, total, model.KEY_PATHS, "REACH OF THE ROUND 13 AND 14 CODE PATHS"))
        self.assertEqual(total, 50)
        self.assertEqual(model.reach_failures(counts, total, keys=model.KEY_PATHS), [],
                         model.reach_line(counts, total, model.KEY_PATHS))
        self.assertTrue(set(model.KEY_PATHS) <= set(counts), counts)

    def test_a_run_judges_r3_for_the_paths_only_in_a_round_14_run(self):
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 1), \
                mock.patch.object(model, "reach_failures", return_value=[]) as judged:
            model.run(1, 1, 8, fixed=False)
            self.assertEqual(judged.call_args.kwargs["keys"], model.KEY_STATES)
            model.run(1, 1, 8, fixed=False, round14=True)
            self.assertEqual(judged.call_args.kwargs["keys"], model.KEY_STATES + model.KEY_PATHS)


class Round14Part2Docs(unittest.TestCase):
    """FIX91b: the documents say what was run, and the worker count can be set to measure a small machine."""

    def test_operations_names_the_seed_ranges_and_no_longer_claims_a_clean_model(self):
        text = (model.ROOT / "reference" / "OPERATIONS.md").read_text(encoding="utf-8")
        self.assertNotIn("reports no violation", text)
        section = text[text.index("## The model test"):]
        from tests import test_wp27_model as tier
        for first, count in tier.SEED_RANGES:
            self.assertIn(f"{first}..{first + count - 1}", section)
        self.assertIn("2 workers", section)

    def test_the_worker_count_is_min_24_cpus_unless_br_model_workers_says_otherwise(self):
        from tests import test_wp27_model as tier
        self.assertEqual(tier.worker_count({}, 32), 24)
        self.assertEqual(tier.worker_count({}, 2), 2)
        self.assertEqual(tier.worker_count({"BR_MODEL_WORKERS": "2"}, 32), 2)
        self.assertEqual(tier.worker_count({"BR_MODEL_WORKERS": "0"}, 8), 8)
        self.assertEqual(tier.worker_count({"BR_MODEL_WORKERS": "many"}, 8), 8)


class MutateCheckTool(unittest.TestCase):
    """FIX88: ``tools/mutate_check.py`` (the real run, over all eleven mutations, is part of the suite tier)."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("mutate_check", model.ROOT / "tools" / "mutate_check.py")
        cls.mc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mc)

    def test_there_are_forty_one_mutations_each_with_a_named_killer_that_exists(self):
        self.assertEqual(sorted(self.mc.MUTATIONS),
                         sorted(["M1", "M2", "M2b", "M3", "M3b", "M4", "M5", "M6", "M7", "M8", "M9",
                                 "N1", "N3", "N4", "N5", "N6", "N8",
                                 "R14B1", "R14M3", "R14M2", "R14M4", "R14m6", "R14I4", "R14I19",
                                 "R15A", "R15A2", "R15m3", "R15B", "R15m1", "R15m2",
                                 "R16A", "R16B", "R16C", "R16C2", "R16D", "R16E",
                                 "SP1", "RP8", "E2", "RB1", "N2", "R17A", "R17B", "R17C",
                                 "R16N4", "R16N12", "R16N14", "OE4", "R17D", "R17E", "R17F",
                                 "R18B", "R18B2", "R18C1", "R18C2", "R18S", "D10", "D11",
                                 "R18G", "D4", "D9",
                                 "R19P", "X1", "X4", "X5", "X8", "R19C", "R20A",
                                 "R20B1", "R20B2", "R20B3", "R20B4", "R20B5", "R20B6",
                                 "R20C1", "R20C2", "R20C3", "R20C4", "R20C5", "R20C6",
                                 "R21B", "R21C", "R21D", "R21E", "R22A", "R22C", "R22D",
                                 "R22G", "R22I", "R23A", "R23B", "R23C", "R23D", "R23E",
                                 "R23F", "R23I", "R23J", "R23K", "R23L", "R23M", "R23N",
                                 "R24A", "R24B", "R24C", "R24D", "R24E", "R24F", "R24I", "R24K",
                                 "R24L", "R24M",
                                 "R25A", "R25C", "R25D", "R25E", "R25F", "R25G", "R25H",
                                 "R26C", "R26D", "R26E", "R26F", "R26G", "R26H",
                                 "R27A", "R27B", "R27C", "R27D", "R27E",
                                 "R28A", "R29A", "R29B", "R29C", "R29D", "R29E", "R29F", "R29G",
                                 "R29H", "R29I", "R29J", "R29K", "R29L", "R29M", "R29N", "R29O", "R29P",
                                 "R30A", "R30B", "R30C", "R30D", "R30E", "R30F", "R30G", "R30H", "R30I", "R30J", "R30K", "R30L",
                                 "R30M", "R30N", "R30O", "R30P", "R30Q", "R30R",
                                 "R30T", "R30U", "R30V", "R30W", "R30X", "R30Y", "R30Z", "R30AA", "R30AB", "R30AC", "R30AD", "R30AE",
                                 "R30AF", "R30AG", "R30AH", "R30AI", "R30AJ", "R30AK", "R30AL", "R30AM", "R30AN",
                                 "R31A", "R31B", "R31C", "R31D", "R31E", "R31F", "R31G", "R31H", "R31I", "R31J", "R31K",
                                 "R31L", "R31M", "R31N", "R31O", "R31P", "R31Q", "R31R", "R31S",
                                 "R31T",
                                 "R32A", "R32B", "R32C", "R32D", "R32E", "R32G",
                                 "R33C",
                                 "R35A", "R35B", "R35C", "R35D", "R35E", "R35F", "R35G", "R35H", "R35I", "R35J", "R35K",
                                 "R35L", "R35M", "R35N", "R35O",
                                 "R36A", "R36B", "R36C", "R36D", "R36E", "R36F", "R36G",
                                 "R36H", "R36I",
                                 "R37A", "R37B", "R37C", "R37D", "R37E",
                                 "R41A", "R41B", "R41C", "R41D", "R41E", "R41F", "R41G",
                                 "R41H", "R41I", "R41J",
                                 "R42A", "R42B", "R42C", "R42D", "R42E", "R42F", "R42G", "R42H", "R42I", "R42J",
                                 "R42K", "R42L", "R42M", "R42N", "R42O", "R42P", "R42Q", "R42R",
                                 "R42S", "R42T", "R42U", "R42V", "R42W", "R42X",
                                 "R42Y", "R42Z", "R42AA", "R42AB",
                                 "R42AC", "R42AD", "R42AE", "R42AF",
                                 "R42AG", "R42AH", "R42AI", "R42AJ",
                                 "R42AL", "R42AM", "R42AN", "R42AO", "R42AP", "R42AQ", "R42AR",
                                 "R42AS", "R42AT", "R42AU",
                                 "R42AV", "R42AW",
                                 "R43A", "R43B", "R43C", "R43D", "R43E", "R43F", "R43G", "R43H",
                                 "R43I", "R43J", "R43K", "R43L", "R43M", "R43N", "R43O",
                                 "R43P", "R43Q", "R43R", "R43T", "R43U", "R43V", "R43W", "R43X",
                                 "R43Y", "R43Z", "R43AA",
                                 "R43AB", "R43AC", "R43AD", "R43AE", "R43AF",
                                 "R44A", "R44B", "R44C", "R44D", "R44E", "R44F", "R44G", "R44H", "R44I",
                                 "R44J", "R44K", "R44L", "R44M", "R44N", "R44O", "R44P", "R44Q", "R44R",
                                 "R44S", "R44T", "R44U",
                                 "R44X", "R44Y", "R44Z", "R44AA", "R44AB", "R44AC", "R44AD",
                                 "R44AE", "R44AF", "R44AG", "R44AH",
                                 "R44AI", "R44AJ", "R44AK", "R44AL", "R44AM", "R44AO", "R44AP", "R44AQ", "R44AS",
                                 "R44AT", "R44AU",
                                 "R45A", "R45B", "R45C", "R45D", "R45E", "R45F", "R45G", "R45H",
                                 "R45I", "R45J", "R45K",
                                 "R46A", "R46B", "R46C", "R46D",
                                 "R47A", "R47B", "R47C", "R47D", "R47E", "R47F", "R47G", "R47H",
                                 "R47I", "R47J", "R47K", "R47L", "R47M"]))  # R47b: the outside check: a confirmation held behind another chain's paused date does not follow (J); a tried silence letter keeps its address when planned again (K) and is handed to the person whatever its state at the retry (L), but a letter never tried still goes to the new address (M)  # R47: _something_follows reads the R44 gate's way out: (b) a date held behind a paused chain (A), (d) only a confirmation after which something acts (B), its reminder (C), its held window (D), its silence pack (E); the mailer hands the retry of a silence letter to a replaced address to the person (F), only a silence letter (G), not on a dry run (H), with no send gate mark (I)  # R46: H026 ends only for an open task of the letter or one done later than the dismissal (A an earlier done task, B a later done task, C the direction, D an open task)  # R45: rule 1, no silence letter re-sent to a new address by the program (A moved reply, B send gate, C the run's hand-over of an older readdress letter, D tasks done refuses, E H026); rule 2, no response date in a pack for a changed request (F outcome, G timeline, H text); tests/model_invariants.py I34 (I) and I35 (J timeline, K text); R44V, R44W, R44AN and R44AR gone with their code, R23E re-anchored  # R44b: the readdress walk (V, W), the queued erasure letter held after a later correction (X), a scope pause holds the pack (Y) and asks on resume (Z, AA), a replaced paused row never wins (AB), the corrected row pinned (AC) and checked against the request's first day (AD), a demand counts only while a date ran (AE to AG), a paused date is not followed by its confirmation (AH); R29G and R44O re-anchored  # R44: the owner's ruling, a changed date waits for a person: the gate at the send gate (A), _remind (B), the window chase (C), the held reminder (D), the pack (E, F); the triggers (G pause, H form); the fingerprint (I); the confirm refusals (J paused, K stale); the repair leaves a confirmed date (L); a stale task voided (M), a dismissed one opened again (N); point (d) of _something_follows (O) and the window reader (P); the old draft's release (Q); H025 (R) and H023 (S); tests/model_invariants.py I33 (T) and I11's wait (U); R31H, R31J and R42V re-anchored  # R43d: a form's date counts the days the date it replaces was paused before the form (AB, AC), the repair reaches a form date with no paused day (AD), each day once in a chain of forms (AE, AF)  # R43c: a more_info task closed before the form was submitted, by instant, is not named (Z; R43Q re-anchored), a broker list nested too deep aborts only that list (AA); R43S gone with the paused_days reset  # R43b: the ID-only repair names the more_info tasks of the form day (P, Q), the kept date read only from replaced rows (R), a damaged missed date whose reminder did not leave gets its kept date (T) unless that passed too (U), its reminder cancelled to be planned again (V), OverflowError and RecursionError in a fetch (W, X), one fetch-failed prefix (Y); R43C and R43O re-anchored  # R43: the kept date at every restart (A) and its repair (B, C), the ID-only form date repair (D-H), 0012 (I-L), no server text after the IMAP login (M, N), an HTTPException in a fetch (O); R42AP re-anchored on _kept_date  # R42g: two form dates of one chain: every form day kept (AV), every such date of an older home paused again (AW)  # R42f: a paused date the form replaces is cancelled (AS), read so in an older home (AT), a running past one stays missed (AU)  # R42e: 0011 superseded/answered letters (AG to AJ), the form date held under the pause (AL to AQ), a dismissed task of this pause (AR)  # R42d: review 42: 0011 and held cases (AC, AD), I32 widened (AE, AF)  # R42c: tests/model_invariants.py I32 attribution (Y too wide, Z and AA too narrow) and the info_after_id place (AB)  # R42b: a date v0.3.1 to v0.4.1 restarted under an open more_info task: the guard (S), the repair's days (T), the run's repair (U), the window reader (V), the repair at tasks done (W) and dismiss (X)  # R42: resume date (A-C), retry mark and H023 (D-H), no outside text (I-M), tests/helpers.py shutdown_pool (N-P), tests/model_invariants.py I32 and reach (Q, R)  # R41b: greeting = the connection's own address (H), IPv6 literal (I), last resort (J)  # R41: EHLO name (A-C), tests/helpers.py shutdown_pool (D-G)  # R37b: H024 (E)  # R37: review 36 (A-B finding 1, C-D finding 2; R35L, R35M, R36G moved)  # R36b: a reply the next run applies (H, I)  # R36: review 35 (A-C finding 1, D-E finding 2, F-G finding 3; R35H, R35J, R35L moved)  # R35: the program decides when closing is safe (A-O; R32F, R33A, R33B and R34A-G gone with their text)  # R34: a run the kill switch does not stop (A, B, F), no other task named (C, D, E, G)  # R33: next real run before cases close  # R32: F6 (A), F7 (B), F1 (C-G)  # R31: part 1 (A-N, T), part 3 (O-S)  # R24A-M: FIX150; R20-A: wording; R20-B: FIX132; R20-C: FIX133; R21: FIX135; R22: FIX138 (R21A replaced by R22A), R22E-I: FIX139; R22B/E/F/H gone and R23A-F added: FIX141; R23G-I added: FIX142; R23J-M added: FIX143; R25A-H: FIX155; R26A-H: FIX159
        import importlib
        for name, ids in self.mc.KILLERS.items():
            self.assertTrue(ids, name)
            for test_id in ids:
                module, cls, method = test_id.rsplit(".", 2)
                holder = getattr(importlib.import_module(module), cls)
                self.assertTrue(hasattr(holder, method), test_id)

    def test_each_mutation_text_occurs_once_in_the_product_and_changes_it(self):
        for name, (rel, old, new, _what) in self.mc.MUTATIONS.items():
            source = (model.ROOT / "brokerrights" / rel).read_bytes()
            self.assertEqual(source.count(old.encode("utf-8")), 1, name)
            self.assertNotEqual(old, new, name)

    def test_apply_mutation_edits_a_copy_exactly_once_and_refuses_an_unknown_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "brokerrights").mkdir()
            rel, old, new, _what = self.mc.MUTATIONS["M2b"]
            target = root / "brokerrights" / rel
            target.write_bytes(("x = 1\r\n" + old + "y = 2\r\n").encode("utf-8"))
            self.assertEqual(self.mc.apply_mutation(root, "M2b"), rel)
            self.assertEqual(target.read_bytes(), ("x = 1\r\n" + new + "y = 2\r\n").encode("utf-8"))  # CRLF kept
            with self.assertRaises(RuntimeError):  # the old text is gone: not exactly once
                self.mc.apply_mutation(root, "M2b")

    def test_a_result_is_killed_only_by_an_assertion_failure(self):
        self.assertEqual(self.mc.classify(0, "OK"), "survived")
        self.assertEqual(self.mc.classify(1, "FAIL: test_m1 (x)\nAssertionError: 1 != 2"), "killed")
        self.assertEqual(self.mc.classify(1, "ERROR: test_m2 (x)\nTypeError: nope"), "errored")
        self.assertEqual(self.mc.classify(1, ""), "errored")

    def test_a_mutation_that_the_tests_do_not_notice_survives_and_exits_1(self):
        # a test that passes whatever the product does: the mutation survives; the command fails
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            (source / "brokerrights").mkdir(parents=True)
            (source / "tests").mkdir()
            rel, old, _new, _what = self.mc.MUTATIONS["M2b"]
            (source / "brokerrights" / rel).write_bytes(old.encode("utf-8"))
            (source / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (source / "tests" / "test_always.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
                "    def test_fail(self):\n        self.assertEqual(1, 2)\n", encoding="utf-8")
            survived = self.mc.run_one("M2b", ["tests.test_always.T.test_ok"], source)
            killed = self.mc.run_one("M2b", ["tests.test_always.T.test_fail"], source)
        self.assertEqual(survived["result"], "survived")
        self.assertEqual(killed["result"], "killed")


class Round15Checks(unittest.TestCase):
    """FIX102 (round 15, model first): the pure checks I20 to I23 and the compare of a twin whose letters differ."""

    def test_i20_flags_a_window_that_reads_unanswered_though_a_reviewed_reply_came_inside_it(self):
        day = _dt.date
        base = {"case": "BR-A", "due": day(2027, 4, 18), "outcome": "missed", "days": [day(2027, 4, 7)]}
        self.assertEqual(len(model.check_i20([base])), 1)
        self.assertIn("2027-04-07", model.check_i20([base])[0])
        self.assertEqual(len(model.check_i20([dict(base, outcome="answered_late")])), 1)
        self.assertEqual(model.check_i20([dict(base, outcome="met")]), [])  # read as met: right
        self.assertEqual(model.check_i20([dict(base, days=[day(2027, 4, 19)])]), [])  # the reply came after the window
        self.assertEqual(model.check_i20([dict(base, days=[])]), [])  # no reviewed reply
        self.assertEqual(model.check_i20([dict(base, due=None)]), [])

    def test_i21_wants_a_waiting_or_sent_erasure_letter_after_a_release(self):
        self.assertEqual(len(model.check_i21(["cancelled"])), 1)
        self.assertEqual(len(model.check_i21([])), 1)
        self.assertEqual(len(model.check_i21(["cancelled", "failed"])), 1)
        for state in ("planned", "drafted", "sending", "send_unknown", "sent"):
            self.assertEqual(model.check_i21(["cancelled", state]), [], state)

    def test_i22_flags_a_letter_row_made_after_the_case_closed(self):
        self.assertEqual(model.check_i22({"BR-A": set(), "BR-B": set()}), [])
        bad = model.check_i22({"BR-A": {7}, "BR-B": set()})
        self.assertEqual(len(bad), 1)
        self.assertIn("BR-A", bad[0])

    def test_i23_flags_a_stage_below_erasure_sent_when_the_erasure_letter_went_out(self):
        base = {"ref": "BR-A", "stage": "access_sent", "erasure_sent": True}
        self.assertEqual(len(model.check_i23([base])), 1)
        self.assertEqual(len(model.check_i23([dict(base, stage="erasure_queued")])), 1)
        for stage in ("erasure_sent", "escalation_ready", "complaint_filed", "needs_address", "closed_no_data"):
            self.assertEqual(model.check_i23([dict(base, stage=stage)]), [], stage)
        self.assertEqual(model.check_i23([dict(base, erasure_sent=False)]), [])  # nothing was sent

    def test_a_twin_whose_letters_differ_is_compared_on_the_access_silence_pack_only(self):
        late = frozenset({("pack", 0, "silence_access", "ready"), ("pack", 0, "silence_erasure", "ready"),
                          ("letter", 0, "reminder", "waiting"), ("window", 0, "statutory_response", "2027-04-01")})
        self.assertEqual(model.keep_unexplained_by_letters(late), frozenset({("pack", 0, "silence_access", "ready")}))
        self.assertEqual(model.check_c1(model.keep_unexplained_by_letters(late),
                                        model.keep_unexplained_by_letters(frozenset())),
                         ["only with the late review: ('pack', 0, 'silence_access', 'ready')"])

    def test_the_clock_of_a_same_second_sequence_does_not_tick_within_an_event(self):
        seen = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                row = conn.execute(
                    "SELECT m.received_at, r.sent_at FROM messages m JOIN requests r ON r.kind = 'erasure_objection' "
                    "WHERE m.direction = 'in'").fetchone()
            finally:
                conn.close()
            if row:
                seen["row"] = tuple(row)
        events = [("run_real",), ("time", 34), ("reply", 0, "data_provided", "ref"), ("run_real",)]
        model.play(["pt-people"], events, probe, False, round15=True, same_second=True)
        received, sent = seen["row"]
        self.assertEqual(received, sent, seen)  # one instant: what the product reads as "answers nobody" (m1)
        seen.clear()
        model.play(["pt-people"], events, probe, False, round15=True)
        received, sent = seen["row"]
        self.assertGreater(sent, received, seen)  # FIX97's clock: the letter is stamped after the reply it follows


class Round15Findings(unittest.TestCase):
    """FIX102 (model first): the scenarios of the round-15 review fired against the product at dd2cd85.

    Flipped in FIX103 to FIX106: none fires now, and the sequences are judged in the strict random tier too."""

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round15=True)

    def _items(self, invariant, start):
        return [i for i in self.summary["round15_findings"] if i["invariant"] == invariant and i["name"].startswith(start)]

    def test_every_scenario_runs_only_when_asked_and_names_its_invariant(self):
        self.assertEqual([i["name"] for i in self.summary["round15_findings"]],
                         [i["name"] for i in model.ROUND15_FINDINGS])
        self.assertEqual([i["name"] for i in self.summary["round15_findings"] if i["fires"]], [])  # flipped in FIX106
        for seed in range(1, 6):  # the strict random tier judges I20 to I23 (FIX106)
            self.assertTrue(model.generate(seed, round14=True)["round15"])
            self.assertNotIn("round15", model.generate(seed))
        self.assertEqual({i["invariant"] for i in model.ROUND15_FINDINGS}, {"I18", "I20", "I21", "C1"})
        self.assertEqual(len({i["name"] for i in model.ROUND15_FINDINGS}), len(model.ROUND15_FINDINGS))
        self.assertEqual(model.run(0, 1, fixed=False, round14=True)["round15_findings"], [])  # not in the suite tier
        for item in model.ROUND15_FINDINGS:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin"])

    def test_a_late_reviewed_reply_no_longer_leaves_the_reminder_window_missed(self):  # flipped in FIX103 (R15-A)
        for start in ("R15-A: a data reply inside", "R15-A: a data reply before", "R15-A: a data reply in time"):
            (item,) = self._items("I20", start)
            self.assertFalse(item["fires"], item)
            self.assertEqual(item["detail"], "")

    def test_the_twin_no_longer_fires_for_a_late_reviewed_reply_also_when_the_two_runs_sent_different_letters(self):  # flipped in FIX103 (R15-A)
        inside = self._items("C1", "R15-A: the same reply")
        before = self._items("C1", "R15-A: a reply before")
        for (item,) in (inside, before):
            self.assertFalse(item["fires"], item)
            self.assertNotIn("only with the late review", item["detail"])
        # the reply before the reminder: the review on arrival never sends the reminder, so the two runs sent
        # different letters, and FIX97's compare used to skip the pair (the scenario stayed green)
        (scenario,) = [i for i in model.ROUND15_FINDINGS if i["name"].startswith("R15-A: a reply before")]
        skipped = model.play(scenario["brokers"], scenario["events"], None, False, round14=True, twin=True)
        self.assertIsNone(skipped, None if skipped is None else f"{skipped.invariant}: {skipped.detail}")

    def test_a_release_after_a_gate_cancelled_erasure_and_a_mode_switch_no_longer_queues_nothing(self):  # flipped in FIX104 (R15-B)
        (item,) = self._items("I21", "R15-B")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")

    def test_a_reply_stamped_in_the_second_a_later_letter_left_no_longer_answers_nobody(self):  # flipped in FIX104 (m1)
        (item,) = self._items("I18", "m1")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")
        # the plain round-14 clock never showed it: the same events stay clean
        (scenario,) = [i for i in model.ROUND15_FINDINGS if i["name"].startswith("m1")]
        hidden = model.play(scenario["brokers"], scenario["events"], None, False, round14=True)
        self.assertIsNone(hidden, None if hidden is None else f"{hidden.invariant}: {hidden.detail}")

    def test_only_a_substantive_late_reply_is_compared_when_the_two_runs_sent_different_letters(self):
        # seed 57 of the strict random tier (FIX106): the late run's sent reminder keeps a window re-dated to the
        # extended date plus the grace, which has ended, so the access silence is real there and not in the early run
        events = [("run_real",), ("time", 2), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 32),
                  ("run_real",), ("time", 15), ("run_real",), ("time", 33), ("run_real",), ("time", 15),
                  ("run_real",), ("review", 0, "extension"), ("run_real",)]
        found = model.play(["pt-people"], events, None, False, round15=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        # seed 3003: a notice reviewed late as a refusal leaves the access silence pack ready beside the refusal's.  That
        # is a DEFECT of the product at 3a2ab90, not a known limit (FIX107b removed the exclusion): the round-16 option
        # judges it, and since FIX111 so does the random tier (round15 with a substantive review).
        events = [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
                  ("run_real",), ("time", 15), ("run_real",), ("file_outside", 0), ("review", 1, "refused"),
                  ("run_real",), ("reply", 0, "data_provided", "domain"), ("run_real",)]
        found = model.play(["pt-people", "tempfail"], events, None, False, round15=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        found = model.play(["pt-people", "tempfail"], events, None, False, round16=True, twin=True)  # FIX109 (flipped)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_command_prints_each_scenario(self):
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round15_findings": self.summary["round15_findings"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        self.assertEqual(out.getvalue().count("round 15: "), len(model.ROUND15_FINDINGS))
        self.assertIn("round 15: I21 does NOT fire", out.getvalue())
        self.assertNotIn("fires (step", out.getvalue().split("round 15: ")[1])


class Round15Killers(unittest.TestCase):
    """FIX102: the product mutants the round-15 review kept alive in the model tier, each killed by a fixed sequence
    or a direct test.  Each passes on the product as it stands and FAILS, on an assertion, with its mutation applied
    (the review's texts: ST3, SP2, SP4, OE1, OE2, OE3, OE5, OE6)."""

    def _clean(self, slugs, events, draft=False):
        found = model.play(slugs, events, None, draft, round15=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_replay_rule_d_a_sent_erasure_letter_keeps_the_stage_erasure_sent(self):  # ST3
        # the erasure letter of the silence has gone out; the extension notice, reviewed afterwards, withdraws the
        # access silence and must leave the case at erasure_sent (I23), not at access_sent
        events = [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
                  ("run_real",), ("time", 15), ("run_real",), ("review", 0, "extension"), ("run_real",)]
        seen = {}

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    seen["stage"] = conn.execute("SELECT stage FROM cases").fetchone()[0]
                    seen["erasure"] = conn.execute("SELECT state FROM requests WHERE kind = 'erasure_objection'"
                                                   ).fetchone()[0]
                finally:
                    conn.close()
        found = model.play(["pt-people"], events, probe, False, round15=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(seen, {"stage": "erasure_sent", "erasure": "sent"})

    def test_one_erasure_letter_per_chain_keyed_on_the_chain_root(self):  # OE5
        _inv, _name, slugs, events = [i for i in model.ROUND14_FINDINGS if i[0] == "I13"][0]
        self._clean(slugs, events)

    def test_the_stage_check_does_not_fire_on_the_late_review_of_a_reply_before_the_escalation(self):
        # the check of ST3 must be silent where no erasure letter went out: a late data reply to the reminder
        events = [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "data_provided", "linked"),
                  ("run_real",), ("time", 15), ("run_real",)]
        self._clean(["pt-people"], events)


class Round15Direct(wp13._FollowupBase):
    """FIX102: direct tests of the guards that no model sequence can show, because the model cannot reach the state
    they guard (a letter keyed on a ref an earlier build used, a selector the run never reaches with a held letter)."""

    _today = wp13.TestTime._today
    _step = wp13.TestTime._step
    _window = wp13.TestTime._window
    _sent_reminder = wp13.TestTime._sent_reminder

    LEGACY = "BR-ABCDEFGH-10"  # an erasure letter of an earlier build: keyed on the reminder's ref (-09), not the root

    def _legacy_erasure(self):
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(wp13.ACCESS_REF, "2027-04-08", "2027-04-22")
        return self._request(self.case, "erasure_objection", self.LEGACY, "BR-ABCDEFGH-09", receipt="2027-04-20")

    def _erasure_refs(self):
        return [r["ref"] for r in self._requests("erasure_objection")]

    def test_the_silence_escalation_plans_no_second_erasure_letter_when_one_exists_under_another_key(self):
        self._legacy_erasure()
        self._step("2027-04-23")
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        self.assertEqual(self._erasure_refs(), [self.LEGACY])

    def test_the_silence_escalation_writes_no_second_draft_when_a_letter_exists_under_another_key(self):
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self._legacy_erasure()
        self._step("2027-04-23")
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        self.assertEqual(self._tasks("erasure_draft"), [])
        self.assertEqual(self._erasure_refs(), [self.LEGACY])

    def test_a_data_reply_plans_no_second_erasure_letter_when_one_exists_under_another_key(self):
        self._legacy_erasure()
        self._msg("data_provided", day="2027-04-03")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        self.assertEqual([i["kind"] for i in self._rows("SELECT kind FROM incidents WHERE kind = 'data_held'")],
                         ["data_held"])  # the effect ran
        self.assertEqual(self._erasure_refs(), [self.LEGACY])

    def test_a_data_reply_writes_no_second_draft_when_a_draft_exists_under_another_key(self):
        self.cfg["routine"]["draft_erasure_on_silence"] = True
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        followup._open_task(self.conn, "erasure_draft", self.case, followup._DRAFT_KEY + "BR-ABCDEFGH-09",
                            {"request_ref": "BR-ABCDEFGH-09"})
        self._msg("data_provided", day="2027-04-03")
        self._today("2027-04-25")
        followup.handle_messages(self._ctx())
        self.assertEqual([i["kind"] for i in self._rows("SELECT kind FROM incidents WHERE kind = 'data_held'")],
                         ["data_held"])
        self.assertEqual(len(self._tasks("erasure_draft")), 1)

    def test_no_letter_is_planned_on_a_closed_case_and_one_is_on_an_open_case(self):  # SP4
        broker = self._rows("SELECT * FROM brokers")[0]

        def plan(kind):
            with db.transaction(self.conn):
                return routine.insert_planned(
                    self.conn, case_row=self._case_now(), broker_row=broker, kind=kind, parent_ref=wp13.ACCESS_REF,
                    contact_id=self.old_contact, dry=True)
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data' WHERE id = ?", (self.case["id"],))
        before = len(self._rows("SELECT id FROM requests"))
        self.assertIsNone(plan("reminder"))
        self.assertEqual(len(self._rows("SELECT id FROM requests")), before)
        self.conn.execute("UPDATE cases SET stage = 'access_sent' WHERE id = ?", (self.case["id"],))
        self.assertIsNotNone(plan("reminder"))

    def test_the_selector_leaves_out_the_letters_of_a_closed_and_of_a_paused_case(self):  # SP2
        letter = self._request(self.case, "reminder", "BR-ABCDEFGH-09", wp13.ACCESS_REF, receipt="2027-04-08")
        self.conn.execute("UPDATE requests SET state = 'drafted', sent_at = NULL WHERE id = ?", (letter["id"],))
        self.assertEqual([r["id"] for r in mailer._select_sendable(self.conn)], [letter["id"]])  # an open case
        self.conn.execute("UPDATE cases SET paused_at = ? WHERE id = ?", (util.utcnow_iso(), self.case["id"]))
        self.assertEqual(mailer._select_sendable(self.conn), [])
        self.conn.execute("UPDATE cases SET paused_at = NULL, stage = 'closed_no_data' WHERE id = ?",
                          (self.case["id"],))
        self.assertEqual(mailer._select_sendable(self.conn), [])

    def test_same_second_unit_a_reply_stamped_when_a_later_letter_left_answers_the_earlier_letter(self):
        # m1, flipped in FIX104: the reply belongs to the EARLIER letter (9a48e5a did); at dd2cd85 it answered nobody,
        # so the effect and the deadline read it differently (the model's I18 showed the consequence)
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        letter = self._request(self.case, "reminder", "BR-ABCDEFGH-09", wp13.ACCESS_REF, receipt="2027-04-08")
        self.conn.execute("UPDATE requests SET sent_at = '2027-04-08T12:00:00Z' WHERE id = ?", (letter["id"],))
        same = followup._request_by_date(self.conn, int(self.case["id"]), "2027-04-08T12:00:00Z")
        self.assertEqual(same["ref"], wp13.ACCESS_REF)
        # a reply stamped in the second the FIRST letter left, with no earlier letter, answers nobody (F3)
        self.assertIsNone(followup._request_by_date(self.conn, int(self.case["id"]), "2027-03-05T10:00:00Z"))
        later = followup._request_by_date(self.conn, int(self.case["id"]), "2027-04-08T12:00:01Z")
        self.assertEqual(later["ref"], "BR-ABCDEFGH-09")  # a second later it is the reminder's, as it must be
        earlier = followup._request_by_date(self.conn, int(self.case["id"]), "2027-04-08T11:59:59Z")
        self.assertEqual(earlier["ref"], wp13.ACCESS_REF)

    def test_m3_a_readdress_letter_gets_no_reminder_after_a_timely_access_extension(self):
        # flipped in FIX103 (m3): the extension notice (in time, reviewed on arrival) owns the date of the whole chain;
        # at dd2cd85 the reminder of the readdress letter was still planned from the readdress letter's own date (the
        # send gate, which reads the chain root, cancelled it only later)
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-05T10:00:00Z'")
        readdress = self._request(self.case, "readdress", "BR-ABCDEFGH-02", wp13.ACCESS_REF, receipt="2027-03-07")
        self.conn.execute("UPDATE requests SET sent_at = '2027-03-07T10:00:00Z' WHERE id = ?", (readdress["id"],))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", readdress["id"])[0],
                              _dt.date(2027, 3, 7))
        self._msg("extension", day="2027-03-20")
        self._step("2027-03-20")
        self.assertEqual([r["kind"] for r in self._rows("SELECT kind FROM deadlines WHERE kind = 'extended_response'")],
                         ["extended_response"])  # the notice was applied to the access request
        self._step("2027-04-10")  # past the readdress letter's own date plus the grace, before the extended date
        live = [(r["parent_ref"], r["state"]) for r in self._requests("reminder") if r["state"] != "cancelled"]
        self.assertEqual(live, [])


class Round16Checks(unittest.TestCase):
    """FIX107 (round 16, model first): the pure check I24 and the paths the round-16 sequences need."""

    def test_i24_flags_a_cancelled_erasure_letter_whose_ground_remains_and_nothing_replaced(self):
        base = {"case": "BR-A", "reason": "send gate: the response date moved", "ground": True, "replaced": False}
        bad = model.check_i24([base])
        self.assertEqual(len(bad), 1)
        self.assertIn("BR-A", bad[0])
        self.assertIn("send gate: the response date moved", bad[0])
        self.assertEqual(model.check_i24([dict(base, ground=False)]), [])  # the date really moved: no ground left
        self.assertEqual(model.check_i24([dict(base, replaced=True)]), [])  # another erasure letter waits or went out
        self.assertEqual(model.check_i24([]), [])

    def test_the_round_16_paths_have_their_sql_and_stay_out_of_the_older_tables(self):
        self.assertEqual(set(model.PATH_SQL16), set(model.KEY_PATHS16))
        self.assertFalse(set(model.KEY_PATHS16) & set(model.KEY_PATHS))  # the suite tier does not judge them (R3)
        self.assertEqual(model.reach_failures({k: 2 for k in model.KEY_PATHS16}, 100, keys=model.KEY_PATHS16), [])
        self.assertEqual(model.reach_failures({}, 100, keys=model.KEY_PATHS16),
                         [f"{key} (0 of 100)" for key in model.KEY_PATHS16])

    def test_every_round_16_start_builds_the_path_it_is_named_for(self):
        paths = {"readdress_extension": "readdress_extension", "refused_in_window": "late_substantive_reply",
                 "no_data_in_window": "late_substantive_reply", "moved_after_extension": "readdress_after_extension"}
        self.assertEqual(set(paths), set(model.ROUND16_STATES))
        for name, path in paths.items():
            prefix, draft, lead = model.ROUND16_STATES[name]
            seen = {}

            def probe(runner, step, event, prefix=prefix, seen=seen, path=path):
                if step == len(prefix) - 1:
                    conn = runner._conn()
                    try:
                        seen["hit"] = conn.execute(model.PATH_SQL16[path]).fetchone() is not None
                    finally:
                        conn.close()
            found = model.play([lead], prefix, probe, draft, round14=True)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
            self.assertTrue(seen.get("hit"), f"{name} does not build {path}")

    def test_the_generator_starts_from_each_of_them_in_at_least_two_percent_of_the_sequences(self):
        starts = dict.fromkeys(model.ROUND16_STATES, 0)
        for seed in range(1, 401):
            seq = model.generate(seed, 12, round14=True, round16=True)
            self.assertTrue(seq["round16_paths"])
            self.assertTrue(seq["check16"])  # FIX111: I24 and the widened twin are judged in the random tier
            self.assertNotIn("round16", seq)  # the chain check I25 stays with the fixed sequences
            for name in starts:
                prefix = model.ROUND16_STATES[name][0]
                starts[name] += seq["events"][:len(prefix)] == prefix
        self.assertEqual([name for name, n in starts.items() if n < 0.02 * 400], [], starts)

    def test_only_a_round_16_sequence_draws_a_moved_reply_after_an_extension(self):
        moved = after_extension = 0
        for seed in range(1, 401):
            events = model.generate(seed, 12, round14=True, round16=True)["events"]
            moved += any(e[0] in ("reply", "reply_readdress") and e[2] == "moved" for e in events)
            after_extension += any(e[:3] == ("reply", 0, "moved") for e in events) and any(
                e[0] == "reply" and e[2] == "extension" for e in events)
            self.assertFalse(any(e[0].startswith("reply") and e[2] == "moved"
                                 for e in model.generate(seed, 12, round14=True)["events"]))
        self.assertGreaterEqual(moved, 0.02 * 400)
        self.assertGreaterEqual(after_extension, 0.02 * 400)

    def test_the_older_sequences_are_the_same_with_or_without_the_round_16_option_off(self):
        for seed in range(1, 40):
            self.assertEqual(model.generate(seed, 12, round14=True), model.generate(seed, 12, round14=True, round16=False))
            self.assertNotIn("round16_paths", model.generate(seed, 12, round14=True))
            self.assertEqual(model.generate(seed, 12), model.generate(seed, 12, round14=False, round16=True))

    def test_a_round_16_run_reaches_both_paths_in_two_percent_and_prints_the_table(self):
        import concurrent.futures
        counts, total, readdress = {}, 0, [0, 0]
        pool = concurrent.futures.ProcessPoolExecutor(  # FIX117: spawn, stacks printed at the limit, no unbounded wait
            max_workers=2, mp_context=helpers.pool_context(), initializer=helpers.watch_worker,
            initargs=(helpers.POOL_LIMIT,))
        try:
            jobs = [pool.submit(model.run, 25, first, 12, fixed=False, round14=True, round16=True,
                                refusal_check=False, reach_check=False) for first in (1, 26)]
            for job in jobs:
                summary = helpers.result_within(job, helpers.POOL_LIMIT, "round-16 reach run")
                total += summary["reach_total"]
                for key, number in summary["reach"].items():
                    counts[key] = counts.get(key, 0) + number
                tried, refused = summary["refusals"].get("reply_readdress", [0, 0])
                readdress[0] += tried
                readdress[1] += refused
        finally:
            helpers.shutdown_pool(pool)
        print("\n" + model.reach_line(counts, total, model.KEY_PATHS16, "REACH OF THE ROUND 16 CODE PATHS"))
        print(f"reply_readdress: {readdress[0] - readdress[1]} applied of {readdress[0]} tried")
        self.assertEqual(total, 50)
        # FIX107b: the long tier refused reply_readdress 21 of 21 times; a round-16 run gives it a readdress chain to answer
        self.assertGreater(readdress[0] - readdress[1], 0, "reply_readdress was refused every time")
        self.assertEqual(model.reach_failures(counts, total, keys=model.KEY_PATHS16), [],
                         model.reach_line(counts, total, model.KEY_PATHS16))

    def test_a_round_16_run_judges_r3_for_the_round_16_paths_only_when_asked(self):
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 1), \
                mock.patch.object(model, "reach_failures", return_value=[]) as judged:
            model.run(1, 1, 8, fixed=False, round14=True)
            self.assertEqual(judged.call_args.kwargs["keys"], model.KEY_STATES + model.KEY_PATHS)
            model.run(1, 1, 8, fixed=False, round14=True, round16=True)
            self.assertEqual(judged.call_args.kwargs["keys"],
                             model.KEY_STATES + model.KEY_PATHS + model.KEY_PATHS16)


class Round16Findings(unittest.TestCase):
    """FIX107 (model first): the scenarios of the round-16 review FIRE against the product at 3a2ab90.

    FIX111 flipped the last of them: none fires, I24 and the widened twin are judged in every random sequence of a
    round-16 run, and the findings (which also judge I25) stay as fixed sequences."""

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round14=True, round15=True, round16=True)

    def _items(self, invariant, start):
        return [i for i in self.summary["round16_findings"] if i["invariant"] == invariant and i["name"].startswith(start)]

    def test_every_scenario_runs_only_when_asked_and_names_its_invariant(self):
        self.assertEqual([i["name"] for i in self.summary["round16_findings"]],
                         [i["name"] for i in model.ROUND16_FINDINGS])
        self.assertEqual(len(model.ROUND16_FINDINGS), 12)  # R16-1, 9 twins (3 classes x 3 moments), 16b-1, 16b-2
        self.assertEqual({i["invariant"] for i in model.ROUND16_FINDINGS}, {"I24", "C1", "I25", "I21"})
        self.assertEqual(len({i["name"] for i in model.ROUND16_FINDINGS}), len(model.ROUND16_FINDINGS))
        self.assertEqual(model.run(0, 1, fixed=False, round14=True, round15=True)["round16_findings"], [])
        for item in model.ROUND16_FINDINGS:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin"])
        # FIX108 fixed R16-1 and 16b-1, FIX109 R16-2 (all nine twins), FIX111 16b-2: none fires
        self.assertEqual([i["name"][:6] for i in self.summary["round16_findings"] if not i["fires"]],
                         ["R16-1:", "R16-2:", "R16-2:", "16b-1:", "16b-2:"] + ["R16-2b"] * 7)
        self.assertEqual([i["name"][:6] for i in self.summary["round16_findings"] if i["fires"]], [])

    def test_an_extension_on_a_readdress_letter_leaves_the_gate_the_silence_erasure(self):  # FIX108 (R16-1, flipped)
        (item,) = self._items("I24", "R16-1")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")
        # the sequence stays as a regression: the round-16 option judges I24 and the product passes
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["invariant"] == "I24"]
        found = model.play(scenario["brokers"], scenario["events"], None, False, round16=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_a_late_reviewed_refused_reply_leaves_no_ready_silence_pack(self):  # FIX109 (R16-2, flipped)
        (item,) = self._items("C1", "R16-2: a refused reply")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "C1: ")  # no difference to name

    def test_a_late_reviewed_no_data_reply_leaves_no_ready_silence_pack(self):  # FIX109 (R16-2, flipped)
        (item,) = self._items("C1", "R16-2: a no_data reply")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "C1: ")  # no difference to name

    def test_a_readdress_letter_made_after_an_extension_gets_no_reminder_before_the_extended_date(self):  # FIX108 (16b-1, flipped)
        (item,) = self._items("I25", "16b-1")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")
        # the old check reads the parent letter's own rows (the readdress letter's, due long before): it stays quiet;
        # the round-16 option reads the chain's current response date and the product now passes it
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["invariant"] == "I25"]
        for option in ({"round15": True}, {"round16": True}):
            found = model.play(scenario["brokers"], scenario["events"], None, False, **option)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_one_release_of_a_draft_after_a_gate_cancelled_letter_sends_through_the_run_that_follows(self):  # FIX111 (16b-2, flipped)
        (item,) = self._items("I21", "16b-2")
        self.assertFalse(item["fires"], item)
        self.assertEqual(item["detail"], "")
        # at the release the row is planned and counts as live (R15-B stays closed); the run after it is judged too
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["name"].startswith("16b-2")]
        found = model.play(scenario["brokers"], scenario["events"], None, False, round15=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_run_after_a_release_counts_a_letter_that_waits_for_a_retry_but_not_a_cancelled_one(self):
        # the broker's mailbox answers 451: the released letter is ``failed`` with a tempfail reason and attempts left, it
        # waits.  Without that, the model called a letter that goes out on the next retry "nothing queued" (FIX111)
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["name"].startswith("16b-2")]
        seen = {}

        def probe(runner, step, event):
            if event[0] == "run_real" and runner.released == set() and step == len(scenario["events"]) - 1:
                conn = runner._conn()
                try:
                    seen["rows"] = [tuple(r) for r in conn.execute(
                        "SELECT state, state_reason, attempts FROM requests WHERE kind = 'erasure_objection'")]
                finally:
                    conn.close()
        found = model.play(scenario["brokers"], scenario["events"], probe, False, round16=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertTrue(any(s == "failed" and str(r).startswith("tempfail") and a < 3 for s, r, a in seen["rows"]),
                        seen)

    def test_the_twin_passes_for_every_substantive_class_and_moment(self):  # FIX109 (R16-2, no exclusion, flipped)
        twins = [i for i in self.summary["round16_findings"] if i["invariant"] == "C1"]
        self.assertEqual(len(twins), 9)
        cells = {(i["name"].split(" a ")[1].split(" ")[0], i["name"].split(" reply ")[1].split(", reviewed")[0])
                 for i in twins}
        self.assertEqual(cells, {(c, w) for c in ("refused", "no_data", "erasure_confirmed")
                                 for w in ("inside the reminder window", "before the reminder left", "in time")})
        self.assertEqual([i["name"] for i in twins if i["fires"]], [])
        for item in twins:
            self.assertEqual(item["detail"], "C1: ")  # no difference to name

    def test_the_twin_judges_every_substantive_class_in_a_round_15_and_a_round_16_sequence(self):
        for start in ("R16-2: a refused reply", "R16-2: a no_data reply"):
            (scenario,) = [i for i in model.ROUND16_FINDINGS if i["name"].startswith(start)]
            # since FIX111 the compare of two runs that sent different letters covers every substantive class, round 15 too
            plain = model.play(scenario["brokers"], scenario["events"], None, False, round15=True, twin=True)
            self.assertIsNone(plain, None if plain is None else f"{plain.invariant}: {plain.detail}")
            wide = model.play(scenario["brokers"], scenario["events"], None, False, round16=True, twin=True)
            self.assertIsNone(wide, None if wide is None else f"{wide.invariant}: {wide.detail}")  # FIX109: the product passes

    def test_i24_is_judged_only_with_the_round_16_option_and_the_fixed_product_passes_it(self):
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["invariant"] == "I24"]
        for option in ({"round15": True}, {"round16": True}):
            found = model.play(scenario["brokers"], scenario["events"], None, False, **option)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_supersede_replay_holds_on_a_readdress_chain(self):
        # rules a to e of FIX98 (I2, I5, I13, I23 and the twin) on a readdress chain: the extension notice to the readdress
        # letter, reviewed after the escalation, and the silence erasure letter that went out stays at erasure_sent
        events = [("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0), ("run_real",),
                  ("reply_readdress", 0, "extension", "domain"), ("run_real",), ("time", 34), ("run_real",),
                  ("time", 15), ("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 3),
                  ("run_real",), ("time", 95), ("run_real",), ("time", 20), ("run_real",)]
        found = model.play(["es-lists"], events, None, False, round16=True, twin=True)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_command_prints_each_scenario(self):
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round16_findings": self.summary["round16_findings"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertEqual(text.count("round 16: "), len(model.ROUND16_FINDINGS))
        self.assertIn("round 16: I24 does NOT fire", text)
        self.assertIn("round 16: C1 does NOT fire", text)
        self.assertIn("round 16: I25 does NOT fire", text)
        self.assertIn("round 16: I21 does NOT fire", text)
        self.assertNotIn("fires (step", text.split("round 16: ")[1])
        self.assertIn("REACH OF THE ROUND 16 CODE PATHS", text)


class Round16Direct(unittest.TestCase):
    """FIX111: one sequence of ``ROUND16_FINDINGS`` each, played alone (a few seconds, no class set-up), so that a mutation
    of a round-16 fix is killed by the model on an assertion: the product passes each, the broken product does not."""

    def _clean(self, start, **option):
        (scenario,) = [i for i in model.ROUND16_FINDINGS if i["name"].startswith(start)]
        found = model.play(scenario["brokers"], scenario["events"], None, scenario["draft"],
                           twin=scenario["twin"], same_second=scenario["same_second"], round16=True, **option)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_r16_1_the_gate_reads_the_chains_current_response_date(self):
        self._clean("R16-1:")

    def test_16b_1_a_readdress_letter_made_after_an_extension_waits_for_the_extended_date(self):
        self._clean("16b-1:")

    def test_r16_2_a_late_reviewed_refused_reply_leaves_no_silence_pack(self):
        self._clean("R16-2: a refused reply")

    def test_r16_2_a_late_reviewed_no_data_and_erasure_confirmed_reply_leave_no_silence_pack(self):
        self._clean("R16-2: a no_data reply")
        self._clean("R16-2b: a erasure_confirmed reply inside the reminder window")

    def test_16b_2_one_release_after_a_gate_cancelled_letter_sends_it(self):
        self._clean("16b-2:")


class Round17Checks(unittest.TestCase):
    """FIX112 (round 17, model first): the pure checks I26 and I27, the twin over every silence pack and the paths."""

    def test_i26_flags_two_reminders_that_chase_one_missed_date_of_one_chain(self):
        one = {"chain": "BR-A from BR-A-01", "date": "2027-04-05", "ref": "BR-A-03"}
        two = dict(one, ref="BR-A-04")
        bad = model.check_i26([one, two])
        self.assertEqual(len(bad), 1)
        self.assertIn("BR-A-03, BR-A-04", bad[0])
        self.assertIn("2027-04-05", bad[0])
        self.assertEqual(model.check_i26([one]), [])
        self.assertEqual(model.check_i26([one, dict(two, date="2027-06-06")]), [])  # an extension moved the date
        self.assertEqual(model.check_i26([one, dict(two, chain="BR-A from BR-A-05")]), [])  # another chain
        self.assertEqual(model.check_i26([]), [])

    def test_i27_flags_a_window_that_has_ended_and_does_not_read_missed(self):
        day = _dt.date
        base = {"case": "BR-A", "due": day(2027, 4, 18), "status": "cancelled", "days": [day(2027, 4, 19)]}
        bad = model.check_i27([base])
        self.assertEqual(len(bad), 1)
        self.assertIn("reads cancelled", bad[0])
        self.assertIn("must read missed", bad[0])
        self.assertEqual(model.check_i27([dict(base, status="missed")]), [])  # missed stays missed
        self.assertEqual(model.check_i27([dict(base, days=[day(2027, 4, 18)])]), [])  # a reply on the last day is in time
        self.assertEqual(model.check_i27([dict(base, days=[])]), [])  # no reply at all: another check's business
        self.assertEqual(len(model.check_i27([dict(base, status="open")])), 1)

    def test_the_twin_keeps_every_silence_pack_only_in_a_round_17_sequence(self):
        items = frozenset({("pack", 0, "silence_access", "ready"), ("pack", 0, "silence_erasure", "ready"),
                           ("pack", 0, "other", "ready"), ("window", 0, "reminder_window", "2027-04-18"),
                           ("letter", 0, "reminder", "waiting")})
        self.assertEqual(model.keep_unexplained_by_letters(items), {("pack", 0, "silence_access", "ready")})
        self.assertEqual(model.keep_unexplained_by_letters(items, True),
                         {("pack", 0, "silence_access", "ready"), ("pack", 0, "silence_erasure", "ready")})

    def test_the_round_17_paths_have_their_sql_and_stay_out_of_the_older_tables(self):
        self.assertEqual(set(model.PATH_SQL17), set(model.KEY_PATHS17))
        self.assertFalse(set(model.KEY_PATHS17) & (set(model.KEY_PATHS) | set(model.KEY_PATHS16)))
        self.assertEqual(model.reach_failures({}, 100, keys=model.KEY_PATHS17),
                         [f"{key} (0 of 100)" for key in model.KEY_PATHS17])

    def test_every_round_17_start_builds_the_path_it_is_named_for(self):
        self.assertEqual(set(model.ROUND17_STATES), set(model.KEY_PATHS17))
        for name, (prefix, draft, lead) in model.ROUND17_STATES.items():
            seen = {}

            def probe(runner, step, event, prefix=prefix, seen=seen, name=name):
                if step == len(prefix) - 1:
                    conn = runner._conn()
                    try:
                        seen["hit"] = conn.execute(model.PATH_SQL17[name]).fetchone() is not None
                    finally:
                        conn.close()
            found = model.play([lead], prefix, probe, draft, round14=True)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
            self.assertTrue(seen.get("hit"), f"{name} does not build its path")

    def test_the_generator_starts_from_each_of_them_in_at_least_two_percent_and_only_when_asked(self):
        starts = dict.fromkeys(model.ROUND17_STATES, 0)
        added = 0
        for seed in range(1, 401):
            seq = model.generate(seed, 12, round14=True, round16=True, round17=True)
            self.assertTrue(seq["round17_paths"])
            self.assertTrue(seq["round17"])  # FIX116: I26, I27 and the all-silence-packs twin join the random tier
            # R31 (part 3.2): judged on the drawn sequence; _late_events may add up to 3 LATE_KINDS events after the draw (R42)
            events = [event for event in seq["events"] if event[0] not in model.LATE_KINDS]
            added = max(added, len(seq["events"]) - len(events))
            for name in starts:
                prefix = model.ROUND17_STATES[name][0]
                starts[name] += events[:len(prefix)] == prefix
        self.assertLessEqual(added, 3)  # R42: info_after_id is the third late event
        self.assertEqual([name for name, n in starts.items() if n < 0.02 * 400], [], starts)
        for seed in range(1, 40):  # without the option every sequence is the one of round 16
            self.assertEqual(model.generate(seed, 12, round14=True, round16=True),
                             model.generate(seed, 12, round14=True, round16=True, round17=False))
            self.assertNotIn("round17_paths", model.generate(seed, 12, round14=True, round16=True))
            self.assertEqual(model.generate(seed, 12, round14=True, round17=True), model.generate(seed, 12, round14=True))

    def test_a_round_17_run_judges_r3_for_the_round_17_paths_only_when_asked(self):
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 1), \
                mock.patch.object(model, "reach_failures", return_value=[]) as judged:
            model.run(1, 1, 8, fixed=False, round14=True, round16=True)
            self.assertEqual(judged.call_args.kwargs["keys"],
                             model.KEY_STATES + model.KEY_PATHS + model.KEY_PATHS16)
            model.run(1, 1, 8, fixed=False, round14=True, round16=True, round17=True)
            self.assertEqual(judged.call_args.kwargs["keys"],
                             model.KEY_STATES + model.KEY_PATHS + model.KEY_PATHS16 + model.KEY_PATHS17)


class Round17Findings(unittest.TestCase):
    """FIX112 (model first): the scenarios of the round-17 review fired against the product at d387319.

    The fixes (FIX113 to FIX115) turned each ``assertTrue(item["fires"])`` into ``assertFalse``, and since FIX116 the
    random tier judges I26, I27 and the all-silence-packs twin too; these stay as fixed regression sequences."""

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round14=True, round15=True, round16=True, round17=True,
                                findings16=False)

    def _items(self, start):
        found = [i for i in self.summary["round17_findings"] if i["name"].startswith(start)]
        self.assertTrue(found, start)
        return found

    def test_every_scenario_runs_only_when_asked_and_names_its_invariant(self):
        self.assertEqual([i["name"] for i in self.summary["round17_findings"]], [i["name"] for i in model.ROUND17_FINDINGS])
        self.assertEqual(len(model.ROUND17_FINDINGS), 11)  # R17-1: 3 moved dates + 1 extension; R17-2: 3 classes x 2 moments; R17-3
        self.assertEqual({i["invariant"] for i in model.ROUND17_FINDINGS}, {"I26", "C1", "I27"})
        self.assertEqual(len({i["name"] for i in model.ROUND17_FINDINGS}), len(model.ROUND17_FINDINGS))
        self.assertEqual(model.run(0, 1, fixed=False, round14=True, round15=True, round16=True,
                                   findings16=False)["round17_findings"], [])
        for item in model.ROUND17_FINDINGS:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin"])

    def test_a_moved_reply_soon_after_the_access_letter_gives_two_reminders_to_one_chain(self):  # R17-1
        items = self._items("R17-1")
        self.assertEqual(len(items), 4)
        for item in items:
            self.assertFalse(item["fires"], item)  # FIX113: one reminder per chain per missed date; kept as a regression
            self.assertEqual(item["detail"], "")
            self.assertIsNone(item["step"])

    def test_a_reply_to_the_erasure_letter_reviewed_late_leaves_a_silence_pack(self):  # R17-2
        items = self._items("R17-2")
        self.assertEqual(sorted(i["name"].split(" a ")[1].split(" ")[0] for i in items),
                         ["erasure_confirmed"] * 2 + ["no_data"] * 2 + ["refused"] * 2)
        self.assertEqual({i["name"].split(" letter ")[1].split(", reviewed")[0] for i in items},
                         {"inside the reminder window", "in time"})
        for item in items:
            self.assertFalse(item["fires"], item)  # FIX114: the late review withdraws the erasure silence pack; kept as a regression
            self.assertEqual(item["detail"], "C1: ")  # the twin compare found no pack that only the late review leaves
            self.assertIsNone(item["step"])

    def test_a_reply_the_day_after_the_windows_last_day_must_leave_the_window_missed(self):  # R17 minor 3
        (item,) = self._items("R17-3")
        self.assertFalse(item["fires"], item)  # FIX114: the window stays missed; kept as a regression
        self.assertEqual(item["detail"], "")
        self.assertIsNone(item["step"])

    def test_the_checks_are_judged_only_with_the_round_17_option(self):
        by_check = {}
        for scenario in model.ROUND17_FINDINGS:
            if scenario["invariant"] != "I26" or "5 March" not in scenario["name"]:
                continue
            by_check["off"] = model.play(scenario["brokers"], scenario["events"], None, False, round16=True)
            by_check["on"] = model.play(scenario["brokers"], scenario["events"], None, False, round17=True)
        self.assertTrue(by_check, "the scenario was not found")
        self.assertNotEqual(getattr(by_check["off"], "invariant", None), "I26")  # I26 is not judged without the option
        self.assertIsNone(by_check["on"])  # FIX113: I26 is judged and no longer fires

    def test_the_command_prints_each_scenario(self):
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round17_findings": self.summary["round17_findings"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertEqual(text.count("round 17: "), len(model.ROUND17_FINDINGS))
        self.assertIn("round 17: I26 does NOT fire", text)  # FIX113
        for invariant in ("C1", "I27"):
            self.assertIn(f"round 17: {invariant} does NOT fire", text)  # FIX114
        self.assertIn("REACH OF THE ROUND 17 CODE PATHS", text)

class Round18Findings(unittest.TestCase):
    """FIX118 (model first): the scenarios of the round-18 review fire against the product at 19aa8f0.

    FIX119 to FIX122 turned each ``assertTrue(item["fires"])`` into ``assertFalse``; the I9 case of G was decided in
    FIX123 (``logs/round18-G.md``) and flipped in FIX124."""

    I26_SEQUENCE = (["pt-people"], [("run_real",), ("time", 34), ("run_real",), ("reply_reminder", 0, "data_provided", "linked"),
                                    ("run_real",), ("reply_erasure", 0, "use_form", "ref"), ("run_real",),
                                    ("tasks_letter", 2)] + [("time", 35), ("run_real",)] * 2)  # seed 917103's shape

    @classmethod
    def setUpClass(cls):
        cls.summary = model.run(0, 1, fixed=False, round14=True, round15=True, round16=True, round17=True, round18=True,
                                findings16=False, findings17=False)

    def _items(self, start):
        found = [i for i in self.summary["round18_findings"] if i["name"].startswith(start)]
        self.assertTrue(found, start)
        return found

    def test_every_scenario_runs_only_when_asked_and_names_its_invariant(self):
        self.assertEqual([i["name"] for i in self.summary["round18_findings"]], [i["name"] for i in model.ROUND18_FINDINGS])
        self.assertEqual(len(model.ROUND18_FINDINGS), 10)  # A: 2 gaps; B: 3 classes + 1 early; C: 2; G: 2
        self.assertEqual({i["invariant"] for i in model.ROUND18_FINDINGS}, {"I28", "C1", "I27", "I16", "I9"})
        self.assertEqual(len({i["name"] for i in model.ROUND18_FINDINGS}), len(model.ROUND18_FINDINGS))
        for item in model.ROUND18_FINDINGS:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin"])
            self.assertNotIn("FLIP-IN-FIX125", item["name"])  # flipped in FIX124
        self.assertEqual(model.run(0, 1, fixed=False, round14=True, round15=True, round16=True,
                                   round17=True)["round18_findings"], [])
        self.assertEqual(model.run(0, 1, fixed=False, round14=True, round15=True, round16=True, round17=True,
                                   round18=True, findings18=False)["round18_findings"], [])

    def test_each_scenario_fires_except_the_one_the_model_reads_as_answered_on_arrival(self):
        quiet = [i["name"] for i in self.summary["round18_findings"] if i["name"].startswith(model.ROUND18_QUIET)]
        self.assertEqual(len(quiet), 1)  # a linked no_data reply needs no review: no late review exists to compare
        for item in self.summary["round18_findings"]:
            if item["name"] in quiet:
                self.assertFalse(item["fires"], item)
                self.assertIsNone(item["step"])
            else:
                self.assertFalse(item["fires"], item)  # flipped in FIX119 (A), FIX120 (B, C), FIX122 (I16), FIX124 (I9): regressions
                self.assertIsNone(item["step"])

    def test_a_form_resubmitted_after_the_reminder_leaves_a_missed_date_nobody_chased(self):  # A
        items = self._items("R18-A")
        self.assertEqual([i["invariant"] for i in items], ["I28", "I28"])
        for item in items:
            self.assertFalse(item["fires"], item)  # flipped in FIX119: the new date ends in a window and a pack
            self.assertIsNone(item["step"])

    def test_i28_flags_only_a_chain_whose_every_date_is_missed_with_nothing_running_sent_or_packed(self):
        stalled = {"case": "BR-A", "chain": "BR-A-01", "dates": ["missed", "missed"], "windows": ["cancelled"],
                   "reminded": False, "packs": 0}
        self.assertEqual(len(model.check_i28([stalled])), 1)
        for change in ({"dates": ["missed", "open"]}, {"dates": ["missed", "met"]}, {"dates": []},
                       {"windows": ["cancelled", "open"]}, {"windows": ["met"]}, {"reminded": True}, {"packs": 1}):
            self.assertEqual(model.check_i28([dict(stalled, **change)]), [], change)
        self.assertEqual(len(model.check_i28([dict(stalled, windows=["missed", "cancelled"])])), 1)

    def test_a_reply_threaded_on_the_access_letter_in_the_erasure_window_reviewed_late_leaves_a_silence_pack(self):  # B
        items = self._items("R18-B")
        self.assertEqual(len(items), 4)
        by_class = {i["name"].split("class ")[1].split(" ")[0] if "class " in i["name"] else "early": i for i in items}
        self.assertEqual(sorted(by_class), ["early", "erasure_confirmed", "no_data", "refused"])
        for item in items:
            self.assertEqual(item["invariant"], "C1")
            self.assertFalse(item["fires"], item)  # flipped in FIX120: the late review withdraws the pack of every chain
            self.assertEqual(item["detail"], "C1: ")  # the twin compare found no difference (an empty list after the prefix)
            self.assertIsNone(item["step"])

    def test_a_no_data_answer_read_after_the_windows_last_day_cancels_the_window(self):  # C
        items = self._items("R18-C")
        self.assertEqual(len(items), 2)
        # seed 917185's sequence: run_real, time 31, time 21, run_real, reply no_data ref (step 7 before FIX120)
        for item in items:
            self.assertFalse(item["fires"], item)  # flipped in FIX120: the closed case leaves its window missed
            self.assertEqual(item["detail"], "")
            self.assertIsNone(item["step"])

    def test_the_two_findings_of_the_round_17_review_that_were_already_there_one_fixed_one_not_small(self):  # G
        (i16,) = self._items("R18-G: erasure_queued")
        (i9,) = self._items("R18-G: a silence_erasure")
        self.assertEqual((i16["invariant"], i16["fires"], i16["step"], i16["detail"]), ("I16", False, None, ""))  # FIX122
        self.assertEqual((i9["invariant"], i9["fires"], i9["step"], i9["detail"]), ("I9", False, None, ""))  # FIX124

    def test_the_i26_checker_dates_a_letter_by_hand_with_its_own_response_date(self):  # D, the checker was wrong
        slugs, events = self.I26_SEQUENCE
        seen = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                row = conn.execute(
                    "SELECT d.due_date AS dm, (SELECT d2.due_date FROM deadlines d2 JOIN requests e ON e.id = d2.request_id "
                    "WHERE e.kind = 'erasure_objection' AND d2.kind = 'statutory_response') AS erasure "
                    "FROM deadlines d JOIN requests r ON r.id = d.request_id WHERE r.kind = 'objection_dm' "
                    "AND d.kind = 'statutory_response'").fetchone()
                if row is not None:
                    seen["dm"], seen["erasure"] = row["dm"], row["erasure"]
            finally:
                conn.close()
        found = model.play(slugs, events, probe, False, round17=True)
        # the direct query: the letter by hand (objection_dm) has its own, LATER response date than the erasure letter's
        self.assertTrue(seen, "no objection_dm response date was made")
        self.assertGreater(seen["dm"], seen["erasure"])
        # so a reminder of it is not a second reminder for the erasure letter's missed date: I26 stays quiet
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_i26_checker_reads_a_letter_by_hand_and_the_access_letter_as_two_chains(self):  # D, seed 145 of the random tier
        events = [("run_real",), ("hard_bounce", 1), ("run_real",), ("tasks_letter", 1), ("run_real",), ("time", 35),
                  ("run_real",)]
        reminders = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                for row in conn.execute("SELECT r.parent_ref AS parent, p.kind AS kind FROM requests r "
                                        "JOIN requests p ON p.ref = r.parent_ref AND p.case_id = r.case_id "
                                        "WHERE r.kind = 'reminder'"):
                    reminders[row["parent"]] = row["kind"]
            finally:
                conn.close()
        found = model.play(["de-adr", "pt-people", "uk-search"], events, probe, False, round17=True)
        # the direct query: one reminder follows the access letter and one the letter by hand, each with its own response date
        self.assertTrue({"access", "objection_dm"} <= set(reminders.values()), reminders)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_the_round_18_paths_have_their_sql_and_stay_out_of_the_older_tables(self):
        self.assertEqual(set(model.PATH_SQL18), set(model.KEY_PATHS18))
        self.assertFalse(set(model.KEY_PATHS18) & (set(model.KEY_PATHS) | set(model.KEY_PATHS16) | set(model.KEY_PATHS17)))
        self.assertEqual(model.reach_failures({}, 100, keys=model.KEY_PATHS18),
                         [f"{key} (0 of 100)" for key in model.KEY_PATHS18])

    def test_every_round_18_start_builds_the_path_it_is_named_for(self):
        self.assertEqual(set(model.ROUND18_STATES), set(model.KEY_PATHS18))
        for name, (prefix, draft, lead) in model.ROUND18_STATES.items():
            seen = {}

            def probe(runner, step, event, prefix=prefix, seen=seen, name=name):
                if step == len(prefix) - 1:
                    conn = runner._conn()
                    try:
                        seen["hit"] = conn.execute(model.PATH_SQL18[name]).fetchone() is not None
                    finally:
                        conn.close()
            found = model.play([lead], prefix, probe, draft, round14=True)
            self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
            self.assertTrue(seen.get("hit"), f"{name} does not build its path")

    def test_the_generator_starts_from_each_of_them_in_at_least_two_percent_and_only_when_asked(self):
        starts = dict.fromkeys(model.ROUND18_STATES, 0)
        added = 0
        for seed in range(1, 401):
            seq = model.generate(seed, 12, round14=True, round16=True, round17=True, round18=True)
            self.assertTrue(seq["round18_paths"])
            self.assertTrue(seq["round18"])  # FIX122: I28 is judged in the random tier too
            # R31 (part 3.2): judged on the drawn sequence; _late_events may add up to 3 LATE_KINDS events after the draw (R42)
            events = [event for event in seq["events"] if event[0] not in model.LATE_KINDS]
            added = max(added, len(seq["events"]) - len(events))
            for name in starts:
                prefix = model.ROUND18_STATES[name][0]
                starts[name] += events[:len(prefix)] == prefix
        self.assertLessEqual(added, 3)  # R42: info_after_id is the third late event
        self.assertEqual([name for name, n in starts.items() if n < 0.02 * 400], [], starts)
        for seed in range(1, 40):  # without the option every sequence is the one of round 17
            self.assertEqual(model.generate(seed, 12, round14=True, round16=True, round17=True),
                             model.generate(seed, 12, round14=True, round16=True, round17=True, round18=False))
            self.assertNotIn("round18_paths", model.generate(seed, 12, round14=True, round16=True, round17=True))
            self.assertNotIn("round18", model.generate(seed, 12, round14=True, round16=True, round17=True))
            self.assertEqual(model.generate(seed, 12, round14=True, round16=True, round18=True),
                             model.generate(seed, 12, round14=True, round16=True))

    def test_a_round_18_run_judges_r3_for_the_round_18_paths_only_when_asked(self):
        with mock.patch.object(model, "REACH_MIN_SEQUENCES", 1), \
                mock.patch.object(model, "reach_failures", return_value=[]) as judged:
            model.run(1, 1, 8, fixed=False, round14=True, round16=True, round17=True)
            self.assertEqual(judged.call_args.kwargs["keys"],
                             model.KEY_STATES + model.KEY_PATHS + model.KEY_PATHS16 + model.KEY_PATHS17)
            model.run(1, 1, 8, fixed=False, round14=True, round16=True, round17=True, round18=True, findings18=False)
            self.assertEqual(judged.call_args.kwargs["keys"],
                             model.KEY_STATES + model.KEY_PATHS + model.KEY_PATHS16 + model.KEY_PATHS17 + model.KEY_PATHS18)

    def test_the_command_prints_each_scenario(self):
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {},
                 "violations": [], "round18_findings": self.summary["round18_findings"]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertEqual(text.count("round 18: "), len(model.ROUND18_FINDINGS))
        for invariant in ("I28", "C1", "I27", "I16", "I9"):
            self.assertIn(f"round 18: {invariant} does NOT fire", text)  # flipped in FIX119 (I28), FIX120 (C1, I27), FIX122 (I16), FIX124 (I9)
        self.assertIn("REACH OF THE ROUND 18 CODE PATHS", text)


class Round20ReadressKeepsItsDate(unittest.TestCase):
    """R20-A: the I9 behaviour is out.  A readdress letter whose request was answered before it left keeps its date; the
    model has no I9 table, no I29 for it, and reads the pack sentence with the chain of the request."""

    def test_the_removed_pieces_are_gone_from_the_model(self):
        for name in ("check_i29", "i29_answers", "i9_cells", "ROUND18_I9_FINDINGS", "I9_KINDS", "I9_DIRECT", "I9_NO_PATH"):
            self.assertFalse(hasattr(model, name), name)
        self.assertNotIn("readdress_answered_early", model.KEY_PATHS18)
        self.assertNotIn("readdress_answered_early", model.PATH_SQL18)
        self.assertNotIn("readdress_answered_early", model.ROUND18_STATES)

    def test_the_seed_79_sequence_reads_clean_and_the_readdress_letter_keeps_its_date(self):
        item = model.ROUND18_FINDINGS[-1]
        seen = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                seen["rows"] = [(r["state"], conn.execute(
                    "SELECT COUNT(*) FROM deadlines WHERE request_id = ? AND kind = 'statutory_response' "
                    "AND status != 'cancelled'", (r["id"],)).fetchone()[0])
                    for r in conn.execute("SELECT * FROM requests WHERE kind = 'readdress' ORDER BY id")]
            finally:
                conn.close()
        found = model.play(item["brokers"], item["events"], probe, False, round14=True, round15=True, round16=True,
                           round17=True, round18=True)
        self.assertIsNone(found)
        self.assertTrue(seen["rows"])
        for state, dates in seen["rows"]:
            if state == "sent":
                self.assertEqual(dates, 1)  # a sent readdress letter has its response date, as at v0.3.1

    def test_an_unlinked_reply_after_the_readdress_letter_met_the_access_date_of_its_chain(self):  # seed 79
        events = [("run_real",), ("reply", 0, "moved", "linked"), ("run_real",), ("reply", 0, "data_provided", "ref"),
                  ("run_real",)]
        self.assertIsNone(model.play(["pt-people"], events, round18=True))
        original = model.Runner._reply_days
        with mock.patch.object(model.Runner, "_reply_days",
                               staticmethod(lambda conn, ref, family=False: original(conn, ref))):
            found = model.play(["pt-people"], events, round18=True)  # the old chain: reminders only
        self.assertEqual(found.invariant, "I9", found)

    def test_the_long_tier_lists_its_seeds(self):
        self.assertTrue({79, 917103, 917185} <= set(model.LONG_TIER_SEEDS))
        for violations, code in (([], 0), ([{"invariant": "I29", "step": 3, "detail": "x"}], 1)):
            out = io.StringIO()
            calls = []
            part = {"violations": violations}
            with mock.patch.object(model, "run", side_effect=lambda *a, **k: calls.append(a[1]) or part), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(model.main(["--long-seeds"]), code)
            self.assertEqual(calls, list(model.LONG_TIER_SEEDS))


class Round19Model(unittest.TestCase):
    """FIX126 (round 19, model first; test-only).  I29 both ways, a class corrected after it counted, send_unknown letters,
    a reply from before the erasure letter, the one boundary, and the widened tables.  Each test was written to assert that
    the finding FIRES on the product at 13e2f7a; FIX127 and FIX128 turned them into "does not fire"."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True)

    def _play(self, item, events=None, **kwargs):
        ignored = []
        found = model.play(item.get("brokers", ["pt-people"]), events or item["events"], None, False,
                           same_second=item.get("same_second", False), only=item["invariant"], ignored=ignored,
                           **dict(self.FLAGS, **kwargs))
        return found, ignored

    # -- the checks as pure functions ------------------------------------------------------------------------------
    def _letter(self, **kw):
        return dict({"ref": "BR-A-02", "sent": True, "state": "sent", "open_unknown": False, "proved": False}, **kw)

    def test_the_both_way_check_names_each_fault_and_leaves_a_letter_with_no_fault_alone(self):
        self.assertEqual(model.check_i29b([self._letter()]), [])
        # a letter that may have left is never cancelled, and a reply threaded on it proves it left
        bad = model.check_i29b([self._letter(state="cancelled", sent=False, open_unknown=True)])
        self.assertEqual(len(bad), 1)
        self.assertIn("was_sent and not_sent are refused", bad[0])
        bad = model.check_i29b([self._letter(state="send_unknown", sent=False, proved=True)])
        self.assertEqual(len(bad), 1)
        self.assertIn("proves it left", bad[0])
        self.assertEqual(model.check_i29b([self._letter(state="send_unknown", sent=False, open_unknown=True)]), [])
        # a cancelled letter is no finding of its own (R20-A: nothing is cancelled for a reply that came before it left)
        self.assertEqual(model.check_i29b([self._letter(state="cancelled", sent=False)]), [])

    def test_the_boundary_is_decided_once_a_reply_in_the_second_the_letter_left_is_before_it(self):  # item 4a
        left = "2027-03-01T12:05:00Z"
        self.assertTrue(model.i29_before("2027-03-01T12:04:59Z", left))
        self.assertTrue(model.i29_before(left, left))  # the tie: the reply was in hand when the letter went
        self.assertFalse(model.i29_before("2027-03-01T12:05:01Z", left))
        self.assertTrue(model.i29_before("2027-03-01T12:05:01Z", None))  # a letter that has not left: every reply counts
        # the erasure side reads the same tie the other way round: a reply AT the second the erasure letter left belongs to
        # the earlier request, so it is no ground for the erasure silence
        pack = {"case": "c", "reason": "silence_erasure", "first_sent": left, "replies": [left]}
        self.assertEqual(len(model.check_i30([pack])), 1)
        self.assertEqual(model.check_i30([dict(pack, replies=["2027-03-01T12:05:01Z"])]), [])
        self.assertEqual(len(model.check_i30([dict(pack, replies=[])])), 1)

    def test_the_silence_check_wants_a_reply_after_the_erasure_letter_for_a_withdrawn_pack(self):  # finding 3
        pack = {"case": "BR-A", "reason": "silence_erasure", "first_sent": "2027-04-19T11:01:00Z",
                "replies": ["2027-03-01T12:03:00Z"]}
        (line,) = model.check_i30([pack])
        self.assertIn("BR-A", line)
        self.assertEqual(model.check_i30([dict(pack, replies=pack["replies"] + ["2027-05-01T10:00:00Z"])]), [])
        self.assertEqual(model.check_i30([]), [])

    def test_the_end_signature_reads_letters_packs_and_stage_by_case(self):
        sig = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                sig.update(model.end_signature(conn))
            finally:
                conn.close()
        self.assertIsNone(model.play(["pt-people"], [("run_real",)], probe))  # the probe reads the state after the drain too
        (case,) = sig.values()
        self.assertEqual(sorted(case), ["letters", "packs", "stage"])
        self.assertEqual(case["letters"], sorted(case["letters"]))
        self.assertIn("access:sent", case["letters"])
        self.assertIn("erasure_objection:sent", case["letters"])  # the drain runs the silence out: erasure letter, reminders
        self.assertEqual(case["packs"], sorted(case["packs"]))

    # -- the findings --------------------------------------------------------------------------------------------
    def test_the_fixed_sequences_name_their_invariant_and_the_findings_they_stand_for(self):
        names = [item["name"] for item in model.ROUND19_FINDINGS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual({item["invariant"] for item in model.ROUND19_FINDINGS}, {"I29", "I30"})
        for number in ("R19-2", "R19-3"):
            self.assertTrue(any(name.startswith(number) for name in names), number)
        for item in model.ROUND19_FINDINGS:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin_events"])
        self.assertFalse(any(item["same_second"] for item in model.ROUND19_FINDINGS))
        self.assertEqual(sum(1 for item in model.ROUND19_FINDINGS if item["twin_events"]), 1)

    def test_each_finding_fires_on_the_product(self):  # flipped: R19-1, R19-2 in FIX127, R19-3 and R19-4a in FIX128
        for item in model.ROUND19_FINDINGS:
            found, _ = self._play(item)
            self.assertIsNone(found, item["name"])  # derived at read time; one ground; one boundary

    def test_the_twins_with_nothing_wrong_in_them_read_clean(self):
        for item in model.ROUND19_FINDINGS:
            if item["twin_events"]:
                found, _ = self._play(item, item["twin_events"])
                self.assertIsNone(found, item["name"])

    def test_the_judge_reports_a_finding_that_fires_and_a_twin_that_differs(self):  # flipped in FIX128
        summary = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                            round16=True, findings16=False, round17=True, findings17=False, round18=True,
                            findings18=False, round19=True)
        items = summary["round19_findings"]
        self.assertEqual([i["name"] for i in items], [i["name"] for i in model.ROUND19_FINDINGS])
        by_name = {i["name"]: i for i in model.ROUND19_FINDINGS}
        for i in items:  # every finding is answered (FIX127, FIX128)
            self.assertFalse(i["fires"], i["name"])
        self.assertEqual([i["invariant"] for i in items], [i["invariant"] for i in model.ROUND19_FINDINGS])
        quiet = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                          round16=True, findings16=False, round17=True, findings17=False, round18=True, findings18=False)
        self.assertEqual(quiet["round19_findings"], [])  # without the flag nothing of round 19 runs
        again = model.run(0, 1, fixed=False, round14=True, round15=True, round16=True, findings16=False, round17=True,
                          findings17=False, round18=True, findings18=False, round19=True, findings19=False)
        self.assertEqual(again["round19_findings"], [])

    def test_a_reply_before_the_erasure_letter_reviewed_late_equals_the_review_in_between(self):  # flipped in FIX128
        item = next(i for i in model.ROUND19_FINDINGS if i["name"].startswith("R19-3"))
        end = {}
        for label, events in (("late", item["events"]), ("between", item["twin_events"])):
            end[label] = {}

            def probe(runner, step, event, into=end[label], total=len(events)):
                if step == total - 1:
                    conn = runner._conn()
                    try:
                        into.update(model.end_signature(conn))
                    finally:
                        conn.close()
            model.play(["pt-people"], events, probe, round14=True, round15=True, round16=True, round17=True, round18=True)
        (late,), (between,) = end["late"].values(), end["between"].values()
        self.assertIn("silence_erasure:ready", between["packs"])  # the reply from before the letter cannot answer it
        self.assertIn("silence_erasure:ready", late["packs"])  # nor when it is reviewed late (flipped in FIX128)
        self.assertEqual(late["packs"], between["packs"])
        self.assertEqual(late["letters"], between["letters"])

    def test_the_send_unknown_letter_is_made_by_an_interruption_and_a_reply_threads_on_it(self):
        seen = {}

        def probe(runner, step, event):
            if event[0] in ("interrupt", "reply_readdress"):
                conn = runner._conn()
                try:
                    seen[event[0]] = ([(r["kind"], r["state"], r["sent_at"]) for r in conn.execute(
                        "SELECT * FROM requests WHERE kind = 'readdress'")],
                        [t["status"] for t in conn.execute("SELECT * FROM human_tasks WHERE kind = 'unknown_outcome'")],
                        conn.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in'").fetchone()[0])
                finally:
                    conn.close()
        events = [("run_real",), ("reply", 0, "moved", "linked"), ("run_real",), ("interrupt", 0, "readdress"),
                  ("reply_readdress", 0, "data_provided", "linked")]
        self.assertIsNone(model.play(["pt-people"], events, probe, **{k: v for k, v in self.FLAGS.items()
                                                                       if k != "round19"}))
        self.assertEqual(seen["interrupt"][0], [("readdress", "send_unknown", None)])
        self.assertEqual(seen["interrupt"][1], ["open"])
        self.assertEqual(seen["reply_readdress"][0], [("readdress", "send_unknown", None)])  # dropped, not yet read
        self.assertEqual(seen["reply_readdress"][2], seen["interrupt"][2])  # no inbound message until the next run
        # a refused interruption (no sent letter of that kind) is the product's refusal, not a finding
        self.assertIsNone(model.play(["pt-people"], [("run_real",), ("interrupt", 0, "readdress")], None, **{
            k: v for k, v in self.FLAGS.items() if k != "round19"}))

    def test_a_refused_unknown_confirmation_is_a_finding_only_in_a_round_19_run(self):  # flipped in FIX127
        item = next(i for i in model.ROUND19_FINDINGS if "was_sent is refused" in i["name"])
        found, _ = self._play(item)
        self.assertIsNone(found)  # flipped in FIX127: the person's answer to the unknown_outcome task is accepted
        quiet = model.play(item["brokers"], item["events"], None, False, round14=True, round15=True, round16=True,
                           round17=True, round18=True, only="I29")
        self.assertIsNone(quiet)  # the old checks never saw it: that is why the finding was missed

    # -- the widened tables ----------------------------------------------------------------------------------------
    def test_the_table_is_generated_from_the_code_and_refuses_a_class_or_a_kind_it_does_not_know(self):  # item 4b
        from brokerrights import classify
        substantive = set(followup._SUBSTANTIVE)
        kinds = model.round19_kinds()
        self.assertEqual(set(kinds), {"access", "erasure_objection", "reminder", "readdress", "id_wall_reply",
                                      "objection_dm", "withdraw_consent"})
        cells = model.round19_cells(classify.CLASSES, substantive, kinds)
        self.assertEqual({c["cls"] for c in cells} | set(model.REPLY_NO_PATH), set(classify.CLASSES))
        self.assertEqual({c["kind"] for c in cells}, set(kinds))
        self.assertEqual({c["timing"] for c in cells}, set(model.ROUND19_TIMINGS))
        self.assertEqual({c["variant"] for c in cells}, set(model.ROUND19_VARIANTS))
        self.assertEqual(len({c["name"] for c in cells}), len(cells))
        self.assertGreaterEqual(len(cells), 500)
        for cls in set(classify.CLASSES) - set(model.REPLY_NO_PATH):
            for kind in kinds:  # every class with a path is on every kind, before and after the readdress letter
                mine = [c for c in cells if c["cls"] == cls and c["kind"] == kind]
                self.assertTrue({"before_letter", "after_letter"} <= {c["timing"] for c in mine}, (cls, kind))
        for kind in kinds:  # a reply from before the letter exists for every kind that has an earlier letter
            self.assertEqual(any(c["timing"] == "before_root" for c in cells if c["kind"] == kind), kind != "access", kind)
        for cell in cells:
            self.assertEqual(sorted(cell), ["cls", "events", "kind", "name", "timing", "variant"])
        for variant in ("reclass", "twice", "late", "send_unknown"):  # the dimensions the old table did not have
            self.assertTrue(any(c["variant"] == variant for c in cells), variant)
        with self.assertRaises(ValueError):
            model.round19_cells(list(classify.CLASSES) + ["brand_new_class"], substantive, kinds)
        with self.assertRaises(ValueError):
            model.round19_cells(classify.CLASSES, substantive, kinds + ["brand_new_letter"])

    def test_the_kinds_of_the_table_follow_the_codes_follow_up_and_letter_kinds(self):
        from brokerrights import tasks
        with mock.patch.object(tasks, "LETTER_KINDS", tasks.LETTER_KINDS + ("new_letter",)):
            self.assertIn("new_letter", model.round19_kinds())
            with self.assertRaises(ValueError):
                from brokerrights import classify
                model.round19_cells(classify.CLASSES, set(), model.round19_kinds())

    def test_the_cells_that_hide_the_findings_fire_and_those_that_should_not_stay_quiet(self):  # flipped in FIX127
        from brokerrights import classify
        cells = {c["name"]: c for c in model.round19_cells(classify.CLASSES, set(followup._SUBSTANTIVE),
                                                           model.round19_kinds())}
        fires = []  # flipped in FIX127: the reclass and send_unknown cells that fired on 13e2f7a (I9) read quiet
        quiet = ["data_provided on access, before_letter, reclass", "data_provided on access, after_letter, send_unknown",
                 "auto_reply on access, before_letter, arrival", "data_provided on access, after_letter, arrival",
                 "data_provided on access, before_letter, twice", "auto_reply on access, after_letter, send_unknown"]
        for name in fires + quiet:
            found, _ = self._play(dict(cells[name], invariant="I29"))
            self.assertEqual(found is not None, name in fires, name)

    # -- reach, the generator, the report ---------------------------------------------------------------------------
    def test_the_round_19_starts_build_the_paths_they_are_named_for(self):
        self.assertEqual(set(model.ROUND19_STATES), set(model.KEY_PATHS19))
        self.assertEqual(set(model.PATH_SQL19), set(model.KEY_PATHS19))
        for name, (prefix, draft, lead) in model.ROUND19_STATES.items():
            seen = {}

            def probe(runner, step, event, total=len(prefix), into=seen):
                if step == total - 1:
                    conn = runner._conn()
                    try:
                        into["paths"] = runner._paths(conn)
                    finally:
                        conn.close()
            ignored = []
            model.play([lead], prefix, probe, draft, round14=True, round15=True, round16=True, round17=True, round18=True,
                       ignored=ignored)
            runner_paths = seen.get("paths")
            self.assertIsNotNone(runner_paths, name)
        # the runner reads the paths of KEY_PATHS19 only in a sequence made for them
        seq = model.generate(5, round14=True, round16=True, round17=True, round18=True, round19=True)
        self.assertTrue(seq["round19_paths"])
        self.assertNotIn("round19_paths", model.generate(5, round14=True, round16=True, round17=True, round18=True))

    def test_a_run_without_round_19_draws_the_same_sequences_as_before(self):
        for seed in (1, 2, 79, 917103):
            plain = model.generate(seed, round14=True, round16=True, round17=True, round18=True)
            self.assertEqual(plain, model.generate(seed, round14=True, round16=True, round17=True, round18=True,
                                                   round19=False), seed)
            for event in plain["events"]:
                self.assertNotIn(event[0], ("interrupt", "reply_letter", "reclassify"), seed)

    def test_the_random_events_never_hold_the_new_vocabulary_but_the_starts_use_interrupt(self):
        weights = {name for name, _ in model.EVENT_WEIGHTS + model.ROUND14_WEIGHTS}
        self.assertFalse(weights & {"interrupt", "reply_letter", "reclassify"})
        self.assertTrue(any(e[0] == "interrupt" for p, _, _ in model.ROUND19_STATES.values() for e in p))

    def test_the_report_prints_the_round_19_findings_and_reach(self):
        item = {"invariant": "I29", "name": "x", "step": 5, "fires": True, "detail": "d", "twin_differs": False}
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {}, "violations": [],
                 "round19_findings": [item], "reach": {"send_unknown_letter_left": 3}, "reach_total": 60}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertIn("round 19: I29 fires (step 5): x", text)
        self.assertIn("REACH OF THE ROUND 19 CODE PATHS (60 sequences): send_unknown_letter_left 3 (5.0%)", text)

    def test_the_command_runs_round_19_and_judges_its_reach(self):
        calls = []

        def fake(*args, **kwargs):
            calls.append(kwargs)
            return {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {}, "violations": []}
        with mock.patch.object(model, "run", side_effect=fake), contextlib.redirect_stdout(io.StringIO()):
            model.main(["--seeds", "0", "--report"])
        self.assertTrue(calls[0].get("round19"))
        calls.clear()
        with mock.patch.object(model, "run", side_effect=fake), contextlib.redirect_stdout(io.StringIO()):
            model.main(["--long-seeds"])
        self.assertFalse(any(c.get("round19") for c in calls))  # the long tier stays as it was

    # -- item 4d ---------------------------------------------------------------------------------------------------
    def test_a_test_reply_is_stamped_at_local_noon_of_the_injected_clock(self):  # item 4d
        from brokerrights import clock
        with mock.patch.object(clock, "LOCAL_TZ", _dt.timezone(_dt.timedelta(hours=13))):
            self.assertEqual(wp13._stamp("2027-04-10"), "2027-04-09T23:00:00Z")
        with mock.patch.object(clock, "LOCAL_TZ", _dt.timezone.utc):
            self.assertEqual(wp13._stamp("2027-04-10"), "2027-04-10T12:00:00Z")
        with mock.patch.object(clock, "LOCAL_TZ", _dt.timezone(_dt.timedelta(hours=-5))):
            self.assertEqual(wp13._stamp("2027-04-10"), "2027-04-10T17:00:00Z")


class Round19Direct(wp13._FollowupBase):
    """FIX126: the case-wide ground needs a reply AFTER the root left (mutant X8 dropped that); no model sequence reaches
    the bare rule, so it is read directly."""

    def test_a_case_wide_reply_from_before_the_chains_first_letter_settles_nothing(self):
        sent = wp13._stamp("2027-03-10")
        end = routine._local_date(wp13._stamp("2027-03-30"))
        root = {"sent_at": sent}
        with mock.patch.object(followup, "_chain_end", return_value=end):
            def settled(at):
                return followup._case_wide_reply_in_time(self.conn, 0, root, also=(at,))
            self.assertFalse(settled(wp13._stamp("2027-03-05")))
            self.assertFalse(settled(sent))
            self.assertTrue(settled(wp13._stamp("2027-03-12")))
            self.assertFalse(settled(wp13._stamp("2027-04-02")))


    def test_the_one_boundary_a_tie_is_before_the_letter_and_after_is_its_complement(self):  # FIX128, item 4a
        left = "2027-03-01T12:05:00Z"
        self.assertTrue(followup._arrived_before("2027-03-01T12:04:59Z", left))
        self.assertTrue(followup._arrived_before(left, left))
        self.assertFalse(followup._arrived_before("2027-03-01T12:05:01Z", left))
        self.assertTrue(followup._arrived_before("2027-03-01T12:05:01Z", None))  # a letter that has not left
        self.assertFalse(followup._after_first_letter({"sent_at": left}, left))
        self.assertTrue(followup._after_first_letter({"sent_at": left}, "2027-03-01T12:05:01Z"))
        self.assertFalse(followup._after_first_letter({"sent_at": None}, "2027-03-01T12:05:01Z"))

    def test_the_c2_clause_needs_the_reply_to_come_after_the_chains_first_letter(self):  # FIX128, item 3
        root = {"sent_at": wp13._stamp("2027-04-09")}
        self.assertFalse(followup._after_first_letter(root, wp13._stamp("2027-04-01")))
        self.assertTrue(followup._after_first_letter(root, wp13._stamp("2027-04-12")))


class Round20Model(unittest.TestCase):
    """FIX131 (round 20, finding B-1, model first).  A corrected reply class left a response row stored ``met``.  FIX131
    asserted the violation against the product as it stood; FIX132 derives the row from the current classes
    (``followup.settle_response_rows``) and the assertions read clean."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True, round20=True)

    def _play(self, item, events=None, **kwargs):
        if events:  # the twin, with the class from the start: no correction, no hold (FIX141)
            return model.play(item["brokers"], events, None, False, only=item["invariant"], **dict(self.FLAGS, **kwargs))
        # a corrected case is held (FIX141): the hold rules judge it, and its rows are not read again from the new class
        return r23.play_held(item["brokers"], item["events"], None, False, only=(item["invariant"],) + r23.HOLD_INVARIANTS,
                             **dict(self.FLAGS, **kwargs))

    @staticmethod
    def _row(**kw):
        return dict({"case": "BR-A", "row": 1, "due": "2027-04-01", "stored": "met", "outcome": "met",
                     "was_missed": False}, **kw)

    # -- the check as a pure function ----------------------------------------------------------------------------------
    def test_the_check_names_a_stored_row_that_the_current_replies_do_not_match(self):
        self.assertEqual(model.check_i31([self._row()]), [])
        (line,) = model.check_i31([self._row(outcome="open")])
        self.assertIn("is stored met, but the replies on file read open", line)
        self.assertIn("BR-A", line)
        self.assertEqual(len(model.check_i31([self._row(outcome="missed")])), 1)
        self.assertEqual(len(model.check_i31([self._row(outcome="answered_late")])), 1)
        # an extension moves the date, it is no fault of the row; a cancelled row is judged by nobody here
        self.assertEqual(model.check_i31([self._row(outcome="extended")]), [])
        self.assertEqual(model.check_i31([self._row(outcome="cancelled")]), [])

    def test_the_check_reads_the_other_direction_and_leaves_a_late_reply_alone(self):
        (line,) = model.check_i31([self._row(stored="open", outcome="met")])
        self.assertIn("is stored open, but the replies on file meet it", line)
        self.assertEqual(model.check_i31([self._row(stored="open", outcome="open")]), [])
        self.assertEqual(model.check_i31([self._row(stored="missed", outcome="missed")]), [])
        self.assertEqual(model.check_i31([self._row(stored="missed", outcome="answered_late")]), [])  # missed stays missed
        (line,) = model.check_i31([self._row(was_missed=True)])
        self.assertIn("a missed row stays missed", line)
        self.assertEqual(model.check_i31([]), [])

    # -- the sequences -------------------------------------------------------------------------------------------------
    def test_the_sequences_name_their_invariant_and_carry_a_twin(self):
        names = [item["name"] for item in model.ROUND20_FINDINGS + model.ROUND20_QUIET]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(name.startswith("R20-B") for name in names))
        self.assertEqual({item["invariant"] for item in model.ROUND20_FINDINGS}, {"I31", "I5"})
        self.assertEqual({item["invariant"] for item in model.ROUND20_QUIET}, {"I31"})
        for item in model.ROUND20_FINDINGS + model.ROUND20_QUIET:
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin_events"])
        # the case with the class from the start; the first has none: data on the access letter plans the erasure letter,
        # which a class set later cannot undo, so its end state differs from the twin's for a reason that is no fault
        self.assertTrue(all(item["twin_events"] for item in model.ROUND20_FINDINGS[1:]))
        self.assertFalse(model.ROUND20_FINDINGS[0]["twin_events"])
        self.assertFalse(any(item["twin_events"] for item in model.ROUND20_QUIET))
        events = [e for item in model.ROUND20_FINDINGS for e in item["events"]]
        self.assertIn(("reclassify", 0, "acknowledged"), events)  # classify set
        self.assertIn(("review", 0, "acknowledged"), events)  # the erasure_data review task answered acknowledged
        # both chains: a reply to the access letter and one to the erasure letter, both directions
        self.assertTrue(any(e[0] == "reply_erasure" for e in events))
        self.assertTrue(any(e[:2] == ("reply", 0) for e in events))
        quiet = [e for item in model.ROUND20_QUIET for e in item["events"]]
        self.assertEqual(sum(1 for e in quiet if e[:3] == ("reclassify", 0, "data_provided")), 2)

    def test_no_finding_fires_on_the_product(self):  # flipped in FIX132; FIX141: the case is held, no hold rule fires
        for item in model.ROUND20_FINDINGS:
            self.assertIsNone(self._play(item), item["name"])  # the held case keeps its rows and gets no letter or pack

    def test_the_twins_with_the_class_from_the_start_read_clean(self):  # FIX141: only the cases that have a twin
        twins = [item for item in model.ROUND20_FINDINGS if item["twin_events"]]
        self.assertEqual(len(twins), len(model.ROUND20_FINDINGS) - 1)
        for item in twins:
            self.assertIsNone(self._play(item, item["twin_events"]), item["name"])

    def test_the_cases_that_must_stay_clean_read_clean_and_the_reclassify_picks_the_class_it_is_given(self):
        for item in model.ROUND20_QUIET:
            seen = {"rows": []}

            def probe(runner, step, event, into=seen):
                conn = runner._conn()
                try:
                    into["classes"] = [str(r[0]) for r in conn.execute(
                        "SELECT classification FROM messages WHERE direction = 'in' ORDER BY id")]
                    into["rows"].append([str(r[0]) for r in conn.execute(
                        "SELECT status FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') ORDER BY id")])
                    into["held"] = bool(runner.held)
                finally:
                    conn.close()
            self.assertIsNone(r23.play_held(item["brokers"], item["events"], probe, False,
                                            only=("I31",) + r23.HOLD_INVARIANTS, **self.FLAGS), item["name"])
            at = [i for i, e in enumerate(item["events"]) if e[0] == "reclassify"][0]
            self.assertTrue(seen["held"], item["name"])  # a handled reply whose class the person set holds the case
            if "corrected to data_provided" in item["name"]:
                self.assertEqual(seen["classes"][-1], "data_provided", item["name"])  # the reply carried auto_reply before
                # FIX141: the row is not read again from the class the person set (it was open and stays unmet)
                self.assertNotIn("met", seen["rows"][at - 1], item["name"])
                self.assertNotIn("met", seen["rows"][-1], item["name"])
            else:
                self.assertEqual(seen["classes"][-1], "acknowledged")
                self.assertEqual(seen["rows"][-1][0], "missed")  # a missed row stays missed

    def test_the_judge_reports_no_finding_firing_and_each_guard_quiet(self):  # flipped in FIX132; held in FIX141
        summary = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                            round16=True, findings16=False, round17=True, findings17=False, round18=True,
                            findings18=False, round19=True, findings19=True)
        items = summary["round20_findings"]
        wanted = model.ROUND20_FINDINGS + model.ROUND20_QUIET
        self.assertEqual([i["name"] for i in items], [i["name"] for i in wanted])
        self.assertEqual([i["invariant"] for i in items], [i["invariant"] for i in wanted])
        # the plain judge reads rows from the current classes (I31) and an end state against the twin's; a held case is
        # judged by the hold rules instead, so it is run through the held judge: nothing fires there
        verdicts = r23.with_runner23(lambda runner: [model.judge_round19(runner, i, True) for i in wanted], r23.HeldRunner23)
        for verdict, item in zip(verdicts, wanted):
            self.assertIsNone(verdict["step"], item["name"])
        # a corrected case ends differently from its twin by design: it got no letter, no pack and no new row (the hold)
        self.assertTrue(any(v["twin_differs"] for v in verdicts[:len(model.ROUND20_FINDINGS)]))
        quiet = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                          round16=True, findings16=False, round17=True, findings17=False, round18=True,
                          findings18=False, round19=True, findings19=False)
        self.assertEqual(quiet["round20_findings"], [])  # without findings19 nothing of round 20 runs

    # -- reach, the generator, the report ------------------------------------------------------------------------------
    def test_the_round_20_start_builds_its_path_and_the_random_tier_never_judges_the_check(self):
        self.assertEqual(set(model.ROUND20_STATES), set(model.KEY_PATHS20))
        self.assertEqual(set(model.PATH_SQL20), set(model.KEY_PATHS20))
        for name, (prefix, draft, lead) in model.ROUND20_STATES.items():
            seen = {}

            def probe(runner, step, event, total=len(prefix), into=seen):
                if step == total - 1:
                    conn = runner._conn()
                    try:
                        into["paths"] = {key for key, sql in model.PATH_SQL20.items() if conn.execute(sql).fetchone()}
                    finally:
                        conn.close()
            # every invariant of the random tier, none of them silenced: the start is the benign sibling of the finding
            self.assertIsNone(model.play([lead], prefix, probe, draft, round14=True, round15=True, round16=True,
                                         round17=True, round18=True, round19=True), name)
            self.assertIn(name, seen["paths"])
        for seed in range(1, 40):
            seq = model.generate(seed, round14=True, round16=True, round17=True, round18=True, round19=True)
            self.assertNotIn("round20", seq, seed)
            for event in seq["events"]:
                self.assertNotIn(event[0], ("reclassify",), seed)
        starts = [seed for seed in range(1, 400)
                  if model.generate(seed, round14=True, round16=True, round17=True, round18=True,
                                    round19=True)["events"][:6] == model.ROUND20_STATES[
                                        "human_class_on_response_row"][0]]
        self.assertTrue(starts)  # the generator draws the start

    def test_a_run_without_round_19_draws_the_same_sequences_as_before(self):
        for seed in (1, 2, 79, 917103):
            self.assertEqual(model.generate(seed, round14=True, round16=True, round17=True, round18=True),
                             model.generate(seed, round14=True, round16=True, round17=True, round18=True, round19=False))

    def test_the_report_prints_the_round_20_findings_and_reach(self):
        item = {"invariant": "I31", "name": "x", "step": 5, "fires": True, "detail": "d", "twin_differs": True}
        quiet = dict(item, name="y", fires=False, step=None)
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {}, "violations": [],
                 "round20_findings": [item, quiet], "reach": {"human_class_on_response_row": 9}, "reach_total": 60}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        text = out.getvalue()
        self.assertIn("round 20: I31 fires (step 5): x", text)
        self.assertIn("round 20: I31 does NOT fire (step None): y", text)
        self.assertIn("REACH OF THE ROUND 20 CODE PATHS (60 sequences): human_class_on_response_row 9 (15.0%)", text)


class Round21Model(unittest.TestCase):
    """FIX134 (round 21, finding B-1 again, model first).  A class the person changes after a reply was counted leaves a
    case with nothing pending and no pack.  FIX135 changed the product, so no sequence fires any more."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True)
    _judged: list | None = None

    def _play(self, item, events=None, only=None):
        return model.play(item["brokers"], events or item["events"], None, False, only=only or item["invariant"],
                          **self.FLAGS)

    @classmethod
    def _judge(cls) -> list:
        """The judge's verdict on every finding (the sequence and its twin), made once."""
        if cls._judged is None:
            original_pairs = model.drafting._template_pairs
            model.drafting._template_pairs = model._cached_template_pairs()
            original_connect, model.db.connect = model._unsynced_connect()
            try:
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, model.FakeSMTP() as server:
                    runner = model.Runner(model.build_template(Path(tmp), server.port), server, Path(tmp))
                    cls._judged = [model.judge_round19(runner, item) for item in model.ROUND21_FINDINGS]
            finally:
                model.drafting._template_pairs = original_pairs
                model.db.connect = original_connect
        return cls._judged

    # -- the sequences -------------------------------------------------------------------------------------------------
    def test_the_four_sequences_name_their_route_and_carry_a_twin(self):
        items = model.ROUND21_FINDINGS
        self.assertEqual(len(items), 4)
        self.assertEqual(len({i["name"] for i in items}), 4)
        for item, route in zip(items, ("full_late_reclass", "late_data_reclass", "refuse_reclass", "window_reclass")):
            self.assertTrue(item["name"].startswith("R21-B1: "), item["name"])
            self.assertIn(route, item["name"])
            self.assertEqual(sorted(item), ["brokers", "draft", "events", "invariant", "name", "same_second", "twin_events"])
            self.assertEqual(item["invariant"], "I5")
            self.assertTrue(item["twin_events"])
        late, late2, refuse, window = (i["events"] for i in items)
        self.assertIn(("review", 0, "acknowledged"), late)  # the person answers the review task acknowledged
        self.assertIn(("review", 0, "acknowledged"), late2)
        self.assertIn(("review", 0, "refused"), refuse)  # a handled reply corrected to refused
        self.assertIn(("reply_reminder", 0, "data_provided", "linked"), window)  # the reply inside the reminder window
        self.assertIn(("reply_erasure", 0, "data_provided", "linked"), late)
        self.assertGreater(late.index(("reply_erasure", 0, "data_provided", "linked")), late.index(("time", 32)))  # after the date
        for item in items:  # the twin has the class from the start: it never asks the person
            self.assertFalse([e for e in item["twin_events"] if e[0] == "review"], item["name"])

    def test_the_twins_read_clean_on_the_product(self):
        for item in model.ROUND21_FINDINGS:
            self.assertIsNone(self._play(item, item["twin_events"]), item["name"])

    def test_no_finding_fires_on_the_product_and_each_is_held_where_its_twin_is_followed_up(self):  # FIX141 (was FIX135)
        items = [dict(item, invariant=(item["invariant"],) + r23.HOLD_INVARIANTS) for item in model.ROUND21_FINDINGS]
        held = r23.with_runner23(lambda runner: [model.judge_round19(runner, item, True) for item in items], r23.HeldRunner23)
        for item, verdict in zip(model.ROUND21_FINDINGS, held):
            self.assertIsNone(verdict["step"], item["name"])  # no invariant and no hold rule fires
            # a corrected case is held: no reminder and no pack, so it ends unlike its twin (class from the start), by design
            self.assertTrue(verdict["twin_differs"], item["name"])
            self.assertNotIn("silence_erasure:ready", verdict["detail"].split(" differs from the twin")[0], item["name"])
        # the third twin takes a ``refused`` reply that nobody reviews: it ends in a silence pack the held case never builds
        self.assertIn("silence_erasure:ready", held[2]["detail"].split("the twin's")[1])

    def test_none_of_the_four_ends_in_a_silent_case(self):  # flipped in FIX135; FIX141: held, and its open task is not excused
        self.assertEqual([r23.play_held(item["brokers"], item["events"], None, False, only=("I5",) + r23.HOLD_INVARIANTS,
                                        **self.FLAGS) for item in model.ROUND21_FINDINGS], [None] * 4)

    def test_the_report_names_the_round_21_findings(self):
        item = {"invariant": "I5", "name": "x", "step": 9, "fires": True, "detail": "d", "twin_differs": True}
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {}, "violations": [],
                 "round21_findings": [item, dict(item, name="y", fires=False, step=None)]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        self.assertIn("round 21: I5 fires (step 9): x", out.getvalue())
        self.assertIn("round 21: I5 does NOT fire (step None): y", out.getvalue())

    # -- the generated class-change table --------------------------------------------------------------------------------
    def test_the_table_is_generated_from_the_classifier_and_the_letter_kinds(self):
        from brokerrights import classify
        kinds = model.round19_kinds()
        cells = model.round21_cells(classify.CLASSES, kinds)
        with_path = set(classify.CLASSES) - set(model.REPLY_NO_PATH)
        self.assertEqual({c["cls"] for c in cells}, with_path)
        self.assertEqual({c["to"] for c in cells}, set(classify.CLASSES))  # every class is a target, moved too
        self.assertEqual({c["kind"] for c in cells}, set(kinds))
        self.assertEqual({c["timing"] for c in cells}, {"in_time", "after_date", "in_window"})
        self.assertEqual({c["way"] for c in cells}, {"classify_set", "review_task"})
        self.assertEqual(len({c["name"] for c in cells}), len(cells))
        self.assertEqual(len(cells), len(kinds) * len(with_path) * (len(classify.CLASSES) - 1) * 3 * 2)
        self.assertFalse([c for c in cells if c["cls"] == c["to"]])
        for cell in cells:
            self.assertEqual(sorted(cell), ["cls", "events", "kind", "name", "timing", "to", "way"])
        self.assertEqual(model.ROUND21_INVARIANTS, ("I5", "I6", "I13", "I14", "R5"))

    def test_a_class_or_a_letter_kind_the_table_does_not_know_fails_until_it_is_covered(self):
        from brokerrights import classify
        with self.assertRaises(ValueError):
            model.round21_cells(list(classify.CLASSES) + ["brand_new_class"], model.round19_kinds())
        with self.assertRaises(ValueError):
            model.round21_cells(classify.CLASSES, model.round19_kinds() + ["brand_new_letter"])

    def test_a_cell_counts_the_reply_then_changes_its_class_by_the_way_it_names(self):
        from brokerrights import classify
        cells = {c["name"]: c for c in model.round21_cells(classify.CLASSES, model.round19_kinds())}
        by_set = cells["auto_reply on access changed to data_provided, in_time, classify_set"]["events"]
        self.assertEqual(by_set, [("run_real",), ("time", 3), ("reply", 0, "other", "linked"), ("run_real",),
                                  ("reclassify", 0, "data_provided", "auto_reply"), ("run_real",)])
        by_task = cells["acknowledged on erasure_objection changed to refused, after_date, review_task"]["events"]
        self.assertEqual(by_task[:5], model._ERASURE19)
        self.assertEqual(by_task[5:], [("time", 40), ("reply_letter", 0, "claimed_erased", "linked", "erasure_objection"),
                                       ("run_real",), ("review", 0, "acknowledged"), ("run_real",),
                                       ("review", 0, "refused"), ("run_real",)])
        window = cells["data_provided on reminder changed to acknowledged, in_window, classify_set"]["events"]
        self.assertEqual(window[3:5], [("time", 3), ("reply_letter", 0, "data_provided", "linked", "reminder")])  # its own window

    def test_cells_that_were_silent_and_cells_that_follow_the_reply_all_read_quiet(self):  # flipped in FIX135
        from brokerrights import classify
        cells = {c["name"]: c for c in model.round21_cells(classify.CLASSES, model.round19_kinds())}
        for name in ("auto_reply on access changed to data_provided, in_time, classify_set",  # were silent at 1a6a35b
                     "acknowledged on access changed to refused, in_time, classify_set",
                     "refused on access changed to data_provided, in_time, classify_set",
                     "no_data on access changed to refused, in_time, classify_set"):
            self.assertIsNone(model.play(["pt-people"], cells[name]["events"], None, False, only=model.ROUND21_INVARIANTS,
                                         **self.FLAGS), name)

    def test_an_invariant_list_in_only_judges_each_of_them_and_ignores_the_rest(self):
        # the product no longer leaves the silent case, so the fault is put back for this test: no reminder is ever planned
        # for a missed row (``_missed_row_unreminded`` read as False), which is route 1 of the finding
        ignored = []
        # FIX138: the corrected class opens a task, which follows the case up; it is put back too
        with mock.patch.object(model.followup, "_missed_row_unreminded", return_value=False),                 mock.patch.object(model.followup, "note_class_correction", lambda conn, row, cls: None):
            found = model.play(["pt-people"], model.ROUND21_FINDINGS[0]["events"], None, False, only=("I5", "I6"),
                               ignored=ignored, **self.FLAGS)
            self.assertEqual(found.invariant, "I5")
            self.assertIsNone(model.play(["pt-people"], model.ROUND21_FINDINGS[0]["events"], None, False, only=("I6", "I13"),
                                         **self.FLAGS))  # I5 is not in the list: the silent case is not judged


def _held_run(item, events=None):
    """FIX141: one sequence of a finding through the held runner, judged by its invariant and the hold rules; returns the
    violation (or None) and the end state of the cases (``model.signature22``)."""
    seen: dict = {}

    def probe(runner, step, event):
        if step == len(runner.events) - 1:
            conn = runner._conn()
            try:
                seen["sig"] = model.signature22(conn)
                seen["tasks"] = [(r["task_key"], r["status"], json.loads(r["payload_json"] or "{}").get("note", ""))
                                 for r in conn.execute("SELECT task_key, status, payload_json FROM human_tasks "
                                                       "WHERE kind = 'review_reply' ORDER BY id")]
            finally:
                conn.close()
    invariants = tuple(item["invariant"]) if isinstance(item["invariant"], (tuple, list)) else (item["invariant"],)
    seq = model._round19_seq(dict(item, invariant=invariants + r23.HOLD_INVARIANTS), events)
    found = r23.with_runner23(lambda runner: runner.execute(seq, 1, probe), r23.HeldRunner23)
    return found, seen


class Round21Fix135(unittest.TestCase):
    """FIX135 (round 21, finding B-1): no silent case after a class correction.  A missed row no reminder covers is chased,
    a handled reply whose class the person changes is NOT handled again (FIX138; FIX135 applied the new class's effect, which
    is not safe twice), and a reminder window follows the current class and gets its pack."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True, round20=True)

    @classmethod
    def _judge(cls, items) -> list:
        original_pairs = model.drafting._template_pairs
        model.drafting._template_pairs = model._cached_template_pairs()
        original_connect, model.db.connect = model._unsynced_connect()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, model.FakeSMTP() as server:
                runner = model.Runner(model.build_template(Path(tmp), server.port), server, Path(tmp))
                return [model.judge_round19(runner, item, True) for item in items]
        finally:
            model.drafting._template_pairs = original_pairs
            model.db.connect = original_connect

    def _rows(self, events, probe_at, sql):
        """What *sql* reads after step *probe_at* of *events* (the first column of every row)."""
        seen = {}

        def probe(runner, step, event):
            if step == probe_at:
                conn = runner._conn()
                try:
                    seen["rows"] = [tuple(r) for r in conn.execute(sql)]
                finally:
                    conn.close()
        self.assertIsNone(r23.play_held(["pt-people"], events, probe, False, **self.FLAGS))  # FIX141: the hold rules judge it
        return seen["rows"]

    # -- the reminder window (route 3, and the Opus addendum) ------------------------------------------------------------
    def test_a_window_sequence_has_a_twin_and_the_reply_inside_the_window(self):
        names = [item["name"] for item in model.ROUND21_WINDOW]
        self.assertEqual(len(names), len(set(names)))
        for item in model.ROUND21_WINDOW:
            self.assertTrue(item["name"].startswith("R21-B1b: "), item["name"])
            self.assertEqual(item["invariant"], "I31")
            self.assertTrue(item["twin_events"])
            self.assertFalse([e for e in item["twin_events"] if e[0] in ("review", "reclassify")], item["name"])
            events = item["events"]
            reply = [i for i, e in enumerate(events) if e[:2] == ("reply_erasure", 0)][0]
            self.assertIn(("time", 5), events[:reply])  # after the reminder went out, before its window closes
        self.assertTrue(any(("reclassify", 0, "acknowledged") in item["events"] for item in model.ROUND21_WINDOW))

    def test_a_corrected_window_is_held_it_builds_no_silence_pack_where_its_twin_does(self):  # FIX141 (was: reads open)
        for item in model.ROUND21_WINDOW:
            found, held = _held_run(dict(item, invariant=("I31", "I5")))
            self.assertIsNone(found, item["name"])  # no invariant, no hold rule: the case is held and its task is open
            twin_found, twin = _held_run(item, item["twin_events"])
            self.assertIsNone(twin_found, item["name"])
            self.assertIn("silence_erasure ready", twin["sig"][0]["packs"], item["name"])  # the twin is followed up
            self.assertNotIn("silence_erasure ready", held["sig"][0]["packs"], item["name"])  # the held case builds no pack
            self.assertEqual([t[1] for t in held["tasks"] if t[0] == "hold"], ["open"], item["name"])

    def test_the_window_row_stays_met_when_its_reply_is_corrected_and_no_pack_is_built(self):  # FIX141 (was: back to open)
        item = model.ROUND21_WINDOW[0]
        at = item["events"].index(("review", 0, "acknowledged"))
        sql = "SELECT status FROM deadlines WHERE kind = 'reminder_window' ORDER BY id"
        self.assertEqual(self._rows(item["events"], at - 1, sql), [("met",)])  # the reply in the window met it
        self.assertEqual(self._rows(item["events"], at, sql), [("met",)])  # the review at once: the row is not read again
        self.assertEqual(self._rows(item["events"], len(item["events"]) - 1, "SELECT reason, status FROM complaints"), [])
        self.assertEqual(self._rows(item["events"], len(item["events"]) - 1,
                                    "SELECT task_key, status FROM human_tasks WHERE task_key = 'hold'"), [("hold", "open")])

    def test_i31_reads_the_window_rows_too(self):
        # nothing re-derives a row (settle off): only the window row of b1b_full is stored met against replies that no
        # longer meet it, so the one finding is I31 on the window
        item = model.ROUND21_WINDOW[0]
        with mock.patch.object(model.followup, "settle_response_rows", lambda conn, today: None):
            found = model.play(item["brokers"], item["events"], None, False, only="I31", **self.FLAGS)
        self.assertEqual(found.invariant, "I31")
        self.assertIn("is stored met, but the replies on file read", found.detail)
        self.assertIn("(row 3)", found.detail)  # the erasure reminder's window (2027-04-24), not a statutory row

    def test_a_window_stored_met_with_no_reply_to_support_it_reads_as_its_date_says(self):
        item = model.ROUND21_WINDOW[0]
        at = item["events"].index(("review", 0, "acknowledged"))
        seen = {}

        def probe(runner, step, event):
            if step == at:
                conn = runner._conn()
                try:
                    conn.execute("UPDATE deadlines SET status = 'met' WHERE kind = 'reminder_window'")
                    row = conn.execute("SELECT * FROM deadlines WHERE kind = 'reminder_window'").fetchone()
                    seen["outcome"] = followup.deadline_outcome(conn, row, _dt.date(2027, 4, 22))[0]
                    seen["later"] = followup.deadline_outcome(conn, row, _dt.date(2027, 9, 1))[0]
                finally:
                    conn.close()
        model.play(item["brokers"], item["events"][:at + 1], probe, False, **self.FLAGS)
        self.assertEqual((seen["outcome"], seen["later"]), ("open", "missed"))

    # -- the missed row no reminder covers (route 1) ----------------------------------------------------------------------
    def test_a_late_reply_corrected_to_acknowledged_is_held_and_gets_no_reminder_its_twin_gets(self):  # FIX141
        item = model.ROUND21_FINDINGS[0]
        reminders = "SELECT kind, state FROM requests WHERE kind = 'reminder' ORDER BY id"
        last = len(item["events"]) - 1
        self.assertEqual(self._rows(item["events"], last, reminders), [])  # held: no reminder of any kind
        self.assertEqual(self._rows(item["twin_events"], len(item["twin_events"]) - 1, reminders), [("reminder", "sent")])
        item2 = model.ROUND21_FINDINGS[1]
        # the access letter was reminded after its own silence, before the correction; the erasure letter is not reminded now
        before = item2["events"].index(("review", 0, "acknowledged")) - 1
        self.assertEqual(self._rows(item2["events"], before, reminders), [("reminder", "sent")])
        self.assertEqual(self._rows(item2["events"], len(item2["events"]) - 1, reminders), [("reminder", "sent")])

    def test_a_missed_row_that_a_late_reply_answers_stays_missed_and_a_held_case_plans_no_reminder(self):  # FIX141
        item = model.ROUND21_FINDINGS[0]
        at = item["events"].index(("review", 0, "acknowledged"))
        # before the review the late data reply answers the row (answered_late): it stays missed and no reminder is planned
        sql = "SELECT status FROM deadlines WHERE kind = 'statutory_response' ORDER BY id"
        self.assertEqual(self._rows(item["events"], at - 1, sql), [("met",), ("missed",)])
        self.assertEqual(self._rows(item["events"], at - 1, "SELECT kind FROM requests WHERE kind = 'reminder'"), [])
        # after the correction the case is held: the missed row is still missed and the reminder is still not planned
        last = len(item["events"]) - 1
        self.assertEqual(self._rows(item["events"], last, sql), [("met",), ("missed",)])
        self.assertEqual(self._rows(item["events"], last, "SELECT 1 FROM requests WHERE kind = 'reminder'"), [])

    def test_settling_leaves_a_missed_row_alone_once_a_reminder_covers_it(self):
        item = model.ROUND21_FINDINGS[0]
        last = len(item["events"]) - 1
        sql = "SELECT status FROM deadlines WHERE kind = 'statutory_response' ORDER BY id"
        seen = {}

        def probe(runner, step, event):
            if step == last:
                conn = runner._conn()
                try:
                    seen["before"] = [tuple(r) for r in conn.execute(sql)]
                    with model.db.transaction(conn):
                        followup.settle_response_rows(conn, followup.util.today_local())
                    seen["after"] = [tuple(r) for r in conn.execute(sql)]
                finally:
                    conn.close()
        self.assertIsNone(model.play(["pt-people"], item["events"], probe, False, **self.FLAGS))
        self.assertEqual(seen["before"], [("met",), ("missed",)])
        self.assertEqual(seen["after"], seen["before"])  # the reminder went out: the row is not opened for a second one

    # -- a handled reply whose class the person changes (route 2) -------------------------------------------------------
    def test_a_handled_reply_corrected_to_refused_is_not_handled_again_and_a_task_names_the_refusal(self):  # FIX138; FIX141: the one task is the hold task
        item = model.ROUND21_FINDINGS[2]
        at = item["events"].index(("review", 0, "refused"))
        sql = "SELECT handled_at IS NULL FROM messages WHERE direction = 'in' ORDER BY id DESC LIMIT 1"
        self.assertEqual(self._rows(item["events"], at - 1, sql), [(0,)])  # handled under data_provided
        self.assertEqual(self._rows(item["events"], at, sql), [(0,)])  # and still: nothing waits to be applied
        packs = "SELECT reason, status FROM complaints ORDER BY id"
        self.assertEqual(self._rows(item["events"], at + 1, packs), [])
        tasks = "SELECT task_key FROM human_tasks WHERE task_key = 'hold' AND status = 'open'"
        self.assertEqual(len(self._rows(item["events"], at + 1, tasks)), 1)
        incidents = "SELECT kind FROM incidents WHERE kind = 'refusal'"
        self.assertEqual(self._rows(item["events"], at + 1, incidents), [])
        longer = item["events"] + [("run_real",), ("time", 20), ("run_real",)]  # more runs add no pack, incident or task
        self.assertEqual(self._rows(longer, len(longer) - 1, packs), [])
        self.assertEqual(len(self._rows(longer, len(longer) - 1, tasks)), 1)

    def test_the_refusal_is_not_applied_a_second_time_so_the_reviewed_twin_holds_what_the_sequence_lacks(self):  # FIX138
        item = model.ROUND21_FINDINGS[2]
        reviewed_twin = _FULL21_REVIEWED_REFUSAL
        (verdict,) = self._judge([dict(item, twin_events=reviewed_twin)])
        self.assertTrue(verdict["twin_differs"], verdict["detail"])
        self.assertIn("'packs': ['refusal:ready']", verdict["detail"])  # the twin's side: the task is the sequence's

    def test_the_class_set_by_classify_set_on_a_handled_reply_opens_the_task_and_applies_nothing(self):  # FIX138
        events = [e for e in model.ROUND21_FINDINGS[2]["events"]]
        events[events.index(("review", 0, "refused"))] = ("reclassify", 0, "refused", "data_provided")
        self.assertIsNone(model.play(["pt-people"], events, None, False, only="I5", **self.FLAGS))
        self.assertEqual(self._rows(events, len(events) - 1, "SELECT reason, status FROM complaints ORDER BY id"), [])
        self.assertEqual(len(self._rows(events, len(events) - 1, "SELECT 1 FROM human_tasks WHERE status = 'open' "
                                        "AND task_key = 'hold'")), 1)

    def test_a_class_change_of_a_handled_reply_leaves_no_duplicate_letter_or_pack(self):
        """A sample of the generated table (the whole table was swept: logs/round21-sweep.md): every class a data_provided,
        a refused, an acknowledged and a no_data reply on the erasure letter is changed to, by classify set."""
        from brokerrights import classify
        cells = [c for c in model.round21_cells(classify.CLASSES, model.round19_kinds())
                 if c["kind"] == "erasure_objection" and c["timing"] == "in_time" and c["way"] == "classify_set"
                 and c["cls"] in ("data_provided", "refused", "acknowledged", "no_data")]
        self.assertEqual(len(cells), 4 * (len(classify.CLASSES) - 1))
        bad = []
        original_pairs = model.drafting._template_pairs
        model.drafting._template_pairs = model._cached_template_pairs()
        original_connect, model.db.connect = model._unsynced_connect()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, model.FakeSMTP() as server:
                runner = model.Runner(model.build_template(Path(tmp), server.port), server, Path(tmp))
                for cell in cells:
                    item = {"name": cell["name"], "events": cell["events"], "invariant": model.ROUND21_INVARIANTS}
                    found = runner.execute(model._round19_seq(item, None, False), 1, None)
                    if found is not None:
                        bad.append((cell["name"], found.invariant, found.detail[:120]))
        finally:
            model.drafting._template_pairs = original_pairs
            model.db.connect = original_connect
        self.assertEqual(bad, [])


_FULL21_REVIEWED_REFUSAL = model._FULL21 + [("time", 3), ("reply_erasure", 0, "refused", "linked"), ("run_real",),
                                            ("review", 0, "refused"), ("run_real",)]


class Round22Model(unittest.TestCase):
    """FIX137 (round 22, model first).  A class correction on a handled reply re-applies its effects, which are not safe to
    apply twice: a second id_wall pack, the pause taken twice (a false legal date), a refusal recorded twice, an
    extension row kept or written twice, a reminder cancelled on every run.  Each finding is a sequence with a twin (the
    case with the class it ends in from the start).  FIX138 reverted the re-apply; the tests marked ``flipped in FIX138``
    were written against the fault and now assert that it is gone."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True, round20=True)
    _judged: list | None = None

    @classmethod
    def _judge(cls) -> list:
        if cls._judged is None:
            cls._judged = model.with_runner(lambda runner: [model.judge_round22(runner, i) for i in model.ROUND22_FINDINGS])
        return cls._judged

    def _verdict(self, start):
        (found,) = [v for v in self._judge() if start in v["name"]]
        return found

    # -- the sequences ---------------------------------------------------------------------------------------------------
    def test_the_seven_sequences_name_their_finding_and_carry_a_twin(self):
        items = model.ROUND22_FINDINGS
        tags = [i["name"].split(":")[0] for i in items]
        self.assertEqual(tags, ["R22-F1", "R22-F2", "R22-F2", "R22-F3", "R22-F4", "R22-F4", "R22-O1"])
        self.assertEqual(len({i["name"] for i in items}), 7)
        for item, route in zip(items, ("idflip", "mi_to_id", "miflip", "dmref", "refflip", "extflip_late", "extone")):
            self.assertIn(f"({route})", item["name"])
            self.assertEqual(item["invariant"], "I5")
            self.assertEqual(bool(item["twin_events"]), route != "dmref", route)  # dmref is judged by its runs alone
            self.assertEqual(item["repeat"], route == "dmref", route)
            self.assertEqual(item["events"][0], ("run_real",))
        for item in items:  # a twin never corrects a class: the class is right from the start
            self.assertFalse([e for e in item["twin_events"] or [] if e[0] == "reclassify" and e[3] in ("id_request",
                             "more_info_request", "refused")], item["name"])
        idflip, mi_to_id, miflip, dmref, refflip, extflip, extone = (i["events"] for i in items)
        self.assertEqual(idflip[-4:], [("reclassify", 0, "acknowledged", "id_request"), ("run_real",),
                                       ("reclassify", 0, "id_request", "acknowledged"), ("run_real",)])  # away and back
        self.assertIn(("more_info_done", 0, "answered_by_human"), mi_to_id)  # the pause was ended before the correction
        self.assertEqual(mi_to_id[-2], ("reclassify", 0, "id_request", "more_info_request"))
        self.assertEqual(sum(e[:3] == ("reclassify", 0, "more_info_request") for e in miflip), 1)
        self.assertEqual(dmref[6], ("reply_letter", 0, "refused", "linked", "objection_dm"))  # a letter of another chain
        self.assertGreaterEqual(sum(e == ("run_real",) for e in dmref[10:]), 4)  # runs after the date, one a day
        self.assertEqual(sum(e[0] == "reclassify" for e in refflip), 2)
        self.assertEqual(sum(e[0] == "reclassify" for e in extflip), 3)  # more than one change, ending on extension
        self.assertEqual(extone[-2], ("reclassify", 0, "acknowledged", "extension"))

    def test_every_twin_reads_clean_on_the_product(self):
        for item in model.ROUND22_FINDINGS:
            if item["twin_events"]:
                self.assertIsNone(model.play(item["brokers"], item["twin_events"], None, False, only=item["invariant"],
                                             **self.FLAGS), item["name"])

    # -- the judge ---------------------------------------------------------------------------------------------------------
    def test_diff22_names_each_key_that_differs_and_a_case_count_that_does(self):
        one = [{"dl": ["a"], "inc": ["x x1"], "packs": [], "letters": ["l"]}]
        self.assertEqual(model.diff22(one, [dict(one[0])]), [])
        self.assertEqual(model.diff22(one, [dict(one[0], inc=["x x2"])]), ["inc: ['x x1'] against the twin's ['x x2']"])
        self.assertEqual(len(model.diff22(one, [dict(one[0], dl=["b"], packs=["p"])])), 2)
        self.assertEqual(model.diff22(one, [dict(one[0], letters=["m"])], ("dl", "inc", "packs")), [])  # keys narrow it
        self.assertEqual(model.diff22(one, one + one), ["1 cases against the twin's 2"])

    def test_the_cancel_watch_collects_the_refs_each_run_reports_and_puts_the_run_back(self):
        report = {"x": "cancelled BR-AAAAAAAA-03: the request was answered", "y": ["cancelled BR-AAAAAAAA-03: again"]}
        calls = []
        seen: list = []
        with mock.patch.object(model.routine, "_execute", lambda **kw: calls.append(kw) or (10, report, None)):
            fake = model.routine._execute
            with model._watch_cancels(seen):
                self.assertNotEqual(model.routine._execute, fake)
                model.routine._execute(send=True)
                model.routine._execute(send=True)
            self.assertIs(model.routine._execute, fake)  # put back
        self.assertEqual(seen, [["BR-AAAAAAAA-03"], ["BR-AAAAAAAA-03"]])
        self.assertEqual(len(calls), 2)

    def test_the_judge_fires_on_a_reminder_two_runs_both_cancel_and_not_on_one_run(self):
        item = dict(model.ROUND22_FINDINGS[3], events=[("run_real",), ("run_real",)])

        def judged(runs):
            real = model.routine._execute
            queue = iter(runs)

            def fake(*args, **kwargs):
                result = real(*args, **kwargs)
                return result[0], dict(result[1], note=next(queue, "")), result[2]
            with mock.patch.object(model.routine, "_execute", fake):
                return model.with_runner(lambda runner: model.judge_round22(runner, item))
        twice = judged(["cancelled BR-AAAAAAAA-03: x"] * 3)
        self.assertEqual(twice["repeats"], ["BR-AAAAAAAA-03"])
        self.assertTrue(twice["fires"])
        once = judged(["cancelled BR-AAAAAAAA-03: x", "", ""])
        self.assertEqual(once["repeats"], [])

    # -- the findings are gone (flipped in FIX138) -------------------------------------------------------------------------
    def _held22(self, start):
        """The held run of the finding whose name contains *start*: its violation (None) and its end state."""
        (item,) = [i for i in model.ROUND22_FINDINGS if start in i["name"]]
        return _held_run(item)

    def test_f1_idflip_gives_no_second_id_wall_pack_or_id_demand_incident(self):  # flipped in FIX138; held in FIX141
        found, end = self._held22("(idflip)")
        self.assertIsNone(found)  # no invariant and no hold rule fires
        (case,) = end["sig"]
        self.assertEqual(case["inc"], ["id_demand x1"])  # the demand of the first correction; away and back adds none
        self.assertEqual(case["packs"], [])
        self.assertEqual(len([line for line in case["letters"] if line.startswith("id_wall_reply")]), 1)
        # the date never moved (2027-04-01).  R44c: it stays ``open``, not ``missed``, under the owner's ruling: the broker's
        # ID demand came while the date ran (the pause ended the day it began, so ``followup._chain_demands`` is the only
        # trace), so the date counts as changed, and an unconfirmed changed date never becomes a ``missed`` fact
        # (``followup._remind``).  No person can confirm it here: the run of the demand saw the date paused (no task while
        # paused) and the correction held the case before the next run, and a held case is never asked (design 8;
        # ``_ask_confirmations``).  Nothing is lost: a held case gets no automatic letter or pack anyway, and its hold task
        # (below) is the person's way forward.  Before R44 the held branch of ``_remind`` wrote it missed.
        self.assertEqual(case["dl"], ["statutory_response 2027-04-01 open"])
        self.assertEqual([t[1] for t in end["tasks"] if t[0] == "hold"], ["open"])

    def test_f2_mi_to_id_and_miflip_move_the_statutory_date_once_at_most(self):  # flipped in FIX138; held in FIX141
        for route in ("(miflip)", "(mi_to_id)"):
            found, end = self._held22(route)
            self.assertIsNone(found, route)
            # the case answered the more_info task, so the date moved once (the 6 days of the pause); the class the person
            # set later applies nothing, and a pause counted twice would give 2027-04-13
            self.assertEqual(end["sig"][0]["dl"], ["statutory_response 2027-04-07 missed"], route)
            self.assertEqual(end["sig"][0]["packs"], [], route)
            self.assertEqual([t[1] for t in end["tasks"] if t[0] == "hold"], ["open"], route)

    def test_f3_dmref_reports_no_cancelled_reminder_in_more_than_one_run(self):  # flipped in FIX138
        verdict = self._verdict("(dmref)")
        self.assertFalse(verdict["fires"], verdict)
        self.assertEqual(verdict["repeats"], [])

    def test_f4_refflip_records_the_refusal_once_and_extflip_late_writes_one_extension_row(self):  # flipped in FIX138
        for route in ("(refflip)", "(extflip_late)"):
            verdict = self._verdict(route)
            self.assertFalse(verdict["fires"], verdict)
            self.assertFalse(verdict["twin_differs"], route)

    def test_o1_extone_keeps_the_extended_row_and_its_date_when_the_class_is_corrected(self):  # FIX141 (was: ends the row)
        found, end = self._held22("(extone)")
        self.assertIsNone(found)
        (case,) = end["sig"]
        # the hold keeps what the notice made: the extended date, and the statutory row it closed; nothing is derived again
        self.assertEqual(case["dl"], ["extended_response 2027-06-01 missed", "statutory_response 2027-04-01 cancelled"])
        self.assertEqual(case["letters"], ["access sent 2027-03-01"])  # no reminder, no erasure letter
        self.assertEqual(case["packs"], [])
        self.assertEqual([t[1] for t in end["tasks"] if t[0] == "hold"], ["open"])

    def test_the_judge_reports_every_round_22_finding_and_nothing_without_findings19(self):  # flipped in FIX138
        summary = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                            round16=True, findings16=False, round17=True, findings17=False, round18=True,
                            findings18=False, round19=True, findings19=True)
        self.assertEqual([i["name"] for i in summary["round22_findings"]], [i["name"] for i in model.ROUND22_FINDINGS])
        # FIX141: a corrected case is held, so it ends unlike its twin by design; the held judge finds no violation in any
        items = [dict(i, invariant=(i["invariant"],) + r23.HOLD_INVARIANTS) for i in model.ROUND22_FINDINGS]
        held = r23.with_runner23(lambda runner: [model.judge_round22(runner, i) for i in items], r23.HeldRunner23)
        self.assertEqual([v["name"] for v in held if v["step"] is not None], [])
        self.assertEqual([v["name"] for v in held if v["repeats"]], [])  # no reminder is cancelled by two runs
        quiet = model.run(0, 1, fixed=False, refusal_check=False, reach_check=False, round14=True, round15=True,
                          round16=True, findings16=False, round17=True, findings17=False, round18=True,
                          findings18=False, round19=True, findings19=False)
        self.assertEqual(quiet["round22_findings"], [])

    def test_the_report_names_the_round_22_findings(self):
        item = {"invariant": "I5", "name": "x", "step": 9, "fires": True, "detail": "d", "twin_differs": True}
        found = {"sequences": 0, "base_seed": 1, "steps": 0, "skipped_events": 0, "by_invariant": {}, "violations": [],
                 "round22_findings": [item, dict(item, name="y", fires=False, step=None)]}
        out = io.StringIO()
        with mock.patch.object(model, "run", return_value=found), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--seeds", "0", "--report"]), 0)
        self.assertIn("round 22: I5 fires (step 9): x", out.getvalue())
        self.assertIn("round 22: I5 does NOT fire (step None): y", out.getvalue())

    # -- the class-change sweep -------------------------------------------------------------------------------------------
    def _cells(self, **kw):
        from brokerrights import classify
        return model.round22_cells(classify.CLASSES, model.round19_kinds(), **kw)

    def test_the_sweep_allows_more_than_one_change_and_starts_from_moved_and_verify_link(self):
        from brokerrights import classify
        n, k = len(classify.CLASSES), len(model.round19_kinds())
        singles = sum(1 for _ in self._cells(max_changes=1))
        self.assertEqual(singles, k * n * (n - 1) * 3 * 2)  # the table of round 21, now with moved and verify_link
        names, chains, sources, ways = set(), set(), set(), set()
        total = 0
        for cell in self._cells():
            total += 1
            names.add(cell["name"])
            chains.add(len(cell["chain"]))
            sources.add(cell["cls"])
            ways.add((len(cell["chain"]), cell["ways"]))
            self.assertEqual(cell["to"], cell["chain"][-1])
        self.assertEqual(total, k * n * 3 * 2 * ((n - 1) + (n - 1) ** 2))
        self.assertEqual(len(names), total)
        self.assertEqual(chains, {1, 2})
        self.assertEqual(sources, set(classify.CLASSES))
        self.assertLessEqual({"moved", "verify_link"}, sources)
        self.assertEqual(ways, {(1, "classify_set"), (1, "review_task"), (2, "classify_set"), (2, "review_task")})

    def test_a_cell_changes_the_class_in_order_and_its_twin_has_the_last_class_from_the_start(self):
        cells = {c["name"]: c for c in self._cells()}
        away_and_back = cells["id_request on access changed to acknowledged then id_request, in_time, classify_set"]
        self.assertEqual(away_and_back["events"], [("run_real",), ("time", 3), ("reply", 0, "id_request", "linked"),
                                                   ("run_real",), ("reclassify", 0, "acknowledged", "id_request"),
                                                   ("run_real",), ("reclassify", 0, "id_request", "acknowledged"),
                                                   ("run_real",)])
        self.assertEqual(away_and_back["twin_events"], [("run_real",), ("time", 3), ("reply", 0, "id_request", "linked"),
                                                        ("run_real",), ("run_real",), ("run_real",)])  # as many runs
        by_task = cells["refused on access changed to acknowledged then refused, after_date, review_task"]["events"]
        self.assertEqual(by_task[-4:], [("review", 0, "acknowledged"), ("run_real",),
                                        ("reclassify", 0, "refused", "acknowledged"), ("run_real",)])  # the task, then set
        moved = cells["moved on access changed to acknowledged, in_time, classify_set"]
        self.assertEqual(moved["events"][2], ("reply", 0, "moved", "linked"))
        verify = cells["verify_link on access changed to acknowledged, in_time, classify_set"]
        self.assertEqual(verify["events"][2:6], [("reply", 0, "claimed_erased", "linked"), ("run_real",),
                                                 ("review", 0, "verify_link"), ("run_real",)])
        for cell in itertools.islice(cells.values(), 0, None, 97):
            self.assertFalse([e for e in cell["twin_events"] if e[0] == "reclassify"], cell["name"])
            self.assertEqual(cell["twin_events"][-len(cell["chain"]):], [("run_real",)] * len(cell["chain"]), cell["name"])

    def test_a_single_change_cell_is_the_cell_of_round_21(self):
        from brokerrights import classify
        old = {c["name"]: c for c in model.round21_cells([c for c in classify.CLASSES if c not in model.REPLY_NO_PATH],
                                                         model.round19_kinds())}
        new = {c["name"]: c for c in self._cells(max_changes=1)}
        for name in ("auto_reply on access changed to data_provided, in_time, classify_set",
                     "acknowledged on erasure_objection changed to refused, after_date, review_task",
                     "data_provided on reminder changed to acknowledged, in_window, classify_set"):
            self.assertEqual(new[name]["events"], old[name]["events"], name)

    def test_a_class_or_a_letter_kind_the_sweep_does_not_know_fails_until_it_is_covered(self):
        from brokerrights import classify
        with self.assertRaises(ValueError):
            model.round22_cells(list(classify.CLASSES) + ["brand_new_class"], model.round19_kinds())
        with self.assertRaises(ValueError):
            model.round22_cells(classify.CLASSES, model.round19_kinds() + ["brand_new_letter"])
        self.assertTrue(next(iter(model.round22_cells(classify.CLASSES, model.round19_kinds()))))

    def test_the_sweep_leaves_the_former_flips_and_the_quiet_cells_alone(self):  # flipped in FIX138; FIX141: held sweep
        from brokerrights import classify
        cells = {c["name"]: c for c in r23.round23_cells(classify.CLASSES, model.round19_kinds())}
        names = ("id_request on access changed to acknowledged then id_request, in_time, classify_set",
                 "more_info_request on access changed to acknowledged then more_info_request, in_time, classify_set",
                 "refused on access changed to acknowledged then refused, in_time, classify_set",
                 "data_provided on access changed to acknowledged, in_time, classify_set",
                 "acknowledged on access changed to auto_reply, in_time, classify_set",
                 "verify_link on access changed to acknowledged, in_time, classify_set",
                 "extension on access changed to acknowledged, in_time, classify_set")
        self.assertEqual(r23.sweep23([cells[n] for n in names]), [])  # held cells by the hold rules, none masked by a task

    def test_a_cell_whose_new_class_applies_nothing_is_held_and_fires_the_hold_rules_without_the_hold(self):  # FIX141
        from brokerrights import classify
        cell = {c["name"]: c for c in r23.round23_cells(classify.CLASSES, model.round19_kinds())}[
            "acknowledged on access changed to refused, in_time, classify_set"]
        self.assertEqual(r23.sweep23([cell]), [])  # no refusal pack; the case is held and one open task says so
        with mock.patch.object(model.followup, "note_class_correction", lambda conn, row, cls: None):
            (bad,) = r23.sweep23([cell])
        self.assertTrue(bad["fires"], bad)  # nothing held and nobody told: the model holds the case, so H3 names it
        self.assertIn("H3", bad["detail"])
        self.assertIn("0 open hold tasks", bad["detail"])

    def test_the_sweep_fires_when_the_statutory_date_of_the_first_letter_moved(self):
        item = dict(model.ROUND22_FINDINGS[0], invariant="I5", twin_events=None, arrival_events=model.ROUND22_FINDINGS[1]["events"][:7])
        verdict = model.with_runner(lambda runner: model.judge_round22(runner, item, model.ROUND22_SWEEP_KEYS, explain=True))
        self.assertTrue(verdict["fires"], verdict)
        self.assertEqual(len(verdict["dates"]), 1, verdict)
        self.assertIn("the statutory date moved", verdict["detail"])
        quiet = dict(item, arrival_events=item["events"])
        self.assertFalse(model.with_runner(lambda runner: model.judge_round22(runner, quiet, model.ROUND22_SWEEP_KEYS,
                                                                              explain=True))["fires"])

    def test_the_sweep_command_judges_every_nth_cell_and_exits_0(self):
        seen = []

        def fake(cells, progress=None):
            seen.extend(cells)
            return [{"name": "n", "detail": "d"}]
        out = io.StringIO()
        with mock.patch.object(model, "sweep22", fake), contextlib.redirect_stdout(out):
            self.assertEqual(model.main(["--sweep22", "50000"]), 0)
        self.assertEqual(len(seen), 3)  # 107 016 cells: indexes 0, 50 000 and 100 000
        self.assertIn("every 50000th cell, 1 fire", out.getvalue())
        self.assertIn("  n: d", out.getvalue())


class Round22Fix138(unittest.TestCase):
    """FIX138 (round 22), held in FIX141: a class correction on a handled reply re-runs nothing.  FIX141 holds the case: ONE
    human task (key ``hold``) says what the earlier handling left standing and what the new class would have done, and the
    case gets no letter, no pack and no new date.  The tests of the per-route code (the extended row that follows the
    class, the ``:reclass`` key per message) are replaced by hold assertions: ``logs/round23-removed.md``."""

    FLAGS = dict(round14=True, round15=True, round16=True, round17=True, round18=True, round19=True, round20=True)
    RECLASS = "SELECT task_key, status, payload_json FROM human_tasks WHERE task_key = 'hold' ORDER BY id"

    def _at(self, events, probe_at, work, only=None):
        """``work(conn)`` after step *probe_at* of *events*; its return value (the sequence reads clean)."""
        seen = {}

        def probe(runner, step, event):
            if step == probe_at:
                conn = runner._conn()
                try:
                    seen["out"] = work(conn)
                finally:
                    conn.close()
        self.assertIsNone(r23.play_held(["pt-people"], events, probe, False, only=only, **self.FLAGS))
        return seen["out"]

    def _rows(self, events, probe_at, sql):
        return self._at(events, probe_at, lambda conn: [tuple(r) for r in conn.execute(sql)])

    def _end(self, events, sql):
        return self._rows(events, len(events) - 1, sql)

    def _note(self, events, at=None):
        (task,) = self._at(events, len(events) - 1 if at is None else at,
                           lambda conn: [r for r in conn.execute(self.RECLASS) if r["status"] == "open"])
        return json.loads(task["payload_json"])["note"]

    # -- the task ----------------------------------------------------------------------------------------------------------
    def test_a_refusal_set_on_a_handled_data_reply_applies_nothing_and_opens_one_task(self):
        item = model.ROUND21_FINDINGS[2]
        at = item["events"].index(("review", 0, "refused"))
        self.assertEqual(self._rows(item["events"], at - 1, self.RECLASS), [])
        (task,) = self._rows(item["events"], at, self.RECLASS)  # the person's answer: the task is there at once
        self.assertEqual((task[0], task[1]), ("hold", "open"))
        last = len(item["events"]) - 1
        self.assertEqual(self._rows(item["events"], last, "SELECT handled_at IS NULL FROM messages WHERE direction = 'in' "
                                    "ORDER BY id DESC LIMIT 1"), [(0,)])  # still handled; nothing is handled again
        self.assertEqual(self._rows(item["events"], last, "SELECT reason, status FROM complaints"), [])
        self.assertEqual(self._rows(item["events"], last, "SELECT kind FROM incidents WHERE kind = 'refusal'"), [])
        note = self._note(item["events"])
        self.assertIn("message 4 was handled as data_provided; you set refused", note)
        self.assertIn("Not applied for refused: no refusal incident and no complaint pack were made", note)
        self.assertRegex(note, r"tasks done \d+ --outcome refused, or tasks dismiss \d+ --reason TEXT")
        self.assertIn("this case sends no letter and builds no complaint pack by itself", note)

    def test_a_second_correction_while_the_task_is_open_rewrites_the_one_task(self):
        item = model.ROUND21_FINDINGS[2]
        events = item["events"] + [("reclassify", 0, "data_provided", "refused"), ("run_real",),
                                   ("reclassify", 0, "refused", "data_provided"), ("run_real",)]
        (task,) = self._end(events, self.RECLASS)
        self.assertEqual(task[1], "open")
        note = json.loads(task[2])["note"]
        self.assertIn("handled as data_provided; you set refused", note)  # the note names the class NOW, the last correction
        self.assertIn("--outcome refused", note)
        self.assertNotIn("--outcome data_provided", note)  # the first note's command would set the class back
        self.assertEqual(self._end(events, "SELECT reason FROM complaints"), [])
        self.assertEqual(self._end(events, "SELECT kind FROM incidents WHERE kind = 'refusal'"), [])

    def test_the_task_can_be_closed_by_the_person_in_every_state_and_the_hold_stays(self):
        from brokerrights import tasks
        for how in ("done", "dismiss"):
            for events in (_REFUSED22, _CLOSED22, _EXT_CORRECTED22, _MI_CORRECTED22):
                def act(conn, how=how):
                    task = conn.execute("SELECT * FROM human_tasks WHERE task_key = 'hold' AND status = 'open'").fetchone()
                    if how == "done":
                        tasks.done(conn, int(task["id"]), outcome=json.loads(task["payload_json"])["class"])
                    else:
                        tasks.dismiss(conn, int(task["id"]), "decided by hand")
                    return ([r[0] for r in conn.execute("SELECT status FROM human_tasks WHERE task_key = 'hold'")],
                            [r[0] is not None for r in conn.execute("SELECT held_at FROM cases")])
                # closing the task does not resume the automation: no second task, and the flag stays (H4)
                self.assertEqual(self._at(events, len(events) - 1, act, only=("I6", "I13", "I14", "R5")),
                                 (["done" if how == "done" else "dismissed"], [True]), (how, events[-3:]))

    # -- what it says stands (C2, C3, C4) -----------------------------------------------------------------------------------
    def test_c2_a_closing_class_corrected_leaves_the_case_closed_and_the_task_says_so(self):
        stage = "SELECT stage FROM cases ORDER BY id"
        self.assertTrue(self._end(_CLOSED22[:-2], stage)[0][0].startswith("closed"))
        self.assertTrue(self._end(_CLOSED22, stage)[0][0].startswith("closed"))  # stays closed
        note = self._note(_CLOSED22)
        self.assertIn("The case is closed", note)
        self.assertIn("message 2 was handled as no_data; you set acknowledged", note)

    def test_c3_an_extension_corrected_keeps_its_dates_and_sends_nothing_and_the_task_says_what_stands(self):  # FIX141
        sql = "SELECT kind, due_date, status FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') ORDER BY id"
        before = self._rows(_EXT22_RAW + [("run_real",), ("run_real",)], len(_EXT22_RAW) + 1, sql)
        self.assertEqual([r[0] for r in before], ["statutory_response", "extended_response"])
        self.assertEqual((before[0][2], before[1][2]), ("cancelled", "open"))  # the notice closed it; it still is the class
        later = _EXT_CORRECTED22 + [("time", 30), ("run_real",), ("run_real",)]
        after = self._end(later, sql)
        self.assertEqual([r[:2] for r in after], [r[:2] for r in before])  # the same dates: they never move, none is derived
        self.assertEqual(after[0][2], "cancelled")  # the row the notice closed is not read again from the new class
        self.assertEqual(self._end(later, "SELECT kind FROM requests WHERE kind = 'reminder'"), [])  # no letter of any kind
        self.assertEqual(self._end(later, "SELECT reason FROM complaints"), [])
        self.assertIn("the extended response date it opened stays", self._note(_EXT_CORRECTED22))

    def test_c4_a_more_info_request_corrected_keeps_its_pause_and_the_task_says_how_to_end_it(self):
        pause = "SELECT status, paused_from IS NOT NULL FROM deadlines WHERE kind = 'statutory_response' ORDER BY id"
        self.assertEqual(self._end(_MI_CORRECTED22, pause), [("open", 1)])
        self.assertIn("the pause it took stays until its more_info task is answered", self._note(_MI_CORRECTED22))
        ended = _MI_CORRECTED22 + [("more_info_done", 0, "answered_by_human"), ("run_real",)]
        self.assertEqual(self._end(ended, pause), [("open", 0)])  # the way to act works: the pause ends


_EXT22_RAW = list(model.ROUND22_FINDINGS[6]["events"][:6])  # the extension reviewed and applied, two runs
_EXT_CORRECTED22 = model.ROUND22_FINDINGS[6]["events"]
_MI22_CORRECTED = [("run_real",), ("time", 3), ("reply", 0, "more_info", "linked"), ("run_real",),
                   ("reclassify", 0, "acknowledged", "more_info_request"), ("run_real",)]
_MI_CORRECTED22 = _MI22_CORRECTED
_CLOSED22 = [("run_real",), ("time", 3), ("reply", 0, "no_data", "linked"), ("run_real",),
             ("reclassify", 0, "acknowledged", "no_data"), ("run_real",)]
_REFUSED22 = model.ROUND21_FINDINGS[2]["events"]


class Fix117Limits(unittest.TestCase):
    """FIX117: a worker that never returns fails the test with its name, and no worker is left behind."""

    def test_a_job_that_outlasts_its_limit_fails_with_its_name_and_the_pool_is_cleaned_up(self):
        import concurrent.futures
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=helpers.pool_context(),
                                                      initializer=helpers.watch_worker, initargs=(30,))
        try:
            job = pool.submit(helpers.sleeper, 60)
            started = time.monotonic()
            with self.assertRaises(helpers.PoolTimeout) as caught:
                helpers.result_within(job, 2, "the sleeping worker")
            self.assertLess(time.monotonic() - started, 20)
            self.assertIn("the sleeping worker", str(caught.exception))
            self.assertIn("2 s limit", str(caught.exception))
            self.assertIsInstance(caught.exception, AssertionError)  # a test failure, not an error
        finally:
            workers = list(pool._processes.values())
            helpers.shutdown_pool(pool)
        self.assertTrue(workers)
        self.assertFalse(any(process.is_alive() for process in workers), "a stuck worker was left running")

    def test_a_job_that_finishes_in_time_returns_its_result(self):
        import concurrent.futures
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=helpers.pool_context())
        try:
            self.assertEqual(helpers.result_within(pool.submit(helpers.sleeper, 0), 60, "quick"), 0)
        finally:
            helpers.shutdown_pool(pool)

    def test_the_pools_use_spawn_and_every_wait_has_a_limit(self):
        from tests import test_wp27_model
        self.assertEqual(helpers.pool_context().get_start_method(), "spawn")
        self.assertGreaterEqual(test_wp27_model.MODEL_LIMIT, 35 * 60 * 3)
        root = Path(__file__).resolve().parent
        for name in ("test_wp27_model.py", "test_wp27_model_harness.py"):
            source = (root / name).read_text(encoding="utf-8")
            for needle in (".res" + "ult()", "Executor(max_workers=" + "2)", "Executor(max_workers=" + "WORKERS)"):
                self.assertNotIn(needle, source, name)

    def test_the_subprocess_waits_have_limits(self):
        root = Path(__file__).resolve().parent
        for name in ("test_wp01_skeleton.py", "test_wp04_brokers.py", "test_wp22_e2e.py"):
            source = (root / name).read_text(encoding="utf-8")
            self.assertIn("timeout=", source, name)


class _R41Worker:
    """A stand-in for a pool worker process.  ``is_alive()`` returns the values of *alive* one read at a time and
    then keeps the last one; ``kill()`` ends it only when *dies_on_kill*; ``join`` returns at once, as the real one
    does when ``os.waitpid`` lost the race to the pool's manager thread (ECHILD).  Every call is recorded."""

    def __init__(self, alive, dies_on_kill=False):
        self.alive = list(alive)
        self.dies_on_kill = dies_on_kill
        self.calls = []

    def is_alive(self):
        self.calls.append("is_alive")
        value = self.alive[0]
        if len(self.alive) > 1:
            self.alive.pop(0)
        return value

    def terminate(self):
        self.calls.append("terminate")

    def kill(self):
        self.calls.append("kill")
        if self.dies_on_kill:
            self.alive = [False]

    def join(self, timeout=None):
        self.calls.append(("join", timeout))

    def joins(self):
        return [call[1] for call in self.calls if isinstance(call, tuple)]


class _R41Pool:
    def __init__(self, workers):
        self._processes = dict(enumerate(workers))
        self.shutdowns = []

    def shutdown(self, wait=True, *, cancel_futures=False):
        self.shutdowns.append((wait, cancel_futures))


class _R41Clock:
    """``time.monotonic`` and ``time.sleep`` for the helper: sleeping moves the clock, never the test.  Waiting more
    than 10 000 times fails the test (on an assertion) instead of hanging it."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > 10_000:
            raise AssertionError("shutdown_pool kept waiting with no deadline")
        self.now += max(seconds, 0.001)


class Round41ShutdownPool(unittest.TestCase):
    """R41: ``helpers.shutdown_pool`` waits after terminate until every worker reads not alive or a deadline passes,
    then kills what is left and waits again with a deadline.  Fake processes and a fake clock: no real race, no real
    wait.  ``Fix117Limits`` keeps its assertion that no worker is left running.  Each test is RED on 65d2a44 by an
    assertion (said per test)."""

    def _shutdown(self, workers, survivor=False):
        """Run the helper on fake *workers*; return the seconds it waited.  R42: with *survivor* the helper must raise
        ``helpers.PoolSurvivor`` (it is caught here and kept in ``self.raised``); without it, it must not raise."""
        clock = _R41Clock()
        pool = _R41Pool(workers)
        self.raised = None
        with mock.patch.object(time, "monotonic", clock.monotonic), mock.patch.object(time, "sleep", clock.sleep):
            if survivor:
                # (getattr: on b51199f there is no PoolSurvivor, and the test must fail by an assertion, not an error)
                with self.assertRaises(getattr(helpers, "PoolSurvivor", AssertionError)) as caught:
                    helpers.shutdown_pool(pool)
                self.raised = caught.exception
            else:
                helpers.shutdown_pool(pool)
        self.assertEqual(pool.shutdowns, [(False, True)])  # pending jobs cancelled, no wait on them
        return clock.now - 1000.0

    def _joins_have_limits(self, worker):
        self.assertTrue(worker.joins())
        for timeout in worker.joins():
            self.assertIsNotNone(timeout)  # never an endless join
            self.assertLessEqual(timeout, 5 + 1e-6)  # (float sums of the fake clock)

    def test_a_a_worker_that_reads_alive_once_after_join_returned_is_waited_for(self):
        # RED on 65d2a44: the helper returns right after join, and the next is_alive() still reads True
        worker = _R41Worker([True, True, False])
        elapsed = self._shutdown([worker])
        self.assertFalse(worker.is_alive(), "the helper returned while the worker still read alive")
        self.assertNotIn("kill", worker.calls)  # it ended after terminate: nothing to kill
        self.assertEqual(worker.calls.count("terminate"), 1)
        self._joins_have_limits(worker)
        self.assertLessEqual(elapsed, 5)

    def test_b_a_worker_that_ignores_terminate_is_killed(self):
        # RED on 65d2a44: nothing kills it; the helper returns with the worker alive
        worker = _R41Worker([True], dies_on_kill=True)
        elapsed = self._shutdown([worker])
        self.assertIn("kill", worker.calls)
        self.assertLess(worker.calls.index("terminate"), worker.calls.index("kill"))  # terminate first
        self.assertFalse(worker.is_alive())
        self._joins_have_limits(worker)
        self.assertLessEqual(elapsed, 10.2)  # the terminate wait (5 s) and a short kill wait

    def test_c_a_worker_that_never_dies_does_not_hang_the_helper_and_stays_visible(self):
        # RED on 65d2a44: the helper never tries kill (the old helper did not hang either; the new one must not)
        # R42: the helper now raises helpers.PoolSurvivor on such a worker (Round42ShutdownPool); the waits are unchanged
        worker = _R41Worker([True])
        ended = _R41Worker([True, False])  # a second worker that ends after terminate is not killed
        elapsed = self._shutdown([worker, ended], survivor=True)
        self.assertEqual(worker.calls.count("kill"), 1)
        self.assertNotIn("kill", ended.calls)
        self.assertLessEqual(elapsed, 10.2)  # two deadlines of 5 s, never more
        self.assertGreaterEqual(elapsed, 10)  # and it did wait both out
        self._joins_have_limits(worker)
        self.assertTrue(worker.is_alive())


class Round42ShutdownPool(Round41ShutdownPool):
    """R42 (finding D): a worker that survives terminate, kill and both deadlines fails loudly wherever
    ``helpers.shutdown_pool`` is used, without a hang, and the model suite's ``tearDownModule`` lets it through.  The
    R41 tests run again here (inherited) with the same fakes.  Each new test says how it is RED on b51199f."""

    def test_d_a_survivor_raises_pool_survivor_naming_it(self):
        # RED on b51199f: the helper returns quietly; assertRaises(PoolSurvivor) fails
        stuck = _R41Worker([True])
        stuck.pid = 4242  # an invented pid, so the message can name it
        elapsed = self._shutdown([stuck, _R41Worker([False])], survivor=True)
        self.assertIsInstance(self.raised, AssertionError)  # a test failure, not an error
        self.assertIn("1 of 2 pool worker(s) still alive", str(self.raised))
        self.assertIn("4242", str(self.raised))
        self.assertLessEqual(elapsed, 10.2)  # no hang: two deadlines, then the raise

    def test_e_both_of_two_stubborn_workers_are_terminated_killed_and_waited_for(self):
        # Kills a helper that handles only the first worker (mutant R42D1, workers[:1] / left[:1]): the second one
        # is never terminated or killed, still reads alive and the helper raises PoolSurvivor
        first = _R41Worker([True], dies_on_kill=True)
        second = _R41Worker([True], dies_on_kill=True)
        self._shutdown([first, second])  # no survivor: must not raise
        for worker in (first, second):
            self.assertEqual(worker.calls.count("terminate"), 1)
            self.assertEqual(worker.calls.count("kill"), 1)
            self.assertFalse(worker.is_alive())
            self._joins_have_limits(worker)

    def test_f_the_second_of_two_workers_surviving_is_reported(self):
        # RED on b51199f: no raise.  Also kills a helper that checks only the first survivor
        first = _R41Worker([True], dies_on_kill=True)
        second = _R41Worker([True])
        second.pid = 4343
        self._shutdown([first, second], survivor=True)
        self.assertIn("4343", str(self.raised))
        self.assertIn("1 of 2 pool worker(s)", str(self.raised))  # only the second: the first was killed and is dead
        self.assertFalse(first.is_alive())

    def test_g_the_model_teardown_fails_on_a_survivor_and_still_prints_its_timing(self):
        # RED on b51199f: tearDownModule calls the old helper, which returns quietly; nothing is raised
        from tests import test_wp27_model
        clock = _R41Clock()
        pool = _R41Pool([_R41Worker([True])])
        printed = []
        with mock.patch.object(test_wp27_model, "_pool", pool), \
                mock.patch.object(helpers, "watchdog_stop", lambda: None), \
                mock.patch("builtins.print", lambda *a, **k: printed.append(a)), \
                mock.patch.object(time, "monotonic", clock.monotonic), mock.patch.object(time, "sleep", clock.sleep):
            with self.assertRaises(getattr(helpers, "PoolSurvivor", AssertionError)):
                test_wp27_model.tearDownModule()
        self.assertEqual(pool.shutdowns, [(False, True)])
        self.assertTrue(printed)  # the timing line still comes out (try/finally)


class Round42ResumeModel(unittest.TestCase):
    """R42 (finding E): the model tier judges I32 on every real run (no reminder, silence letter or silence pack while a
    more_info task of the request's pause is open), plays the orders of finding A as fixed sequences, and its random tier
    reaches "ID answered, then more information asked".  Each test says how it is RED on b51199f."""

    def _item(self, **change):
        item = {"case": "BR-A", "task": 7, "request": "BR-A-01", "still_open": True, "reminders": [], "erasure": [],
                "packs": []}
        item.update(change)
        return item

    def test_a_check_i32_fires_on_each_output_while_the_task_is_open(self):
        self.assertEqual(model.check_i32([self._item()]), [])
        self.assertEqual(len(model.check_i32([self._item(reminders=["BR-A-02"])])), 1)
        self.assertIn("erasure letter BR-A-03", model.check_i32([self._item(erasure=["BR-A-03"])])[0])
        self.assertIn("silence_access pack", model.check_i32([self._item(packs=["silence_access"])])[0])
        self.assertEqual(len(model.check_i32([self._item(reminders=["r"], erasure=["e"], packs=["silence_erasure"])])), 3)
        # a task the run itself closed (never a person's answer: that comes between runs) is no fault
        self.assertEqual(model.check_i32([self._item(still_open=False, reminders=["BR-A-02"])]), [])

    def test_b_the_fixed_sequences_of_finding_a_are_in_the_tier_and_play_clean(self):
        # RED on b51199f: the first and second sequences end in I32 (the reminder of the request goes out while the
        # more_info task is open), the third the same way once the ID letter has left.  R42e (G1): the fourth and fifth
        # (a web form submitted while the task is open) end in I32 on R42d too: the form's new date ran at once
        names = [name for name, _brokers, _events, _must in model.FIXED_SEQUENCES]
        for name, events, _must in model.R42_SEQUENCES:
            self.assertIn(name, names)
            found = model.play(["pt-people"], events)
            self.assertIsNone(found, f"{name}: {found}")

    @staticmethod
    def _old_rule():
        """b51199f's ``_resume_date``: the sent ID answer of the request is returned first, whatever task is open."""
        from brokerrights import followup
        real = followup._resume_date

        def old_rule(conn, deadline):
            request = conn.execute("SELECT ref FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
            sent = None if request is None else conn.execute(
                "SELECT receipt_date FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND parent_ref = ? "
                "AND state = 'sent' AND receipt_date IS NOT NULL ORDER BY id LIMIT 1",
                (deadline["case_id"], request["ref"])).fetchone()
            if sent is not None:
                return followup._date(sent["receipt_date"])
            return real(conn, deadline)
        return old_rule

    def test_c_i32_fires_on_the_codex_order_when_the_id_answer_is_read_first(self):
        # The invariant bites: with the b51199f rule put back and R42b's guard and repair taken out (the program as it
        # was), the codex order fires I32 and no other invariant first
        from brokerrights import followup
        with mock.patch.object(followup, "_resume_date", self._old_rule()), \
                mock.patch.object(followup, "_info_task_holds", lambda conn, parent, last: False), \
                mock.patch.object(followup, "_repause_early_restarts", lambda conn: 0):
            found = model.play(["pt-people"], model.R42_SEQUENCES[0][1])
        self.assertIsNotNone(found)
        self.assertEqual(found.invariant, "I32", found)

    def test_e_a_home_the_old_rule_keeps_damaging_sends_nothing_while_the_task_is_open(self):
        # R42b: I32 judges a damaged home.  With the b51199f rule left in for the whole sequence, every run restarts
        # the date again while the more_info task is open (the damage of v0.3.1 to v0.4.1, made anew on each run); the
        # guard in silence_verdict and the repair before each run still keep every reminder, erasure letter and silence
        # pack of that request back, so I32 never fires.  RED on R42 (and with the guard taken out): I32, as test_c.
        # Other invariants may judge the restarted date itself, which no v0.4.2 home makes; only I32 is asserted
        from brokerrights import followup
        with mock.patch.object(followup, "_resume_date", self._old_rule()):
            found = model.play(["pt-people"], model.R42_SEQUENCES[0][1])
        self.assertTrue(found is None or found.invariant != "I32", found)

    def test_d_the_random_tier_reaches_id_answered_then_more_information(self):
        # RED on b51199f's model: no seed got an information demand after an answered ID demand on the same case
        reached = []
        for seed in range(1, 400):
            events = model.generate(seed)["events"]
            for i, event in enumerate(events):
                if event[0] != "info_after_id":
                    continue
                demand = min(j for j in range(i) if events[j][0] == "reply" and events[j][2] == "id_request")
                runs = [j for j in range(demand, i) if events[j][0] == "run_real"]
                self.assertGreaterEqual(len(runs), 2, (seed, events))  # the ID answer left and the date restarted
                self.assertEqual(event[1], events[demand][1])  # the same case
                reached.append(seed)
        self.assertGreaterEqual(len(reached), 3, reached)
        for seed in model.LONG_TIER_SEEDS:
            self.assertNotIn(seed, reached)

    def test_f_a_pack_on_the_silence_of_another_letter_is_not_the_tasks(self):
        # R42c (I2 21218, 21241, 22609, 22635): access BR-A-01 sent, the broker answers "moved" and asks for more
        # information on it; the task answers the pause of BR-A-01.  The readdressed letter BR-A-02 has its own date and
        # its own reminder BR-A-03, and the silence_access pack rests on that reminder's window.  RED on R42b: there is no
        # i32_rests_on, and _check_i32 counted every silence_access pack of the case for an access request
        details = [{"request_ref": "BR-A-01", "reminder_ref": "BR-A-03", "reason": "silence_access"}]
        self.assertEqual(model.i32_rests_on("BR-A-01", details, {"BR-A-03": "BR-A-02"}, ["silence_access"]), (False, []))
        # the erasure side (seed 40069): the task answers the pause of the erasure letter BR-A-03; its readdressed
        # letter BR-A-04 went unanswered past its reminder BR-A-05.  The access silence before it rests on BR-A-01
        details = [{"request_ref": "BR-A-01", "reminder_ref": "BR-A-02", "reason": "silence_access"},
                   {"request_ref": "BR-A-03", "reminder_ref": "BR-A-05", "reason": "silence_erasure"}]
        parents = {"BR-A-02": "BR-A-01", "BR-A-05": "BR-A-04"}
        self.assertEqual(model.i32_rests_on("BR-A-03", details, parents, ["silence_erasure"]), (False, []))

    def test_g_each_pack_on_the_silence_of_the_tasks_own_letter_still_counts(self):
        # R42c, finding A kept: the codex order chases the letter whose pause the task answers.  The reminder BR-A-02
        # reminded BR-A-01, so its silence_access pack counts, and the silence_erasure pack after the erasure letter sent
        # on that silence counts too (two packs, two faults); a refusal pack is never a silence pack
        details = [{"request_ref": "BR-A-01", "reminder_ref": "BR-A-02", "reason": "silence_access"}]
        parents = {"BR-A-02": "BR-A-01"}
        self.assertEqual(model.i32_rests_on("BR-A-01", details, parents, ["silence_access", "silence_erasure", "refusal"]),
                         (True, ["silence_access", "silence_erasure"]))
        self.assertEqual(len(model.check_i32([self._item(packs=["silence_access", "silence_erasure"])])), 2)
        # the erasure letter's own pause: the pack on its own reminder's window counts for its task
        details.append({"request_ref": "BR-A-03", "reminder_ref": "BR-A-04", "reason": "silence_erasure"})
        parents["BR-A-04"] = "BR-A-03"
        self.assertEqual(model.i32_rests_on("BR-A-03", details, parents, ["silence_erasure"]), (True, ["silence_erasure"]))
        # a detail without reminder_ref is read on its chain root, as before R42c
        self.assertEqual(model.i32_rests_on("BR-A-01", [{"request_ref": "BR-A-01", "reason": "silence_access"}], {},
                                            ["silence_access"]), (True, ["silence_access"]))

    def test_h_a_task_the_run_itself_opened_is_judged_too(self):
        # R42d (review F7 a).  RED on R42c: there is no i32_judged_tasks; _check_i32 judged only the tasks read before the
        # run, so a run that read the demand, restarted the date (old rule) and sent the reminder was never judged
        before = [{"task": 7, "request": "BR-A-01"}, {"task": 8, "request": "BR-B-01"}]
        after = [{"task": 7, "request": "BR-A-01"}, {"task": 9, "request": "BR-C-01"}]  # 8 closed, 9 opened in the run
        self.assertEqual([item["task"] for item in model.i32_judged_tasks(before, after)], [7, 8, 9])
        self.assertEqual(model.i32_judged_tasks([], after), after)
        self.assertEqual(model.i32_judged_tasks(before, []), before)
        # the task opened in the run with the request's reminder sent in that run: I32 fires
        reminders, _erasure = model.i32_letters("BR-C-01", [("BR-C-02", "reminder", "BR-C-01")], {"BR-C-02": "BR-C-01"},
                                                False)
        self.assertEqual(len(model.check_i32([self._item(task=9, request="BR-C-01", reminders=reminders)])), 1)

    def test_i_a_readdress_of_the_requests_reminder_counts_a_readdressed_letters_own_letters_do_not(self):
        # R42d (review F7 b).  RED on R42c: there is no i32_letters, and _check_i32 watched only reminders and erasure
        # letters, although a readdress of a reminder goes through that reminder's gate (mailer.silence_gate).
        # BR-A-01 is the task's letter; BR-A-02 its readdressed letter ("we moved"), with its own date; BR-A-03 the
        # reminder of BR-A-01, BR-A-05 the reminder of BR-A-02
        parents = {"BR-A-03": "BR-A-01", "BR-A-05": "BR-A-02"}
        new_sent = [("BR-A-03", "reminder", "BR-A-01"),
                    ("BR-A-04", "readdress", "BR-A-03"),   # the reminder of BR-A-01 to a new address: the task's
                    ("BR-A-05", "reminder", "BR-A-02"),    # the readdressed letter's own reminder: not the task's (Q6)
                    ("BR-A-06", "readdress", "BR-A-05"),   # ... and its readdress letter: not the task's either
                    ("BR-A-07", "readdress", "BR-A-01"),   # a readdress of the first letter is no silence letter
                    ("BR-A-08", "erasure_objection", "BR-A-01")]
        self.assertEqual(model.i32_letters("BR-A-01", new_sent, parents, False), (["BR-A-03", "BR-A-04"], []))
        self.assertEqual(model.i32_letters("BR-A-01", new_sent, parents, True), (["BR-A-03", "BR-A-04"], ["BR-A-08"]))
        # a task of the first letter never fires on the readdressed letter's own silence: its reminder, the readdress of
        # that reminder and a pack on its window are all left out
        details = [{"request_ref": "BR-A-01", "reminder_ref": "BR-A-05", "reason": "silence_access"}]
        on_silence, packs = model.i32_rests_on("BR-A-01", details, parents, ["silence_access"])
        own = [letter for letter in new_sent if letter[0] in ("BR-A-05", "BR-A-06", "BR-A-07")]
        reminders, erasure = model.i32_letters("BR-A-01", own, parents, on_silence)
        self.assertEqual(model.check_i32([self._item(reminders=reminders, erasure=erasure, packs=packs)]), [])


class Round44Model(unittest.TestCase):
    """R44 (the owner's ruling): the model's person confirms (or corrects) a changed date (``confirm_date``, and
    ``confirm_all`` in the drain); I33 judges every real run (no silence letter or pack made or sent while the
    confirmation is missing); I11 allows the wait for the person only while a confirm_date task or H025 shows it.
    Each test that is RED on 41fd323 says how (there is no I33, no confirm_date event and no confirm_date task)."""

    def test_a_check_i33_fires_on_each_silence_output_while_the_confirmation_is_missing(self):
        item = {"ref": "BR-A-02", "what": "reminder", "changed": True, "confirmed": False}
        self.assertEqual(len(model.check_i33([item])), 1)
        self.assertIn("reminder BR-A-02", model.check_i33([item])[0])
        self.assertEqual(model.check_i33([dict(item, confirmed=True)]), [])  # the person confirmed this history
        self.assertEqual(model.check_i33([dict(item, changed=False)]), [])  # ordinary silence stays automatic
        both = [item, dict(item, ref="BR-A-03", what="erasure letter"), dict(item, ref="silence_access", what="pack")]
        self.assertEqual(len(model.check_i33(both)), 3)

    def test_b_the_model_reads_the_trigger_from_the_history(self):
        plain = [(1, "statutory_response", 1, "2027-03-05", "2027-04-05", "", 0)]
        self.assertFalse(model.i33_history_changed(plain, [], False))
        self.assertTrue(model.i33_history_changed(plain, ["r2"], False))  # an ID answer letter: a demand came
        self.assertTrue(model.i33_history_changed(plain, [], True))  # resubmitted by form
        paused = [(1, "statutory_response", 1, "2027-03-05", "2027-04-09", "", 4)]
        self.assertTrue(model.i33_history_changed(paused, [], False))  # a pause that has ended
        now = [(1, "statutory_response", 1, "2027-03-05", "2027-04-05", "2027-04-02", 0)]
        self.assertTrue(model.i33_history_changed(now, [], False))  # a pause now
        form = plain + [(2, "statutory_response", 1, "2027-04-07", "2027-05-07", "", 0)]
        self.assertTrue(model.i33_history_changed(form, [], False))  # a second statutory row of one request
        extended = plain + [(2, "extended_response", 1, "2027-03-05", "2027-06-07", "", 0)]
        self.assertFalse(model.i33_history_changed(extended, [], False))  # an extension alone changes nothing

    def test_c_check_i11_allows_the_wait_only_while_it_is_shown(self):
        case = {"ref": "BR-A", "stage": "access_sent", "paused": False, "pending": True, "open_task": False,
                "has_pack": False, "awaits_confirmation": True, "confirmation_shown": False}
        found = model.check_i11([case])
        self.assertEqual(len(found), 1)  # a held letter is no outcome while nobody is asked
        self.assertIn("H025", found[0])
        self.assertEqual(model.check_i11([dict(case, confirmation_shown=True)]), [])
        self.assertEqual(model.check_i11([dict(case, awaits_confirmation=False)]), [])  # the old rule
        self.assertEqual(model.check_i11([dict(case, paused=True)]), [])  # a paused case waits for the person

    def test_d_the_fixed_sequences_are_in_the_tier_and_play_clean(self):
        names = [name for name, _brokers, _events, _must in model.FIXED_SEQUENCES]
        for name, events, _must in model.R44_SEQUENCES:
            self.assertIn(name, names)
            found = model.play(["pt-people"], events)
            self.assertIsNone(found, f"{name}: {found}")

    def test_e_i33_fires_when_the_gate_is_taken_out(self):
        # The invariant bites: with the gate's one predicate answering "nothing waits" (the program as it was on
        # 41fd323, but still asking the person), the sequence that never confirms makes a reminder on a changed date
        with mock.patch.object(followup, "awaiting_confirmation", lambda *args, **kwargs: []):
            found = model.play(["pt-people"], model.R44_SEQUENCES[0][1])
        self.assertIsNotNone(found)
        self.assertEqual(found.invariant, "I33", found)

    def test_f_the_drain_lets_the_person_confirm_before_the_last_run(self):
        self.assertIn(("confirm_all",), model.DRAIN)
        rounds = [model.DRAIN[i:i + 4] for i in range(1, len(model.DRAIN), 4)]
        self.assertEqual(len(rounds), 6)
        for chunk in rounds:
            self.assertEqual(chunk, [("time", 35), ("dead_done",), ("confirm_all",), ("run_real",)])


# ---------------------------------------------------------------------------
# FIX140 (round 23, model first): the hold rules, the generator's corrections, the sweep cells, the long-tier driver
# ---------------------------------------------------------------------------

from tests import model_round23 as r23  # noqa: E402

_RR = ("run_real",)
_PENDING = r23.UNSENT
_REAL_NOTE = ("message 2 was handled as data_provided; you set extension. Nothing is applied a second time. "
              "To close this task: tasks done --outcome extension, or tasks dismiss --reason TEXT.")


class Round23HoldChecks(unittest.TestCase):
    """The hold rules as pure functions: each one bites on the fault it is named for and is quiet on a clean case."""

    def test_h1_a_letter_row_the_product_made_after_the_hold_or_left_pending_at_the_correction(self):
        rows = [(1, "access", "sent", None, 0), (3, "reminder", "planned", None, 0)]
        self.assertEqual(r23.check_h1({1}, rows, False, _PENDING), ["a new reminder letter row 3 after the hold"])
        self.assertEqual(r23.check_h1({1, 3}, rows, False, _PENDING), [])
        self.assertEqual(r23.check_h1({1, 3}, rows, True, _PENDING), ["the reminder letter 3 is still planned after the correction"])
        for state in ("drafted",):
            self.assertEqual(len(r23.check_h1({1, 3}, [(3, "reminder", state, None, 0)], True, _PENDING)), 1)
        retry = [(4, "access", "failed", "tempfail 451", 1)]
        self.assertEqual(len(r23.check_h1({4}, retry, True, _PENDING)), 1)  # a tempfail retry still waits
        for left_alone in (("sending", None, 0), ("send_unknown", None, 0), ("sent", None, 0), ("failed", "tempfail 451", 3),
                           ("failed", "bounced", 0)):
            self.assertEqual(r23.check_h1({5}, [(5, "access", *left_alone)], True, _PENDING), [], left_alone)

    def test_h1_a_complaint_row_made_after_the_hold(self):
        self.assertEqual(r23.check_h1_packs({1}, {1, 2}), ["a new complaint row 2 after the hold"])
        self.assertEqual(r23.check_h1_packs({1, 2}, {1, 2}), [])

    def test_h2_dates_keep_missed_stays_missed_and_no_row_is_derived(self):
        held = {1: ("2027-04-01", "open", False), 2: ("2027-05-01", "missed", False), 3: ("2027-06-01", "open", True)}
        self.assertEqual(r23.check_h2(held, dict(held)), [])
        moved = {**held, 1: ("2027-05-20", "open", False)}
        self.assertEqual(len(r23.check_h2(held, moved)), 1)
        self.assertIn("moved", r23.check_h2(held, moved)[0])
        revived = {**held, 2: ("2027-05-01", "open", False)}
        self.assertIn("was missed", r23.check_h2(held, revived)[0])
        self.assertEqual(r23.check_h2(held, {**held, 3: ("2027-07-01", "open", True)}), [])  # a paused row shifts
        self.assertIn("a new response row 9", r23.check_h2(held, {**held, 9: ("2027-08-01", "open", False)})[0])
        gone = {k: v for k, v in held.items() if k != 1}
        self.assertIn("gone", r23.check_h2(held, gone)[0])

    def test_h3_exactly_one_open_hold_task_whose_note_names_the_class_now_and_whose_commands_work(self):
        table = r23.command_table()
        task = lambda i, status="open", note=_REAL_NOTE: {"id": i, "status": status, "note": note}
        problems, ids = r23.check_h3(set(), [task(1)], set(), "extension", table)
        self.assertEqual((problems, ids), ([], {1}))
        # a second correction rewrites the same task: still one, and the note names the latest class
        self.assertEqual(r23.check_h3({1}, [task(1, note=_REAL_NOTE.replace("extension", "refused"))], {1}, "refused",
                                      table)[0], [])
        stale, _ids = r23.check_h3({1}, [task(1)], {1}, "refused", table)
        self.assertTrue(any("does not name the class now (refused)" in p for p in stale))
        self.assertTrue(any("--outcome extension, which sets the class back from refused" in p for p in stale))
        two, _ids = r23.check_h3({1}, [task(1), task(2)], {1}, "extension", table)
        self.assertEqual(two, ["2 open hold tasks for the case (want exactly one)"])
        none, _ids = r23.check_h3(set(), [task(1, "done")], set(), "extension", table)
        self.assertEqual(none, ["0 open hold tasks for the case (want exactly one)"])
        self.assertTrue(r23.check_h3(set(), [task(1, note="")], set(), "extension", table)[0])
        # a task that already existed before the correction and is not a hold task of the case is not counted
        self.assertEqual(r23.check_h3({7}, [task(7), task(8)], set(), "extension", table)[0], [])

    def test_the_commands_a_note_names_must_exist_and_parse(self):
        table = r23.command_table()
        self.assertEqual(r23.note_command_problems(_REAL_NOTE, table), [])
        self.assertEqual(r23.note_command_problems("run `tasks show 4` or `cases show` to see it", table), [])
        for bad, word in (("To close this task: tasks finish --outcome extension.", "no sub-command"),
                          ("use `cases reopen` to start it again", "no sub-command"),
                          ("run `tasks done --outcome extension --force`", "no option --force"),
                          ("run `frobnicate now`", "not a command")):
            found = r23.note_command_problems(bad, table)
            self.assertEqual(len(found), 1, (bad, found))
            self.assertIn(word, found[0])
        self.assertEqual(r23.note_command_problems("or the case, as it was before", table), [])  # prose is not a command

    def test_h4_and_h5_the_hold_flag_is_what_a_closed_task_leaves_behind(self):
        self.assertEqual(len(r23.check_h4(True, 0, False)), 1)
        self.assertEqual(r23.check_h4(True, 1, False), [])
        self.assertEqual(r23.check_h4(True, 0, True), [])
        self.assertEqual(r23.check_h4(False, 0, False), [])  # unheld cases are not judged here, and not excused
        self.assertEqual(len(r23.check_h5(False, True)), 1)
        self.assertEqual(r23.check_h5(True, True), [])
        self.assertEqual(r23.check_h5(False, False), [])

    def test_the_product_hold_flag_is_cases_held_at_and_false_on_a_schema_without_it(self):
        import sqlite3
        plain = sqlite3.connect(":memory:")
        plain.execute("CREATE TABLE cases (id INTEGER PRIMARY KEY, ref TEXT)")
        plain.execute("INSERT INTO cases (id, ref) VALUES (1, 'BR-X')")
        self.assertFalse(r23.product_hold_flag(plain, 1))
        flagged = sqlite3.connect(":memory:")
        flagged.execute("CREATE TABLE cases (id INTEGER PRIMARY KEY, ref TEXT, held_at TEXT)")
        flagged.execute("INSERT INTO cases (id, ref, held_at) VALUES (1, 'BR-X', NULL), (2, 'BR-Y', '2027-04-10T12:00:00Z')")
        self.assertEqual([r23.product_hold_flag(flagged, 1), r23.product_hold_flag(flagged, 2)], [False, True])

    def test_the_fixed_data_is_what_the_long_run_log_says(self):
        names = [item["name"] for item in r23.ROUND23_SEEDS + r23.ROUND23_HOLD]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual([item["seed"] for item in r23.ROUND23_SEEDS if item["invariant"] == "I11"],
                         [20072, 20613, 20691, 21719, 21818, 22448, 22507, 22591])
        self.assertEqual({item["flip"] for item in r23.ROUND23_SEEDS},
                         {r23.FLIP_LETTERS, r23.FLIP_SILENT})
        self.assertEqual({item["draft"] for item in r23.ROUND23_SEEDS if item["seed"] in (20072, 20827, 21305, 22528)}, {True})
        for item in r23.ROUND23_SEEDS:  # every fixed seed carries literal brokers, events and draft: nothing is recomputed
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["seed"], seq["draft"], len(seq["events"])), (item["seed"], item["draft"], len(item["events"])))
            self.assertTrue(all(isinstance(e, tuple) for e in seq["events"]))
            self.assertNotIn("hold", seq)  # the old faults are judged as the long run judged them


class Round23Runner(unittest.TestCase):
    """The runner of round 23: what is a correction, what is excused, and that the hold is opt-in."""

    def test_the_model_decides_what_is_held_and_what_it_excuses(self):
        def work(runner):
            hold = dict(brokers=["pt-people"], hold=True, only=r23.HOLD_INVARIANTS, name="probe", invariant="H?")
            # 1. a late review of a reply that still waits is NOT a correction: nothing is held
            waiting = dict(hold, events=[list(_RR), ["time", 6], ["reply", 0, "refused", "linked"], list(_RR),
                                         ["review", 0, "refused"], list(_RR)])
            self.assertIsNone(runner.execute(r23.seed_sequence(waiting), 1))
            self.assertEqual((runner.held, runner.applied.get("review")), ({}, 1))
            # 2. a correction of a handled reply holds the case and excuses it while its task is open; closing the task
            #    ends the excuse, and with no product flag that is H4
            closed = dict(hold, events=[list(_RR), ["time", 3], ["reply", 0, "other", "linked"], list(_RR),
                                        ["reclassify", 0, "acknowledged", "auto_reply"], list(_RR),
                                        ["review", 0, "acknowledged"], ["time", 60], list(_RR)])
            seen = []

            def probe(r, step, event):
                conn = r._conn()
                try:
                    seen.append((step, event[0], bool(r.held) and set(r.held) <= r._excused(conn)))
                finally:
                    conn.close()
            real = r23.product_hold_flag
            r23.product_hold_flag = lambda conn, case_id: False  # a product with no hold flag (the schema of 8c759de)
            try:
                found = runner.execute(r23.seed_sequence(closed), 1, probe)
            finally:
                r23.product_hold_flag = real
            self.assertEqual((found.invariant, found.step), ("H4", 6))
            # FIX141: the product holds the case with cases.held_at, so closing its task is not H4 any more
            self.assertIsNone(runner.execute(r23.seed_sequence(closed), 1))
            self.assertEqual([s for s in seen if s[0] in (3, 4, 5)], [(3, "run_real", False), (4, "reclassify", True),
                                                                       (5, "run_real", True)])
            self.assertEqual(seen[-1], (6, "review", False))
            # 3. the product's hold flag, when it is there, is accepted in place of the task (H4 does not fire) ...
            real = r23.product_hold_flag
            r23.product_hold_flag = lambda conn, case_id: True
            try:
                again = runner.execute(r23.seed_sequence(closed), 1)
                self.assertTrue(again is None or again.invariant != "H4", again)
                # ... and on a case the model does not hold it is H5
                plain = dict(hold, events=[list(_RR)])
                self.assertEqual(runner.execute(r23.seed_sequence(plain), 1).invariant, "H5")
            finally:
                r23.product_hold_flag = real
            # 4. without ``hold`` the runner is the old one: a correction holds nothing and no H rule is asked
            off = dict(closed, hold=False)
            off.pop("only")
            seq = r23.seed_sequence(dict(off, hold=False))
            found = runner.execute(seq, 1)
            self.assertEqual(runner.held, {})
            self.assertTrue(found is None or not found.invariant.startswith("H"), found)
        r23.with_runner23(work)

    def test_no_hold_sequence_ends_in_a_violation_after_the_hold_of_fix141(self):
        def work(runner):
            return [r23.judge_seed23(runner, item) for item in r23.ROUND23_HOLD]
        verdicts = r23.with_runner23(work)
        self.assertEqual([v["name"] for v in verdicts], [i["name"] for i in r23.ROUND23_HOLD])
        self.assertEqual([(v["name"], v["got"], v["detail"][:200]) for v in verdicts if v["got"] is not None], [])
        self.assertFalse(any(v["fires"] for v in verdicts))


class Round23Generator(unittest.TestCase):
    def test_generate23_keeps_the_base_stream_and_splices_corrections_after_a_run(self):
        self.assertEqual(r23.generate23(23007), r23.generate23(23007))
        corrected = 0
        for seed in range(23001, 23121):
            base, seq = model.generate(seed, 12, True, True, True, True, True), r23.generate23(seed, 12)
            self.assertTrue(seq["hold"])
            it = iter(seq["events"])
            self.assertTrue(all(any(e == f for f in it) for e in base["events"]), f"seed {seed}: the base events are kept in order")
            events = seq["events"]
            for i, event in enumerate(events):
                if event[0] in ("reclassify", "reclass_back"):
                    corrected += 1
                    self.assertEqual(events[i - 1], _RR, "a correction comes right after a run")
                    self.assertEqual(events[i + 1][0], "time", "time runs forward after each change")
                    self.assertEqual(events[i + 2], _RR, "and a run follows it")
        self.assertGreater(corrected, 20)

    def test_the_random_tier_reaches_a_correction_two_corrections_and_away_and_back_in_two_percent(self):
        seqs = [r23.generate23(seed, 12) for seed in range(23001, 23401)]
        reach = r23.paths23_reach(seqs)
        self.assertEqual(model.reach_failures(reach, len(seqs), keys=r23.KEY_PATHS23), [], reach)
        self.assertEqual(set(r23.KEY_PATHS23), set(reach))


class Round23Cells(unittest.TestCase):
    def test_the_sweep_has_change_twice_and_away_and_back_cells_with_time_forward_after_each_change(self):
        from brokerrights import classify
        once = twice = back = 0
        for cell in r23.round23_cells(classify.CLASSES, model.round19_kinds()):
            events, chain = cell["events"], cell["chain"]
            changes = [i for i, e in enumerate(events) if i >= len(events) - 3 * len(chain) and e[0] in ("reclassify", "review")]
            self.assertEqual(len(changes), len(chain), cell["name"])
            for i in changes:  # time forward and a run after EACH change, not only at the end
                self.assertEqual(events[i + 1:i + 3], [("time", r23.FORWARD23), _RR], cell["name"])
            self.assertEqual(cell["twin_events"][-2 * len(chain):], [("time", r23.FORWARD23), _RR] * len(chain))
            once += len(chain) == 1
            twice += len(chain) == 2 and chain[-1] != cell["cls"]
            back += len(chain) == 2 and chain[-1] == cell["cls"]
        self.assertTrue(once and twice and back, (once, twice, back))

    def test_a_held_cell_is_judged_by_the_hold_rules_a_refused_change_is_vacuous(self):
        from brokerrights import classify
        cell = next(c for c in r23.round23_cells(classify.CLASSES, model.round19_kinds())
                    if c["name"] == "acknowledged on access changed to auto_reply, in_time, classify_set")

        def work(runner):
            held = r23.judge_cell23(runner, cell)
            refused = dict(cell, events=[("reclassify", 0, "extension", "refused") if e[0] == "reclassify" else e
                                         for e in cell["events"]])  # no reply of that class: the change is refused
            return held, r23.judge_cell23(runner, refused)
        held, refused = r23.with_runner23(work)
        self.assertTrue(held["held"] and not held["fires"], held)  # flipped in FIX141: held, and no hold rule fires
        self.assertEqual(held["detail"], "")
        self.assertTrue(refused["vacuous"] and not refused["fires"] and not refused["held"], refused)


class LongTierDriver(unittest.TestCase):
    """FIX140: the long run fails on a bad exit code, a missing clone or test file, a batch that did not run, and prints LONG DONE
    only when every batch ran; each failure mode, with a fake batch command and temporary folders."""

    GOOD = "model_invariants: 200 sequences from seed 1, 3000 steps, 5 events skipped\nviolations: none\n"

    def setUp(self):
        from tools import long_tier
        self.tool = long_tier
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clone = Path(self._tmp.name) / "clone"
        (self.clone / "tests").mkdir(parents=True)
        (self.clone / "tests" / "model_invariants.py").write_text("# the model\n", encoding="utf-8")

    def _run(self, run_batch, batches=3):
        lines = []
        report = self.tool.run_batches(self.clone, batches, 200, 20001, run_batch=run_batch, log=lines.append)
        return report, "\n".join(lines) + "\n" + self.tool.verdict_line(report)

    def test_a_clean_run_prints_long_done_and_its_log_checks_clean(self):
        report, text = self._run(lambda command, cwd: (0, self.GOOD))
        self.assertEqual((report["ok"], report["ran"]), (True, 3))
        self.assertIn("LONG DONE: 3 of 3 batches", text)
        self.assertEqual(self.tool.check_log(text, 3, 200), [])

    def test_a_missing_clone_fails_before_any_batch(self):
        self.clone = Path(self._tmp.name) / "gone"
        report, text = self._run(lambda command, cwd: self.fail("a batch ran without a clone"))
        self.assertEqual((report["ok"], report["ran"]), (False, 0))
        self.assertIn("does not exist", text)
        self.assertNotIn("LONG DONE", text)

    def test_a_missing_test_file_fails(self):
        (self.clone / "tests" / "model_invariants.py").unlink()
        report, text = self._run(lambda command, cwd: self.fail("a batch ran without the test file"))
        self.assertEqual((report["ok"], report["ran"]), (False, 0))
        self.assertIn("is missing", text)
        self.assertNotIn("LONG DONE", text)

    def test_a_clone_that_disappears_between_batches_stops_the_run(self):
        calls = []

        def run_batch(command, cwd):
            calls.append(command)
            (self.clone / "tests" / "model_invariants.py").unlink()  # the temporary clone is cleaned away under the run
            return 0, self.GOOD
        report, text = self._run(run_batch)
        self.assertEqual((report["ok"], report["ran"], len(calls)), (False, 1, 1))
        self.assertIn("before batch 1", text)
        self.assertIn("1 of 3 batches ran", text)
        self.assertNotIn("LONG DONE", text)

    def test_a_batch_with_a_non_zero_exit_code_fails_the_run(self):
        report, text = self._run(lambda command, cwd: (1 if "20201" in command else 0, self.GOOD))
        self.assertFalse(report["ok"])
        self.assertIn("batch 1: exit code 1", text)
        self.assertNotIn("LONG DONE", text)

    def test_violations_fail_a_batch_even_when_the_exit_code_is_zero_and_coverage_checks_are_named(self):
        output = "model_invariants: 200 sequences from seed 1, 3000 steps, 5 events skipped\nviolations: I11 x1, R3 x1\n"
        report, text = self._run(lambda command, cwd: (0, output), batches=1)
        self.assertFalse(report["ok"])
        self.assertIn("violations: I11 x1, R3 x1", text)
        self.assertIn("R3 are the model's own coverage checks", text)
        self.assertNotIn("LONG DONE", text)

    def test_a_batch_without_its_summary_lines_or_with_the_wrong_count_fails(self):
        for output, word in (("nothing useful\n", "no 'N sequences"), ("model_invariants: 200 sequences from seed 1, x\n", "no 'violations:'"),
                             (self.GOOD.replace("200 sequences", "199 sequences"), "199 sequences ran, 200")):
            report, text = self._run(lambda command, cwd, output=output: (0, output), batches=1)
            self.assertFalse(report["ok"], output)
            self.assertIn(word, text)

    def test_the_batches_run_without_report_and_without_a_shell(self):
        commands = []
        self._run(lambda command, cwd: (commands.append(command), (0, self.GOOD))[1], batches=2)
        self.assertEqual([c[-1] for c in commands], ["20001", "20201"])
        for command in commands:
            self.assertIsInstance(command, list)
            self.assertNotIn("--report", command)
        code, output = self.tool.default_run([__import__("sys").executable, "-c", "import sys; print('out'); sys.exit(3)"], self.clone)
        self.assertEqual((code, output.strip()), (3, "out"))  # the child's own exit code, no pipe in between
        self.assertEqual(self.tool.default_run([__import__("sys").executable, "-c", "import time; time.sleep(30)"], self.clone,
                                               limit=1)[0], 124)

    def test_a_log_that_says_long_done_without_every_batch_is_a_failure(self):
        # the shape of the 8c759de log: violations, rc 0, and LONG DONE all the same; and only 2 of 3 batches
        log = ("=== batch 0 base-seed 20001\n" + self.GOOD.replace("none", "I11 x1, R3 x1") + "batch 0 rc=0\n"
               "=== batch 1 base-seed 20201\n" + self.GOOD + "batch 1 rc=0\nLONG DONE\n")
        problems = self.tool.check_log(log, 3, 200)
        self.assertTrue(any("LONG DONE is printed, but not every batch ran and passed" in p for p in problems), problems)
        self.assertTrue(any("2 batch result lines, 3 batches asked for" in p for p in problems), problems)
        self.assertTrue(any("violations: I11 x1, R3 x1" in p for p in problems), problems)
        nonzero = "=== batch 0 base-seed 20001\n" + self.GOOD + "batch 0 rc=2\nLONG DONE\n"
        self.assertTrue(any("batch 0 rc=2" in p for p in self.tool.check_log(nonzero, 1, 200)))
        silent = "=== batch 0 base-seed 20001\n" + self.GOOD + "batch 0 rc=0\n"
        self.assertEqual(self.tool.check_log(silent, 1, 200), ["every batch passed, but there is no LONG DONE line"])


# ---------------------------------------------------------------------------
# FIX146 (round 24, model first): the rules H6 to H10 of a held case, and what the runner does with them
# ---------------------------------------------------------------------------

class Round24HoldChecks(unittest.TestCase):
    """The round-24 rules as pure functions: each one bites on the fault it is named for and is quiet on a clean case."""

    def test_h6_a_held_case_has_no_letter_waiting_except_the_persons_own(self):
        waiting = [(3, "erasure_objection", "drafted", None, 0), (4, "reminder", "planned", None, 0)]
        self.assertEqual(r23.check_h6(set(), waiting, _PENDING),
                         ["the erasure_objection letter 3 waits to be sent (drafted) on a held case",
                          "the reminder letter 4 waits to be sent (planned) on a held case"])
        self.assertEqual(r23.check_h6({3, 4}, waiting, _PENDING), [])  # the person's own letters wait for their run
        self.assertEqual(len(r23.check_h6({3}, waiting, _PENDING)), 1)
        retry = [(5, "access", "failed", "tempfail 451", 1)]
        self.assertEqual(len(r23.check_h6(set(), retry, _PENDING)), 1)  # a tempfail retry still waits
        for quiet in (("sent", None, 0), ("cancelled", "held: x", 0), ("send_unknown", None, 0), ("sending", None, 0),
                      ("failed", "tempfail 451", 3), ("failed", "bounced", 0)):
            self.assertEqual(r23.check_h6(set(), [(6, "access", *quiet)], _PENDING), [], quiet)

    def test_h7_the_note_says_only_what_is_true(self):
        facts = {"live": {"access"}, "open_tasks": set(), "extended_rows": 0, "closed": False}
        for claim, need, _true in r23.NOTE_CLAIMS24:
            problems = r23.check_h7(f"Case X is on hold. What the earlier handling left: {claim}.", facts, {})
            self.assertEqual(len(problems), 1, claim)
            self.assertIn(need, problems[0])
        true = {"live": {"erasure_objection", "id_wall_reply"}, "open_tasks": {"more_info"}, "extended_rows": 1, "closed": True}
        for claim, _need, _true in r23.NOTE_CLAIMS24:
            self.assertEqual(r23.check_h7(f"left: {claim}.", true, {}), [], claim)
        self.assertEqual(r23.check_h7("Case X is on hold. The erasure letter was cancelled.", facts, {}), [])  # no claim, no lie
        cancelled = "Letters not yet sent were cancelled: BR-A-02, BR-A-03. Response dates keep their dates."
        self.assertEqual(r23.check_h7(cancelled, facts, {"BR-A-02": "cancelled", "BR-A-03": "cancelled"}), [])
        problems = r23.check_h7(cancelled, facts, {"BR-A-02": "cancelled", "BR-A-03": "drafted"})
        self.assertEqual(len(problems), 1)
        self.assertIn("BR-A-03", problems[0])
        self.assertIn("drafted", problems[0])

    def test_h8_a_paused_date_of_a_held_case_can_be_restarted(self):
        self.assertEqual(len(r23.check_h8(1, False, False)), 1)
        self.assertEqual(r23.check_h8(1, True, False), [])   # a waiting id_wall letter
        self.assertEqual(r23.check_h8(1, False, True), [])   # an open more_info task
        self.assertEqual(r23.check_h8(0, False, False), [])  # nothing is paused

    def test_h9_the_stage_of_a_held_case_has_its_letter_with_no_excuse_for_the_hold(self):
        case = {"ref": "BR-A", "stage": "erasure_queued", "erasure_states": ["cancelled"], "open_draft": False}
        self.assertEqual(r23.check_h9(case), ["case BR-A: stage erasure_queued, but no erasure letter is planned or sent"])
        for state in ("planned", "drafted", "sending", "send_unknown", "sent"):
            self.assertEqual(r23.check_h9(dict(case, erasure_states=["cancelled", state])), [], state)
        self.assertEqual(r23.check_h9(dict(case, open_draft=True)), [])
        self.assertEqual(r23.check_h9(dict(case, stage="access_sent")), [])

    def test_h10_a_rescan_row_past_its_date_is_open_only_while_it_is_not_due_or_its_broker_is_out_of_scope(self):
        row = (2, "2028-03-07", "open", True)
        self.assertEqual(len(r23.check_h10([row], "2028-11-06")), 1)
        self.assertIn("still open on 2028-11-06, past 2028-03-07", r23.check_h10([row], "2028-11-06")[0])
        self.assertEqual(len(r23.check_h10([row], "2028-03-07")), 1)  # the day it is due is already late after a run
        self.assertEqual(r23.check_h10([row], "2028-03-06"), [])
        self.assertEqual(r23.check_h10([(2, "2028-03-07", "met", True)], "2028-11-06"), [])
        self.assertEqual(r23.check_h10([(2, "2028-03-07", "cancelled", True)], "2028-11-06"), [])
        self.assertEqual(r23.check_h10([(2, "2028-03-07", "open", False)], "2028-11-06"), [])  # waits until the broker is back


    def test_h3_a_task_the_product_opens_beside_the_hold_task_is_not_a_second_hold_task(self):
        table = r23.command_table()
        hold = {"id": 5, "status": "open", "note": "Case X is on hold: you set acknowledged. To close: tasks done 5 --outcome acknowledged.",
                "hold": True}
        beside = {"id": 4, "status": "open", "note": "answer the broker by hand", "hold": False}  # the more_info task of F1
        problems, ids = r23.check_h3({1}, [beside, hold], set(), "acknowledged", table)
        self.assertEqual((problems, ids), ([], {5}))
        plain = [dict(beside, hold=True), hold]  # two marked hold tasks (or a unit test's plain dicts) are still two
        self.assertIn("2 open hold tasks", r23.check_h3({1}, plain, set(), "acknowledged", table)[0][0])
        self.assertIn("2 open hold tasks", r23.check_h3({1}, [{k: v for k, v in t.items() if k != "hold"} for t in plain],
                                                        set(), "acknowledged", table)[0][0])

    def test_f5_h2_accepts_a_later_record_date_after_a_new_more_info_reply_and_nothing_else(self):
        held = {1: ("2027-04-01", "open", False), 2: ("2027-04-01", "missed", False)}
        moved = {**held, 1: ("2027-04-12", "open", False)}
        self.assertEqual(len(r23.check_h2(held, moved)), 1)  # without a new more_info reply a moved date is still found
        implied = {1: "2027-04-12"}  # the date the clock gives for the pause of the new reply
        self.assertEqual(r23.check_h2(held, moved, implied), [])  # F5: the pause of the new reply moved it later, to that date
        earlier = {**held, 1: ("2027-03-20", "open", False)}
        self.assertIn("moved", r23.check_h2(held, earlier, implied)[0])  # a move to an EARLIER date is never accepted
        revived = {**moved, 2: ("2027-04-01", "open", False)}
        self.assertEqual(len(r23.check_h2(held, revived, implied)), 1)  # a missed row stays missed
        self.assertIn("was missed", r23.check_h2(held, revived, implied)[0])
        self.assertIn("a new response row 9", r23.check_h2(held, {**moved, 9: ("2027-08-01", "open", False)}, implied)[0])
        gone = {k: v for k, v in moved.items() if k != 1}
        self.assertIn("gone", r23.check_h2(held, gone, implied)[0])


class Round24Runner(unittest.TestCase):
    """What the runner does with the round-24 rules: opt-in, one sequence one rule, and the data are the brief's."""

    def test_f5_a_new_more_info_reply_on_a_held_case_moves_its_record_date_and_h2_accepts_exactly_that(self):
        item = r23.ROUND24_F5[0]
        self.assertEqual((item["invariant"], item["only"], item["hold"], item["hold24"]), ("H2", ("H2",), True, True))
        self.assertNotIn(item, r23.ROUND24_ALL)  # the counts of the fixed tier stay
        dates = []

        def probe(runner, step, event):
            if event[0] in ("time", "more_info_done"):
                conn = runner._conn()
                try:
                    dates.append(str(conn.execute("SELECT due_date FROM deadlines WHERE id = 1").fetchone()[0])[:10])
                finally:
                    conn.close()
        found = r23.play_held(["pt-people"], [tuple(e) for e in item["events"]], probe, only=("H2",))
        self.assertIsNone(found, found)
        self.assertEqual((dates[0], dates[-1]), ("2027-04-01", "2027-04-12"))  # the record date moved, as in v0.3.1
        # the same sequence read with the old rule (no allowance for a new more_info reply) is the review's H2 finding
        original = r23.check_h2
        r23.check_h2 = lambda held, now, new_more_info=False: original(held, now)
        try:
            old = r23.play_held(["pt-people"], [tuple(e) for e in item["events"]], None, only=("H2",))
        finally:
            r23.check_h2 = original
        self.assertEqual(None if old is None else old.invariant, "H2")

    def test_the_rules_are_opt_in_and_a_sequence_is_stopped_by_the_rule_it_is_judged_by(self):
        item = next(i for i in r23.ROUND24_HOLD if i["invariant"] == "H6")
        self.assertTrue(item["hold24"] and item["hold"])
        self.assertTrue(r23.seed_sequence(item)["hold24"])
        self.assertNotIn("hold24", r23.seed_sequence(dict(item, hold24=False)))
        self.assertNotIn("hold24", r23.seed_sequence(r23.ROUND23_HOLD[0]))
        self.assertEqual(set(r23.HOLD24_INVARIANTS), {"H6", "H7", "H8", "H9", "H10"})
        self.assertFalse(set(r23.HOLD24_INVARIANTS) & set(r23.HOLD_INVARIANTS))

        def work(runner):
            off = r23.judge_seed23(runner, dict(item, hold24=False, only=r23.HOLD_INVARIANTS, invariant="H2"))
            both = {rule: r23.judge_seed23(runner, dict(item, only=(rule,), invariant=rule)) for rule in ("H2", "H6")}
            return off, both
        off, both = r23.with_runner23(work)
        self.assertNotEqual(off["got"], "H6", "without hold24 the round-24 rules are not asked")
        self.assertIsNone(both["H6"]["got"])  # FIX147 (was FLIP-IN-FIX147): F3 no longer re-drafts the letter, so H6 is quiet
        self.assertIsNone(both["H2"]["got"])  # FIX147: ... and no letter is sent, so no new response row after the hold

    def test_a_fix_action_event_is_the_crash_leftover_of_the_review_and_applies(self):
        seen = []

        def probe(runner, step, event):
            if event[0] == "fix_action":
                conn = runner._conn()
                try:
                    seen.append(sorted(str(r[0]) for r in conn.execute(
                        "SELECT a.state FROM actions a JOIN requests r ON r.id = a.request_id WHERE r.state = 'send_unknown'")))
                finally:
                    conn.close()
        found = r23.play_held(["pt-people"], [_RR, ("reply", 0, "data_provided", "linked"), _RR,
                                              ("interrupt", 0, "erasure_objection"), ("fix_action",)], probe)
        self.assertEqual(seen, [["unknown"]])
        self.assertTrue(found is None or found.invariant != "H5", found)

    def test_the_round24_data_are_the_brief(self):
        names = [i["name"] for i in r23.ROUND24_ALL]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual([(i["invariant"], i["seed"]) for i in r23.ROUND24_SEEDS],
                         [("I16", 21393), ("I26", 22845), ("I28", 22705)])
        self.assertEqual([i["seed"] for i in r23.ROUND24_CLEAN], [20028, 22276, 22358])  # the three I5 seeds of FIX142
        self.assertEqual([i["invariant"] for i in r23.ROUND24_HOLD], ["H6", "H7", "H7", "H8", "H9", "H10"])
        self.assertEqual([i["name"][:2] for i in r23.ROUND24_HOLD], ["F3", "F1", "F1", "F1", "F1", "F4"])
        for item in r23.ROUND24_SEEDS + r23.ROUND24_CLEAN:  # literal brokers, events and draft: nothing is recomputed
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["seed"], seq["draft"], len(seq["events"])), (item["seed"], item["draft"], len(item["events"])))
            self.assertNotIn("hold", seq)  # the old faults are judged as the long run judged them
        for item in r23.ROUND24_HOLD + r23.ROUND24_CONTROLS:
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["hold"], seq["hold24"], seq["only"]), (True, True, (item["invariant"],)))
        # the per-case sequences are the review's repros (rvopus23/r23.py): the events that matter are in them
        flat = {i["name"][:2]: [e[0] for e in i["events"]] for i in r23.ROUND24_HOLD}
        self.assertIn("fix_action", flat["F3"])
        self.assertIn("unknown_confirm", flat["F3"])
        self.assertIn("mailbox_down", flat["F1"])
        self.assertEqual(flat["F4"].count("time"), 3)


# ---------------------------------------------------------------------------
# FIX151 (round 25, model first): H2 strict (N5), H11 (N2), N1, and what the runner does with them
# ---------------------------------------------------------------------------

class Round25HoldChecks(unittest.TestCase):
    """The round-25 rules as pure functions: each one bites on the fault it is named for and is quiet on a clean case."""

    HELD = {1: ("2027-04-01", "open", False, 0), 2: ("2027-04-01", "missed", False, 0)}

    def test_n5_h2_accepts_only_the_move_the_new_more_info_reply_implies(self):
        held = self.HELD
        moved = {**held, 1: ("2027-04-12", "open", False, 11)}
        self.assertEqual(r23.check_h2(held, moved, {1: "2027-04-12"}), [])  # the date the clock gives for its pause
        for why, allowance in (("no new more_info reply", False), ("a bare True", True), ("an empty allowance", {}),
                               ("another date", {1: "2027-04-11"}), ("another row", {2: "2027-04-12"})):
            problems = r23.check_h2(held, moved, allowance)
            self.assertEqual(len(problems), 1, why)
            self.assertIn("row 1 moved from 2027-04-01 to 2027-04-12", problems[0], why)
        self.assertIn("not to the 2027-04-11 the pause of the new more_info reply gives",
                      r23.check_h2(held, moved, {1: "2027-04-11"})[0])
        self.assertNotIn("not to the", r23.check_h2(held, moved, False)[0])

    def test_n5_h2_a_five_month_unrelated_move_fires_even_after_a_new_more_info_reply(self):
        held = self.HELD
        far = {**held, 1: ("2027-09-01", "open", False, 11)}  # a new more_info reply paused 11 days; the date moved 153
        problems = r23.check_h2(held, far, {1: "2027-04-12"})
        self.assertEqual(len(problems), 1)
        self.assertIn("row 1 moved from 2027-04-01 to 2027-09-01, not to the 2027-04-12", problems[0])
        self.assertEqual(len(r23.check_h2(held, far, True)), 1)  # the old rule: any later move of any row, by any amount
        self.assertEqual(len(r23.check_h2(held, far, False)), 1)
        # the date the reply implies, reached by the row it did not pause, and a move to an earlier date
        other = {**held, 2: ("2027-04-12", "missed", False, 0)}
        self.assertEqual(len(r23.check_h2(held, other, {1: "2027-04-12"})), 1)
        self.assertEqual(len(r23.check_h2(held, {**held, 1: ("2027-03-21", "open", False, 11)}, {1: "2027-04-12"})), 1)

    def test_n5_h2_reads_rows_of_three_and_of_four_values_alike(self):
        held3 = {1: ("2027-04-01", "open", False)}
        self.assertEqual(r23.check_h2(held3, {1: ("2027-04-01", "open", False)}), [])
        self.assertEqual(r23.check_h2(held3, {1: ("2027-04-12", "open", False)}, {1: "2027-04-12"}), [])
        self.assertEqual(len(r23.check_h2(held3, {1: ("2027-04-12", "open", False)})), 1)
        self.assertEqual(r23.check_h2(held3, {1: ("2027-09-01", "open", True)}), [])  # a paused row is not judged by its date

    def test_n2_h11_the_note_that_says_a_letter_stays_is_false_once_the_letter_is_gone(self):
        gone = {"live": {"access"}, "open_tasks": set(), "extended_rows": 0, "closed": False}
        there = {"live": {"access", "erasure_objection", "id_wall_reply"}, "open_tasks": set(), "extended_rows": 0, "closed": False}
        erasure = "What the earlier handling left: the erasure letter it planned stays."
        idwall = "What the earlier handling left: the pause it took and the id_wall letter stay."
        self.assertEqual(len(r23.check_h11(erasure, gone)), 1)
        self.assertIn("the erasure letter", r23.check_h11(erasure, gone)[0])
        self.assertEqual(len(r23.check_h11(idwall, gone)), 1)
        self.assertIn("the id_wall letter", r23.check_h11(idwall, gone)[0])
        self.assertEqual(r23.check_h11(erasure + " " + idwall, there), [])
        self.assertEqual(r23.check_h11("Case X is on hold. The erasure letter was cancelled.", gone), [])  # no claim, no lie
        # the claims about a date, a task or a closed case are read at the correction only (H7): true when written
        for claim in ("the extended response date it opened stays", "the case it closed stays closed",
                      "the pause it took stays until its more_info task is answered"):
            self.assertEqual(r23.check_h11(f"left: {claim}.", gone), [], claim)

    def test_n1_the_erasure_letter_that_went_out_has_its_reminder_and_its_pack(self):
        self.assertEqual(r23.check_n1({"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1}), [])
        self.assertEqual(r23.check_n1({"erasure_sent": 0, "erasure_reminders": 0, "erasure_packs": 0}), [])  # no letter, no claim
        self.assertEqual(r23.check_n1({"erasure_sent": 1, "erasure_reminders": 0, "erasure_packs": 1}),
                         ["the erasure letter's own date got no reminder"])
        self.assertEqual(r23.check_n1({"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 0}),
                         ["the erasure letter's silence got no silence_erasure pack"])
        self.assertEqual(len(r23.check_n1({"erasure_sent": 2, "erasure_reminders": 0, "erasure_packs": 0})), 2)


class Round25Runner(unittest.TestCase):
    """What the runner does with the round-25 rules: the data are the brief, the flags are opt-in, and N5 bites in a real run."""

    def test_the_round25_data_are_the_brief(self):
        names = [i["name"] for i in r23.ROUND25_ALL]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual([i["invariant"] for i in r23.ROUND25_N4], ["H8", "H8"])
        self.assertEqual([i["invariant"] for i in r23.ROUND25_N2], ["H9", "H11", "H11"])
        self.assertEqual([(i["invariant"], i["seed"]) for i in r23.ROUND25_N3], [("H7", 60076), ("H7", 60235)])
        self.assertEqual([i["invariant"] for i in r23.ROUND25_N1 + r23.ROUND25_CONTROLS],
                         ["N1", "H8", "H9", "N1"])
        for item in r23.ROUND25_N4 + r23.ROUND25_N2 + r23.ROUND25_N3 + r23.ROUND25_CONTROLS[:2]:
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["hold"], seq["hold24"], seq["only"]), (True, True, (item["invariant"],)), item["name"])
            self.assertEqual("hold25" in seq, item["invariant"] == "H11", item["name"])  # H11 is asked only where it is named
        self.assertNotIn("hold25", r23.seed_sequence(dict(r23.ROUND25_N2[1], hold25=False)))
        self.assertNotIn("hold25", r23.seed_sequence(r23.ROUND24_HOLD[0]))
        self.assertEqual(r23.HOLD25_INVARIANTS, ("H11",))
        self.assertFalse(set(r23.HOLD25_INVARIANTS) & (set(r23.HOLD_INVARIANTS) | set(r23.HOLD24_INVARIANTS)))
        # the events that matter are the review's repros (rvopus24/r24.py)
        flat = {i["name"][:2] + i["invariant"]: [e[0] for e in i["events"]] for i in r23.ROUND25_N4 + r23.ROUND25_N2}
        self.assertEqual(flat["N4H8"].count("reply"), 2)  # the extension, then the NEW id_request
        self.assertIn("review", flat["N4H8"])
        self.assertIn("send_unknown", flat["N2H9"])
        self.assertIn("unknown_confirm", flat["N2H9"])
        gap, daily = r23.ROUND25_N1[0], r23.ROUND25_CONTROLS[2]
        self.assertEqual(gap["twin_events"], daily["events"])  # the twin of the gap is the daily run
        self.assertEqual([e for e in gap["events"] if e[0] == "time"][3:5], [["time", 90], ["time", 30]])
        self.assertEqual(sum(1 for e in daily["events"] if e == ["time", 1]), 55)
        self.assertIsNone(daily["twin_events"])

    def test_the_random_tier_forces_the_round24_rules_only_when_asked(self):
        def work(hold24):
            return r23.run23(60076, 1, 12, hold24=hold24)
        asked, plain = work(True), work(False)
        self.assertEqual(asked["violations"], [])  # N3 (FIX154): seed 60076 fired H7 on a6cf676
        self.assertEqual(asked["hold_fired"], [])
        self.assertNotIn("H7", [v["invariant"] for v in plain["violations"]])  # round 23 never asked H7 of a random sequence
        self.assertNotIn("H7", plain["hold_fired"])

    def test_n5_a_five_month_move_of_a_held_rows_date_after_a_new_more_info_reply_fires_in_a_real_run(self):
        item = r23.ROUND24_F5[0]
        events = [tuple(e) for e in item["events"]]
        moved = []

        def probe(runner, step, event):
            if event[0] == "more_info_done":  # the pause ends: the row moves by its days; the model's cause is then set apart
                conn = runner._conn()
                try:
                    right = str(conn.execute("SELECT due_date FROM deadlines WHERE id = 1").fetchone()[0])[:10]  # what the clock gave
                    conn.execute("UPDATE deadlines SET due_date = '2027-09-01' WHERE id = 1")
                    conn.commit()
                    moved.append(right)
                finally:
                    conn.close()
        found = r23.play_held(["pt-people"], events, probe, only=("H2",))
        self.assertEqual(moved, ["2027-04-12"])  # the move the reply implies (the unmoved run of Round24Runner is clean)
        self.assertEqual(None if found is None else found.invariant, "H2")
        self.assertIn("row 1 moved from 2027-04-01 to 2027-09-01, not to the 2027-04-12 the pause", found.detail)

    def test_n1_is_judged_on_the_end_state_and_on_the_twin_of_a_run_every_day(self):
        item = r23.ROUND25_CONTROLS[2]  # one run a day: the reminder and the pack are there
        verdict = r23.with_runner23(lambda runner: r23.judge_item25(runner, item))
        self.assertEqual((verdict["got"], verdict["state"]), (None, {"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1}))
        with_gap = dict(item, twin_events=r23.ROUND25_N1[0]["events"])  # FIX153: the gap in runs gives the same outcome as a run a day
        verdict = r23.with_runner23(lambda runner: r23.judge_n1(runner, with_gap))
        self.assertEqual((verdict["got"], verdict["detail"]), (None, ""))
        with_twin = dict(item, twin_events=r23.ROUND25_N1[0]["events"])  # the runner drains every sequence, so the old fault is simulated:
        states = [{"erasure_sent": 1, "erasure_reminders": 0, "erasure_packs": 0},  # a gap that lost the reminder and the pack
                  {"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1}]  # a run every day
        with mock.patch.object(r23, "_end_state25", side_effect=states):
            verdict = r23.judge_n1(None, with_twin)
        self.assertEqual(verdict["got"], "N1")
        self.assertIn("the outcome depends on the run spacing", verdict["detail"])


class Round24Killers(unittest.TestCase):
    """FIX150: the killers of the mutants R24A to R24F, one per product change of FIX147 and FIX148.  Each runs the review's
    repro through the model and asserts that its rule is quiet; with the change undone the rule fires, so the mutant is killed on
    an assertion (``tools/mutate_check.py``).  The mutants R24K to R24M of FIX149 are killed by ``TestOldFaultsFix149``; R24G, R24H and R24J were retired in FIX164 and R24I is killed by ``Round27Units``."""

    def _quiet(self, name_start: str, rule: str) -> None:
        item = next(i for i in r23.ROUND24_HOLD if i["invariant"] == rule and i["name"].startswith(name_start))
        verdict = r23.with_runner23(lambda runner: r23.judge_seed23(runner, item))
        self.assertIsNone(verdict["got"], f"{item['name']}: {verdict['detail'][:300]}")

    def test_r24a_a_letter_in_send_unknown_answered_not_sent_on_a_held_case_is_cancelled_not_drafted(self):
        self._quiet("F3", "H6")

    def test_r24b_the_note_of_a_data_reply_does_not_say_the_cancelled_erasure_letter_stays(self):
        self._quiet("F1: a data reply", "H7")

    def test_r24c_the_note_of_an_id_request_does_not_say_the_cancelled_id_wall_letter_stays(self):
        self._quiet("F1: an id_request", "H7")

    def test_r24d_the_id_pause_of_a_held_case_whose_letter_was_cancelled_can_be_restarted(self):
        self._quiet("F1: the id pause", "H8")

    def test_r24e_the_stage_of_a_held_case_does_not_stay_erasure_queued_without_a_letter(self):
        self._quiet("F1: the stage", "H9")

    def test_r24f_the_rescan_of_a_held_closed_case_does_not_stay_open_past_its_date(self):
        self._quiet("F4", "H10")


class Round25Killers(unittest.TestCase):
    """FIX155: the killers of the mutants R25A to R25G, one per product change of FIX152 to FIX154.  Each runs the review's
    sequences through the model and asserts that its rule is quiet; with the change undone the rule fires, so the mutant is
    killed on an assertion (``tools/mutate_check.py``).  R25A, R25B, R25D and R25H have a unit test too (``TestCaseHold``,
    ``TestOldFaultsFix149``)."""

    def _quiet(self, items) -> None:
        def work(runner):
            return [r23.judge_item25(runner, item) for item in items]
        for verdict in r23.with_runner23(work):
            self.assertIsNone(verdict["got"], f"{verdict['name']}: {verdict['detail'][:300]}")

    def test_r25a_an_id_request_on_a_held_case_leaves_a_task_that_restarts_its_date(self):
        self._quiet(r23.ROUND25_N4)

    def test_r25c_the_note_of_a_second_correction_describes_what_the_engine_handled(self):
        self._quiet(r23.ROUND25_N3)

    def test_r25e_not_sent_on_a_held_case_mends_the_stage_and_the_note(self):
        self._quiet(r23.ROUND25_N2)

    def test_r25f_not_sent_on_a_held_case_the_note_does_not_say_the_letter_stays(self):
        self._quiet(r23.ROUND25_N2[1:])


# ---------------------------------------------------------------------------
# FIX156 (round 26, model first): P1/D2 (N1 and I26 for the erasure letter), P2 (H12), P3/D3 (H2 tied to the reply), LOST
# ---------------------------------------------------------------------------

class Round26Checks(unittest.TestCase):
    """The round-26 rules as pure functions: each one bites on the fault it is named for and is quiet on a clean case."""

    def test_p2_h12_the_note_says_only_what_the_engine_did(self):
        note = ("What the earlier handling left: its id_wall letter was cancelled above; the pause it took stays until its more_info "
                "task is answered. Not applied for more_info_request: no pause was taken and no more_info task was opened.")
        none_done = {"cancelled": set(), "paused_rows": 1}  # no letter was cancelled, and the date IS paused
        problems = r23.check_h12(note, none_done)
        self.assertEqual(len(problems), 2)
        self.assertIn("the note says 'its id_wall letter was cancelled above', but the case has no cancelled id_wall letter", problems[0])
        self.assertIn("the note says 'no pause was taken', but a response date of the case is paused", problems[1])
        self.assertEqual(r23.check_h12(note, {"cancelled": {"id_wall_reply"}, "paused_rows": 0}), [])  # both true: quiet
        self.assertEqual(len(r23.check_h12(note, {"cancelled": {"id_wall_reply"}, "paused_rows": 1})), 1)  # each claim on its own
        self.assertEqual(len(r23.check_h12(note, {"cancelled": {"erasure_objection"}, "paused_rows": 0})), 1)
        self.assertEqual(r23.check_h12("Case X is on hold. The erasure letter was cancelled.", none_done), [])  # no claim, no lie
        self.assertEqual(r23.HOLD26_INVARIANTS, ("H12",))
        self.assertFalse(set(r23.HOLD26_INVARIANTS) & (set(r23.HOLD_INVARIANTS) | set(r23.HOLD24_INVARIANTS) | set(r23.HOLD25_INVARIANTS)))

    def test_d3_a_growth_of_the_paused_days_is_tied_to_one_new_pausing_reply(self):
        tie = r23.tie_pauses26
        self.assertEqual(r23.PAUSING_CLASSES26, ("more_info_request", "id_request"))
        # one reply, one growth: tied, and the reply is used
        self.assertEqual(tie({1: 11}, {1: 0}, {}, [7], set()), ({1: 11}, {7}, []))
        # a growth with no reply is untied: the days are not allowed to move the date
        self.assertEqual(tie({1: 11}, {1: 0}, {}, [], set()), ({}, set(), [1]))
        # the one reply is used up: a second growth (the P4 case) is untied, the first stays tied
        self.assertEqual(tie({1: 41}, {1: 11}, {1: 11}, [7], {7}), ({1: 11}, {7}, [1]))
        # a second reply ties the second growth, to its own total
        self.assertEqual(tie({1: 41}, {1: 11}, {1: 11}, [7, 9], {7}), ({1: 41}, {7, 9}, []))
        # two rows paused by one reply: one reply covers both
        self.assertEqual(tie({1: 11, 2: 11}, {1: 0, 2: 0}, {}, [7], set()), ({1: 11, 2: 11}, {7}, []))
        # no growth: nothing is tied and no reply is used
        self.assertEqual(tie({1: 11}, {1: 11}, {1: 11}, [7, 9], set()), ({1: 11}, set(), []))
        # the earliest unused reply is the one that pauses
        self.assertEqual(tie({1: 5}, {1: 0}, {}, [9, 7], set())[1], {7})

    def test_d3_h2_accepts_the_id_pause_move_to_exactly_the_date_its_pause_gives_and_nothing_else(self):
        held = {1: ("2027-06-01", "open", False, 0)}
        moved = {1: ("2027-06-11", "open", False, 10)}
        self.assertEqual(r23.check_h2(held, moved, {1: "2027-06-11"}), [])  # tied to the reply that paused it
        self.assertEqual(len(r23.check_h2(held, moved, {})), 1)  # no reply ties it: the move fires
        far = {1: ("2027-11-01", "open", False, 10)}  # the five-month test stays
        self.assertIn("not to the 2027-06-11", r23.check_h2(held, far, {1: "2027-06-11"})[0])

    def test_i26_two_reminders_for_one_date_of_one_chain_still_fire_and_two_chains_do_not(self):
        one = [{"chain": "BR-X from -01", "date": "2027-05-21", "ref": "-05"}, {"chain": "BR-X from -01", "date": "2027-05-21", "ref": "-06"}]
        self.assertEqual(len(model.check_i26(one)), 1)
        self.assertIn("2 reminders (-05, -06) for the one missed response date 2027-05-21", model.check_i26(one)[0])
        two = [dict(one[0], chain="BR-X from -03", date="2027-05-19"), dict(one[1], chain="BR-X from -01")]  # D2: the erasure letter's own chain
        self.assertEqual(model.check_i26(two), [])


class Round26Runner(unittest.TestCase):
    """What the runner does with the round-26 rules: the data are the brief, H12 is opt-in, H2 ties each move to the reply that paused
    the row, the model's I26 reads the erasure letter as its own chain, and the random tier forces the round-24 rules on."""

    def test_the_round26_data_are_the_brief(self):
        names = [i["name"] for i in r23.ROUND26_ALL]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual((r23.FLIP_D2, r23.FLIP_P2), ("FLIP-IN-FIX157", "FLIP-IN-FIX158"))
        self.assertEqual([i["flip"] for i in r23.ROUND26_P1], [""] * 3)  # flipped in FIX157
        self.assertEqual([i["flip"] for i in r23.ROUND26_P2], [""])  # flipped in FIX158
        daily = r23.ROUND26_P1_CLEAN[0]
        self.assertEqual(sum(1 for e in daily["events"] if e == ["time", 1]), 60)  # seed 22845's events, then a run every day
        self.assertEqual(daily["events"][:8], [["run_real"], ["time", 34], ["run_real"], ["time", 15], ["run_real"], ["time", 2],
                                               ["reply", 1, "moved", "linked"], ["run_real"]])
        for item in r23.ROUND26_P1:  # the twin of every gap shape is the daily run
            self.assertEqual(item["twin_events"], daily["events"])
        self.assertEqual([i["invariant"] for i in r23.ROUND26_ALL if i["invariant"] != "N1"],
                         ["I26", "I26", "H12"] + ["H2"] * 6)
        for item in r23.ROUND26_D3:  # every rule judges them (no ``only``), as the review's ``--h25`` did
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["hold"], seq["hold24"], seq["hold25"], "only" in seq, "hold26" in seq), (True, True, True, False, False))
        self.assertTrue(r23.seed_sequence(r23.ROUND26_P2[0])["hold26"])  # H12 is asked only where it is named
        self.assertNotIn("hold26", r23.seed_sequence(dict(r23.ROUND26_P2[0], hold26=False)))
        self.assertNotIn("hold26", r23.seed_sequence(r23.ROUND25_N2[1]))
        # P2 is the review's held_then_id_fix: correct the NEW id_request of a held case to more_info_request
        self.assertEqual(r23.ROUND26_P2[0]["events"][-len(r23._FWD24) - 2:][:2], [["reclassify", 0, "more_info_request", "id_request"], ["run_real"]])

    def test_p2_h12_is_quiet_in_a_real_run_since_fix158(self):
        item = r23.ROUND26_P2[0]
        events = [tuple(e) for e in item["events"]]
        found = r23.play_held(["pt-people"], events, None, only=("H12",), hold24=True, hold26=True)
        self.assertIsNone(found, None if found is None else found.detail)  # FIX158: the note says only what the engine did
        self.assertIsNone(r23.play_held(["pt-people"], events, None, only=("H12",), hold24=True))  # not asked: not judged
        self.assertIsNone(r23.play_held(["pt-people"], events[:-len(r23._FWD24) - 2], None, only=("H12",), hold24=True, hold26=True))  # before the correction

    def _rows(self, runner) -> dict:
        conn = runner._conn()
        try:
            return {int(r[0]): str(r[1])[:10] for r in conn.execute(
                "SELECT id, due_date FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') ORDER BY id")}
        finally:
            conn.close()

    def test_d3_a_held_cases_record_date_moves_by_its_id_pause_and_only_the_tied_move_is_accepted(self):
        item = r23.ROUND26_D3[0]
        events = [tuple(e) for e in item["events"]]
        seen = []

        def probe(runner, step, event):
            if event[0] == "more_info_done":
                seen.append(self._rows(runner))
        flags = dict(hold24=True, hold25=True)
        self.assertIsNone(r23.play_held(["pt-people"], events, probe, only=("H2",), **flags))
        moved = [rid for rid, due in seen[0].items() if due != "2027-06-01" and rid == 2]
        self.assertEqual(seen[0].get(2), "2027-06-11", seen)  # the date moved by the pause (06-01 to 06-11), as the review saw
        self.assertEqual(moved, [2])
        # the old rule (F5 only: a more_info reply, no id_request) is the review's H2 finding on this very sequence
        with mock.patch.object(r23, "PAUSING_CLASSES26", ("more_info_request",)):
            old = r23.play_held(["pt-people"], events, None, only=("H2",), **flags)
        self.assertEqual(None if old is None else old.invariant, "H2")
        self.assertIn("row 2 moved from 2027-06-01 to 2027-06-11", old.detail)
        # a move the pause does not give still fires (the five-month test), though a reply paused the row
        def five_months(runner, step, event):
            if event[0] == "more_info_done":
                conn = runner._conn()
                try:
                    conn.execute("UPDATE deadlines SET due_date = '2027-11-01' WHERE id = 2")
                    conn.commit()
                finally:
                    conn.close()
        far = r23.play_held(["pt-people"], events, five_months, only=("H2",), **flags)
        self.assertEqual(None if far is None else far.invariant, "H2")
        self.assertIn("row 2 moved from 2027-06-01 to 2027-11-01, not to the 2027-06-11", far.detail)

    def test_p4_each_pause_needs_its_own_reply_a_second_pause_with_no_second_reply_fires(self):
        item = r23.ROUND26_D3[4]  # a more_info reply answered, then an id_request answered
        events = [tuple(e) for e in item["events"]]
        flags = dict(hold24=True, hold25=True)
        self.assertIsNone(r23.play_held(["pt-people"], events, None, only=("H2",), **flags))
        with mock.patch.object(r23, "PAUSING_CLASSES26", ("more_info_request",)):  # the id_request no longer ties its pause
            found = r23.play_held(["pt-people"], events, None, only=("H2",), **flags)
        self.assertEqual(None if found is None else found.invariant, "H2")
        self.assertIn("moved from", found.detail)  # the second move: the first (a more_info reply) stays tied

    def test_d2_the_model_reads_the_erasure_letter_as_its_own_chain_for_i26(self):
        import inspect
        import textwrap
        item = r23.ROUND26_I26[0]
        verdict = r23.with_runner23(lambda runner: r23.judge_seed23(runner, item))
        self.assertIsNone(verdict["got"], verdict["detail"])
        # the model as it was (the erasure letter in the walk of the access chain) reads the same two reminders as one chain
        source = textwrap.dedent(inspect.getsource(model.Runner._check_i26))
        old = source.replace('r["kind"] in ("objection_dm", "erasure_objection")', 'r["kind"] == "objection_dm"')
        self.assertNotEqual(old, source, "the erasure letter is no longer in the model's own-chain set")
        scope = dict(vars(model))
        exec(compile(old, model.__file__, "exec"), scope)
        with mock.patch.object(model.Runner, "_check_i26", scope["_check_i26"]):
            verdict = r23.with_runner23(lambda runner: r23.judge_seed23(runner, item))
        self.assertEqual(verdict["got"], "I26")
        self.assertIn("2 reminders", verdict["detail"])

    def test_lost_the_random_tier_forces_the_round24_rules_on_and_a_run_without_the_forcing_fails_this(self):
        # P8 (round-25 review): the old assertion passed with the forcing removed from ``run23``.  The runner of every sequence is
        # asked for the rules H6 to H10 (``hold24``) when the run asks, and for none when it does not
        asked_for = {True: [], False: []}
        original = r23.Runner23._enter

        def spy(self, seq, every=1):
            original(self, seq, every)
            asked_for[spy.flag].append(self.hold24)
        with mock.patch.object(r23.Runner23, "_enter", spy):
            for flag in (True, False):
                spy.flag = flag
                r23.run23(60076, 1, 12, hold24=flag)
        self.assertTrue(asked_for[True] and all(asked_for[True]), asked_for)  # every sequence is judged by H6 to H10
        self.assertTrue(asked_for[False] and not any(asked_for[False]), asked_for)  # round 23 never asked them of a random sequence
        # a rule of the round-24 set that fires is reported as fired, and only when it was asked
        with mock.patch.object(r23.Runner23, "_hits24", return_value=[("H6", "forced")]):
            fired = {flag: r23.run23(60076, 1, 12, hold24=flag)["hold_fired"] for flag in (True, False)}
        self.assertEqual(fired[True], ["H6"])
        self.assertEqual(fired[False], [])


class Round27Checks(unittest.TestCase):
    """The round-27 rules as pure functions: each one bites on the fault it is named for and is quiet on a clean case."""

    def test_q1_w1_a_window_open_more_than_the_limit_past_its_last_day_fires(self):
        today = _dt.date(2028, 1, 1)
        old = {"case": "BR-X", "due": _dt.date(2027, 6, 14), "status": "open", "paused": False}
        self.assertEqual(r23.WINDOW_LIMIT27, 40)
        found = r23.check_w1([old], today)
        self.assertEqual(len(found), 1)
        self.assertIn("the reminder window due 2027-06-14 is still open on 2028-01-01, 201 days past its last day (limit 40)", found[0])
        for quiet in (dict(old, status="missed"), dict(old, status="met"), dict(old, status="cancelled"), dict(old, paused=True),
                      dict(old, due=_dt.date(2027, 11, 22))):  # 40 days past: the next run may still be to come
            self.assertEqual(r23.check_w1([quiet], today), [], quiet)
        self.assertEqual(len(r23.check_w1([dict(old, due=_dt.date(2027, 11, 21))], today)), 1)  # 41 days past
        self.assertEqual(r23.check_w1([old], today, limit=300), [])
        self.assertFalse({"W1", "D2"} & (set(r23.HOLD_INVARIANTS) | set(r23.HOLD24_INVARIANTS) | set(r23.HOLD25_INVARIANTS)
                                         | set(r23.HOLD26_INVARIANTS)))

    def test_q3_d2_a_missed_date_of_an_own_chain_with_no_reminder_on_or_after_it_fires(self):
        day = _dt.date(2027, 5, 19)
        chain = {"case": "BR-X", "chain": "BR-X-01", "date": day, "missed": True, "reminded": False}
        found = r23.check_d2([chain])
        self.assertEqual(len(found), 1)
        self.assertIn("the response date 2027-05-19 of chain BR-X-01 is missed and no reminder of that chain went out", found[0])
        self.assertEqual(r23.check_d2([dict(chain, reminded=True)]), [])
        self.assertEqual(r23.check_d2([dict(chain, missed=False)]), [])  # an open or answered date is not asked to be reminded
        two = [dict(chain, chain="BR-X-01"), dict(chain, chain="BR-X-03", reminded=True)]  # two requests: each is judged on its own
        self.assertEqual(len(r23.check_d2(two)), 1)
        self.assertEqual(r23.OWN_CHAIN27, ("objection_dm", "erasure_objection", "withdraw_consent"))


class Round27Runner(unittest.TestCase):
    """What the runner does with the round-27 events and rules: the data are the brief, the country and a temp authorities file are set
    in a temp home only, W1 and D2 are read at the last step, H2 counts a corrected reply, and I25 reads the erasure letter on its own."""

    def test_the_round27_data_are_the_brief(self):
        self.assertEqual((r23.FLIP_Q1, r23.FLIP_Q34), ("FLIP-IN-FIX162", "FLIP-IN-FIX163"))
        self.assertEqual([len(g) for g in (r23.ROUND27_Q1, r23.ROUND27_Q1_CLEAN, r23.ROUND27_Q3, r23.ROUND27_Q3_CLEAN, r23.ROUND27_Q5,
                                           r23.ROUND27_Q6)], [3, 3, 3, 4, 4, 5])
        self.assertEqual([i["flip"] for i in r23.ROUND27_Q1], [""] * 3)  # flipped in FIX162: clean now
        self.assertEqual([i["flip"] for i in r23.ROUND27_Q3], [""] * 3)  # flipped in FIX163: clean now
        for group in (r23.ROUND27_Q1_CLEAN, r23.ROUND27_Q3_CLEAN, r23.ROUND27_Q5, r23.ROUND27_Q6):
            self.assertEqual({i["flip"] for i in group}, {""})
        self.assertEqual([i["invariant"] for i in r23.ROUND27_ALL], ["W1"] * 6 + ["D2"] * 7 + ["H2"] * 4 + ["I25"] * 5)
        # W1 and D2 items are judged by their own rule alone and ask for the round-27 read; Q5 and Q6 by EVERY rule
        for item in r23.ROUND27_Q1 + r23.ROUND27_Q1_CLEAN + r23.ROUND27_Q3 + r23.ROUND27_Q3_CLEAN:
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["check27"], seq["only"]), (True, (item["invariant"],)), item["name"])
        for item in r23.ROUND27_Q5 + r23.ROUND27_Q6:
            seq = r23.seed_sequence(item)
            self.assertEqual((seq["hold"], seq["hold24"], seq["hold25"], "only" in seq, "check27" in seq), (True, True, True, False, False))
        for item in r23.ROUND27_ALL:  # the review's rounds 14 to 19, as ``play_held`` runs them (I25 needs round16)
            self.assertTrue(r23.seed_sequence(item)["round16"], item["name"])
        # the only item with a temp authorities entry is the ES control; the Q1 faults are the ones with NO entry for the country
        self.assertEqual([i["name"] for i in r23.ROUND27_ALL if i.get("authorities27")],
                         ["Q1 control: another country with an authority entry (temp file), a run every 7 days"])
        self.assertEqual([i["events"][0] for i in r23.ROUND27_Q1], [["set_country", "ES"]] * 3)
        # the fixed sequences of the review: the silence of `silence_es`, the same-day head of `same2`
        self.assertEqual(r23.ROUND27_Q3[0]["events"], [["run_real"], ["time", 34], ["run_real"], ["time", 15], ["run_real"],
                                                       ["reply", 1, "moved", "linked"], ["run_real"]])
        self.assertEqual(r23.ROUND27_Q1[0]["events"][:4], [["set_country", "ES"], ["run_real"], ["time", 7], ["run_real"]])

    def test_the_temp_authorities_file_is_made_in_the_temp_home_and_the_shipped_file_is_never_changed(self):
        from brokerrights import authorities
        shipped = authorities.AUTHORITIES_PATH.read_bytes()
        shipped_path = authorities.AUTHORITIES_PATH
        with tempfile.TemporaryDirectory() as tmp:
            path = r23.write_authorities27(Path(tmp), ["ES", "PT"])
            self.assertEqual(path.parent, Path(tmp))
            entries = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([e["code"] for e in entries], ["PT", "ES"])  # the shipped PT entry, one made-up ES entry, no second PT
            text = path.read_text(encoding="utf-8")
            self.assertIn("authority.example", text)
            self.assertNotIn("@gmail", text.lower())
        self.assertEqual(authorities.AUTHORITIES_PATH.read_bytes(), shipped)
        # a run with the temp file asks the authority module for it, and the path is the shipped one again afterwards
        item = r23.ROUND27_Q1_CLEAN[1]
        seen = []

        def probe(runner, step, event):
            seen.append(authorities.AUTHORITIES_PATH)
        events = [tuple(e) for e in item["events"]][:3]
        r23.play_held(["pt-people"], events, probe, authorities27=["ES"])
        self.assertTrue(seen and all(p != shipped_path and p.name == "authorities27.json" for p in seen), seen)
        self.assertEqual(authorities.AUTHORITIES_PATH, shipped_path)
        self.assertEqual(authorities.AUTHORITIES_PATH.read_bytes(), shipped)
        seen.clear()
        r23.play_held(["pt-people"], events, probe)  # none asked: the shipped file is the one in use
        self.assertEqual(set(seen), {shipped_path})

    def _state(self, events, **flags) -> dict:
        """The end state a sequence reaches: the open reminder windows, the case's stage reason, the complaint_filing task keys, the
        packs; the case's country as the ``set_country`` event left it."""
        seen: dict = {}
        last = len(events) - 1 + len(model.DRAIN)

        def probe(runner, step, event):
            if step == last:
                conn = runner._conn()
                try:
                    seen.update(
                        windows=conn.execute("SELECT COUNT(*) FROM deadlines WHERE kind = 'reminder_window' AND status = 'open'").fetchone()[0],
                        missed=conn.execute("SELECT COUNT(*) FROM deadlines WHERE kind = 'reminder_window' AND status = 'missed'").fetchone()[0],
                        keys=sorted(str(r[0]) for r in conn.execute("SELECT task_key FROM human_tasks WHERE kind = 'complaint_filing'")),
                        packs=sorted(str(r[0]) for r in conn.execute("SELECT reason FROM complaints")),
                        country=str(conn.execute("SELECT country FROM subjects").fetchone()[0]))
                finally:
                    conn.close()
        self.assertIsNone(r23.play_held(["pt-people"], [tuple(e) for e in events], probe, only=("W1",), **flags))
        return seen

    def test_q1_the_set_country_event_and_the_state_after_fix162(self):
        # `silence_es`: the subject's country is ES (no authority entry), a run every 7 days.  Since FIX162 (as at 02b6b0e) the erasure
        # window is missed on the run it ended and both silences have their no_authority task; at 609a3fd the window stayed open
        state = self._state(r23.ROUND27_Q1[0]["events"], check27=False)
        self.assertEqual(state["country"], "ES")
        self.assertEqual(state["windows"], 0, state)
        self.assertEqual(state["keys"], ["no_authority:silence_access", "no_authority:silence_erasure"], state)
        self.assertEqual(state["packs"], [], state)  # no pack: there is no authority entry
        # the PT twin: both packs are built and no window is left open
        twin = self._state(r23.ROUND27_Q1_CLEAN[0]["events"], check27=False)
        self.assertEqual((twin["country"], twin["windows"], twin["packs"]), ("PT", 0, ["silence_access", "silence_erasure"]), twin)
        # a country WITH an authority entry (the temp file): the first pack is built, then the second, no window is left open
        other = self._state(r23.ROUND27_Q1_CLEAN[1]["events"], check27=False, authorities27=["ES"])
        self.assertEqual((other["country"], other["windows"], other["packs"]), ("ES", 0, ["silence_access", "silence_erasure"]), other)

    def test_q1_w1_is_read_at_the_last_step_only_when_asked_and_only_the_named_rule_stops_the_run(self):
        events = [tuple(e) for e in r23.ROUND27_Q1[0]["events"]]
        last = len(events) + len(model.DRAIN) - 1

        def reopen(runner, step, event):  # the 609a3fd fault, put in the data: the ended window left open (the product no longer does it)
            if step == last:
                conn = runner._conn()
                try:
                    conn.execute("UPDATE deadlines SET status = 'open' WHERE kind = 'reminder_window'")
                    conn.commit()
                finally:
                    conn.close()
        fired = r23.play_held(["pt-people"], events, reopen, only=("W1",), check27=True)
        self.assertEqual(None if fired is None else fired.invariant, "W1")
        self.assertEqual(fired.step, last)  # read once, at the last step
        self.assertIsNone(r23.play_held(["pt-people"], events, None, only=("W1",), check27=True))  # the product leaves none open
        self.assertIsNone(r23.play_held(["pt-people"], events, reopen, only=("W1",)))  # not asked: not judged
        self.assertIsNone(r23.play_held(["pt-people"], events, reopen, only=("D2",), check27=True))  # another rule is named: W1 is ignored

    def test_q3_d2_reads_the_same_day_shape_as_two_own_chains_and_each_has_its_reminder_since_fix163(self):
        events = [tuple(e) for e in r23.ROUND27_Q3[0]["events"]]
        seen: list = []

        def probe(runner, step, event):
            if step == len(events) + len(model.DRAIN) - 1:
                conn = runner._conn()
                try:
                    case = runner._cases(conn)[0]
                    seen.extend(runner._chains27(conn, case))
                    seen.append([(str(r[0])[-2:], str(r[1])[-2:]) for r in conn.execute(
                        "SELECT ref, parent_ref FROM requests WHERE kind = 'reminder' ORDER BY id")])
                finally:
                    conn.close()
        found = r23.play_held(["pt-people"], events, probe, only=("D2",), check27=True)
        self.assertIsNone(found)  # flipped in FIX163: at 609a3fd D2 fired here
        chains, reminders = seen[:-1], seen[-1]
        self.assertEqual([(c["missed"], c["reminded"], str(c["date"])) for c in chains],
                         [(True, True, "2027-05-19"), (True, True, "2027-05-19")])  # the access chain and the erasure chain: a reminder each
        # the access letter's own reminder (-02), the erasure letter's (-05) and the access readdress's (-06, which 609a3fd never sent)
        self.assertEqual(reminders, [("02", "01"), ("05", "03"), ("06", "04")])

    def test_q5_h2_counts_a_reply_that_paused_the_row_after_the_person_corrected_its_class(self):
        for item in r23.ROUND27_Q5[:2]:
            verdict = r23.with_runner23(lambda runner, item=item: r23.judge_seed23(runner, item))
            self.assertIsNone(verdict["got"], verdict["detail"])
            # the model of FIX156 (the class now, not the class it had) reads the same corrected reply as no reply at all
            with mock.patch.object(r23, "COUNT_CORRECTED_REPLIES27", False):
                old = r23.with_runner23(lambda runner, item=item: r23.judge_seed23(runner, item))
            self.assertEqual(old["got"], "H2", item["name"])
            self.assertRegex(old["detail"], r"row 2 moved from 2027-06-01 to 2027-06-1\d")
        item = r23.ROUND27_Q5[0]  # a move the pause does not give still fires, though a corrected reply paused the row
        events = [tuple(e) for e in item["events"]]

        def five_months(runner, step, event):
            if event[0] == "more_info_done":
                conn = runner._conn()
                try:
                    conn.execute("UPDATE deadlines SET due_date = '2027-11-01' WHERE id = 2")
                    conn.commit()
                finally:
                    conn.close()
        far = r23.play_held(["pt-people"], events, five_months, only=("H2",), hold24=True, hold25=True, **r23.PLAY27)
        self.assertEqual(None if far is None else far.invariant, "H2")
        self.assertIn("row 2 moved from 2027-06-01 to 2027-11-01, not to the 2027-06-11", far.detail)
        # a second pause with only ONE reply still fires: the corrected reply ties one growth, not two (P4 stays)
        self.assertEqual(r23.tie_pauses26({1: 41}, {1: 11}, {1: 11}, [7], {7}), ({1: 11}, {7}, [1]))

    def test_q6_i25_reads_a_reminder_of_the_erasure_letter_against_the_erasure_letters_own_date(self):
        import inspect
        import textwrap
        item = r23.ROUND27_Q6[0]
        verdict = r23.with_runner23(lambda runner: r23.judge_seed23(runner, item))
        self.assertIsNone(verdict["got"], verdict["detail"])
        # the model as it was (the erasure letter in the walk of the access chain) reads the reminder of the erasure letter against
        # the access readdress's later date and fires
        source = textwrap.dedent(inspect.getsource(model.Runner._chain_response_rows))
        old = source.replace('("" if str(r["ref"]) in hand else str(r["parent_ref"] or ""))', 'str(r["parent_ref"] or "")').replace(
            '("access", "readdress", "erasure_objection", "objection_dm")', '("access", "readdress")')
        self.assertEqual(old.count('str(r["parent_ref"] or "")'), 1)
        self.assertEqual(old.count("erasure_objection"), 1)  # only the (now unused) ``hand`` set names it
        scope = dict(vars(model))
        exec(compile(old, model.__file__, "exec"), scope)
        with mock.patch.object(model.Runner, "_chain_response_rows", scope["_chain_response_rows"]):
            verdict = r23.with_runner23(lambda runner: r23.judge_seed23(runner, item))
        self.assertEqual(verdict["got"], "I25")
        self.assertIn("silence letter before the chain's current response date plus grace", verdict["detail"])
        # I25 still bites on an access chain: a reminder sent before the chain's date plus grace is reported
        self.assertEqual(len(model.check_i2([{"ref": "-05", "sent_on": _dt.date(2027, 5, 22), "valid_due": _dt.date(2027, 5, 21), "paused": False}])), 1)


class Round27Units(wp13._FollowupBase):
    """FIX161 (round 27, model first), RED on 609a3fd: the unit shapes of Q3 (equal dates) and Q4 (a readdressed erasure letter, or a
    ``withdraw_consent`` letter by hand, within two days of an access readdress), from the review's ``scratch_d2.py`` (read before use).
    Flipped in FIX163 (RED at 609a3fd, where one date of the two was held back): each test asserts that BOTH dates are reminded, one per
    request-date at any run spacing, as in v0.3.1."""

    def _step(self, day):
        os.environ["BR_TODAY"] = day
        return followup.step(self._ctx())

    def _letter(self, kind, ref, receipt, parent=wp13.ACCESS_REF):
        letter = self._request(self.case, kind, ref, parent, receipt=receipt)
        self.conn.execute("UPDATE requests SET sent_at = ? WHERE id = ?", (receipt + "T10:00:00Z", letter["id"]))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0], _dt.date.fromisoformat(receipt))
        return self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0]

    def _refs(self):
        return sorted(r["parent_ref"] for r in self._requests("reminder"))

    def _two(self, first, second, days):
        """Two requests whose dates are the letters' (the access letter's own row is cancelled), the runs of *days*; the reminded refs."""
        self.conn.execute("UPDATE deadlines SET status = 'cancelled' WHERE id = ?", (self.deadline,))
        for day in days:
            self._step(day)
        return self._refs()

    def test_q3_s1_equal_dates_erasure_letter_first_are_each_reminded_since_fix163(self):
        e = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")
        r = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-19")
        got = self._two(e, r, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([e["ref"], r["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q3_s2_equal_dates_readdress_first_are_each_reminded_since_fix163(self):
        r = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-19")
        e = self._letter("erasure_objection", "BR-ABCDEFGH-03", "2027-04-19")
        got = self._two(r, e, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([e["ref"], r["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q3_s5_equal_dates_with_a_run_every_day_are_each_reminded_since_fix163(self):
        e = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")
        r = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-19")
        got = self._two(e, r, [f"2027-05-{d}" for d in range(20, 28)])
        self.assertEqual(got, sorted([e["ref"], r["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q4_s3_a_readdressed_erasure_letter_and_an_access_readdress_two_days_apart_are_each_reminded_since_fix163(self):
        e = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-15")
        r1 = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-19", e["ref"])  # the erasure request, readdressed: 05-19
        r2 = self._letter("readdress", "BR-ABCDEFGH-04", "2027-04-21")  # the access request, readdressed: 05-21
        got = self._two(r1, r2, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([r1["ref"], r2["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q4_s6_a_withdraw_consent_letter_by_hand_then_an_access_readdress_two_days_later_are_each_reminded_since_fix163(self):
        w = self._letter("withdraw_consent", "BR-ABCDEFGH-02", "2027-04-19")  # a letter by hand (tasks letter), date 05-19
        r = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21")  # the access request, readdressed: 05-21
        got = self._two(w, r, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([w["ref"], r["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q4_s7_an_access_readdress_then_a_withdraw_consent_letter_by_hand_two_days_later_are_each_reminded_since_fix163(self):
        r = self._letter("readdress", "BR-ABCDEFGH-02", "2027-04-19")  # 05-19
        w = self._letter("withdraw_consent", "BR-ABCDEFGH-03", "2027-04-21")  # 05-21
        got = self._two(r, w, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([w["ref"], r["ref"]]))  # FIX163: both dates are reminded, as in v0.3.1

    def test_q3_a_letter_by_hand_and_an_access_readdress_of_the_same_day_are_each_reminded_since_fix163(self):
        # the same rule for the other letter by hand (objection_dm): its own request, so its equal date is not covered by the readdress's reminder
        o = self._letter("objection_dm", "BR-ABCDEFGH-02", "2027-04-19")
        r = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-19")
        got = self._two(o, r, ("2027-05-26", "2027-05-27"))
        self.assertEqual(got, sorted([o["ref"], r["ref"]]))

    def test_controls_an_erasure_letter_and_its_own_readdress_and_two_dates_two_days_apart_are_unchanged(self):
        # clean at 609a3fd and after FIX163 (the control of Q3 and Q4): the readdress of the erasure letter is ONE request, so one
        # reminder, on the readdress (an erasure letter with an access readdress two days later is two requests: wp13's D2 test)
        e = self._letter("erasure_objection", "BR-ABCDEFGH-02", "2027-04-19")
        r1 = self._letter("readdress", "BR-ABCDEFGH-03", "2027-04-21", e["ref"])
        self.assertEqual(self._two(e, r1, ("2027-05-26", "2027-05-27")), [r1["ref"]])


class Round28(wp13._FollowupBase):
    """FIX166 (round 28, S3): the hold note says "its id_wall letter was cancelled above" only when that id_wall letter's own ref is
    in the "Letters not yet sent were cancelled" line above it, not whenever the case has some cancelled id_wall letter and the
    line lists another letter (a letter by hand)."""

    SAID = "its id_wall letter was cancelled above"

    def _planned(self, kind, ref):
        letter = self._request(self.case, kind, ref, wp13.ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = 'planned' WHERE id = ?", (letter["id"],))

    def _correct(self, pk, cls):
        from brokerrights import classify
        with db.transaction(self.conn):
            return classify.set_class(self.conn, pk, cls)

    def _note(self):
        (task,) = self._rows("SELECT * FROM human_tasks WHERE kind = 'review_reply' AND task_key = 'hold' AND status = 'open'")
        return json.loads(task["payload_json"])["note"]

    def _id_request_corrected_then_a_letter_by_hand_cancelled(self, more_info_task):
        """The review's shape: an id_request reply handled, the person corrects it (this cancels the id_wall letter -02), orders a
        letter by hand (-03), and a second correction cancels that one."""
        pk = self._msg("id_request")
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))
        self._planned("id_wall_reply", "BR-ABCDEFGH-02")
        self._correct(pk, "acknowledged")
        self.assertEqual(self._rows("SELECT state FROM requests WHERE ref = 'BR-ABCDEFGH-02'")[0]["state"], "cancelled")
        if more_info_task:
            case = self._rows("SELECT * FROM cases")[0]
            followup._open_task(self.conn, "more_info", case, "", {"paused_from": "2027-04-08", "note": "answer the broker"})
            now = util.utcnow_iso()  # FIX174: the pause the task answers is a response date that really stands paused
            self.conn.execute("INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, paused_from, status, created_at, updated_at) "
                              "VALUES (?, ?, 'extended_response', '2027-04-05', '2027-06-07', 'L03;E05', '2027-04-08', 'open', ?, ?)",
                              (int(case["id"]), int(self.request["id"]), now, now))
        self._planned("objection_dm", "BR-ABCDEFGH-03")
        self._correct(pk, "extension")
        self.assertEqual(self._rows("SELECT state FROM requests WHERE ref = 'BR-ABCDEFGH-03'")[0]["state"], "cancelled")
        return self._note()

    def test_s3_a_second_correction_that_cancels_only_a_letter_by_hand_does_not_name_the_id_wall_letter_without_a_more_info_task(self):
        note = self._id_request_corrected_then_a_letter_by_hand_cancelled(False)
        self.assertIn("Letters not yet sent were cancelled: BR-ABCDEFGH-03.", note)
        self.assertNotIn("BR-ABCDEFGH-02", note.split("Response dates")[0])  # the id_wall letter is not in the line above
        self.assertNotIn(self.SAID, note)

    def test_s3_a_second_correction_that_cancels_only_a_letter_by_hand_does_not_name_the_id_wall_letter_with_a_more_info_task(self):
        note = self._id_request_corrected_then_a_letter_by_hand_cancelled(True)
        self.assertIn("Letters not yet sent were cancelled: BR-ABCDEFGH-03.", note)
        self.assertNotIn(self.SAID, note)
        self.assertIn("the pause it took stays until its more_info task is answered", note)  # the rest of the sentence stays

    def _one_correction_cancels_the_id_wall_letter_and_a_letter_by_hand(self, more_info_task):
        pk = self._msg("id_request")
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))
        self._planned("id_wall_reply", "BR-ABCDEFGH-02")
        self._planned("objection_dm", "BR-ABCDEFGH-03")
        if more_info_task:
            case = self._rows("SELECT * FROM cases")[0]
            followup._open_task(self.conn, "more_info", case, "", {"paused_from": "2027-04-08", "note": "answer the broker"})
            now = util.utcnow_iso()  # FIX174: the pause the task answers is a response date that really stands paused
            self.conn.execute("INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, paused_from, status, created_at, updated_at) "
                              "VALUES (?, ?, 'extended_response', '2027-04-05', '2027-06-07', 'L03;E05', '2027-04-08', 'open', ?, ?)",
                              (int(case["id"]), int(self.request["id"]), now, now))
        self._correct(pk, "acknowledged")
        return self._note()

    def test_s3_positive_the_id_wall_letter_in_the_line_above_keeps_the_sentence_without_a_more_info_task(self):
        note = self._one_correction_cancels_the_id_wall_letter_and_a_letter_by_hand(False)
        self.assertIn("Letters not yet sent were cancelled: BR-ABCDEFGH-02, BR-ABCDEFGH-03.", note)
        self.assertIn("What the earlier handling left: " + self.SAID + ".", note)

    def test_s3_positive_the_id_wall_letter_in_the_line_above_keeps_the_sentence_with_a_more_info_task(self):
        note = self._one_correction_cancels_the_id_wall_letter_and_a_letter_by_hand(True)
        self.assertIn("Letters not yet sent were cancelled: BR-ABCDEFGH-02, BR-ABCDEFGH-03.", note)
        self.assertIn("What the earlier handling left: " + self.SAID + "; the pause it took stays until its more_info task is answered", note)

    def test_s1_a_readdress_whose_date_equals_the_extended_date_of_the_reminded_access_letter_is_reminded_on_its_own(self):
        """FIX167 (round 28, S1), the killer of mutant R23N: the root access letter was reminded for its first date, an extension then gave
        it a live row dated D, and a readdress made after it has its own date D.  The reminder of the root chases the first date, not D, so the
        readdress is reminded too (one reminder per request-date).  Without the ``parent == root`` skip of ``_date_reminded`` the live row of the
        root would read as "D is reminded already" and the readdress would get none."""
        def step(day):
            os.environ["BR_TODAY"] = day
            return followup.step(self._ctx())
        step("2027-04-20")  # past the first date (04-05) plus the grace: the access letter is reminded
        self.assertEqual([r["parent_ref"] for r in self._requests("reminder")], [wp13.ACCESS_REF])
        now = util.utcnow_iso()
        self.conn.execute(  # the extension: a live row of the root, lower id than the readdress's row
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, created_at, updated_at) "
            "VALUES (?, ?, 'extended_response', '2027-04-05', '2027-06-07', 'L03;E03', 'open', ?, ?)",
            (int(self.case["id"]), int(self.request["id"]), now, now))
        letter = self._request(self.case, "readdress", "BR-ABCDEFGH-09", wp13.ACCESS_REF, receipt="2027-05-06")
        self.conn.execute("UPDATE requests SET sent_at = '2027-05-06T10:00:00Z' WHERE id = ?", (letter["id"],))
        mailer._open_deadline(self.conn, self._rows("SELECT * FROM requests WHERE id = ?", letter["id"])[0], _dt.date(2027, 5, 6))
        own = self._rows("SELECT due_date FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'", letter["id"])[0]["due_date"]
        self.assertEqual(own, "2027-06-07")  # the readdress's own date equals the root's extended date
        step("2027-06-11")
        self.assertEqual(sorted(r["parent_ref"] for r in self._requests("reminder")), sorted([wp13.ACCESS_REF, letter["ref"]]))


class Round29(unittest.TestCase):
    """FIX169 (round 29, T3): a letter refused on every allowed attempt keeps its dead_address task open until the person has
    closed the case, so the case is never left with nothing open and the letter never sent.  Each test drives the real functions
    behind the commands in a model home (loopback SMTP), from the shapes of the review (kn28.py: tempfail_first, id_3tempfail_done,
    rem_3tempfail_done, era_3tempfail_done)."""

    RUN = ("run_real",)
    WEEK = [("time", 7), RUN]
    SHAPES = {
        "access": (["tempfail"], [RUN] + WEEK * 4, "access"),
        "reminder": (["pt-people"], [RUN, ("time", 34), ("mailbox_down", 0), RUN] + WEEK * 4, "reminder"),
        "erasure": (["pt-people"], [RUN, ("mailbox_down", 0), ("time", 1), ("reply", 0, "data_provided", "linked"), RUN] + WEEK * 4,
                    "erasure_objection"),
        "id_answer": (["pt-people"], [RUN, ("mailbox_down", 0), ("reply", 0, "id_request", "linked"), RUN] + WEEK * 4,
                      "id_wall_reply"),
    }

    def _play(self, shape, person):
        """Run the shape up to the stuck state, call *person(runner, log)* there, and keep what each later step saw."""
        slugs, events, _kind = self.SHAPES[shape]
        last = len(events) - 1
        log = {"after": []}

        def probe(runner, step, event):
            if step == last:
                person(runner, log)
            elif step > last and "case" in log:
                log["after"].append(self._counts(runner, log["case"]))

        found = model.play(slugs, events, probe, False)
        return log, found

    @staticmethod
    def _counts(runner, case_ref):
        conn = runner._conn()
        try:
            return (conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM human_tasks WHERE status = 'open'").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM deadlines").fetchone()[0], len(runner.server.messages),
                    conn.execute("SELECT stage FROM cases WHERE ref = ?", (case_ref,)).fetchone()[0])
        finally:
            conn.close()

    @staticmethod
    def _stuck_task(conn):
        return conn.execute("SELECT t.*, c.ref AS case_ref FROM human_tasks t JOIN cases c ON c.id = t.case_id "
                            "WHERE t.kind = 'dead_address' AND t.status = 'open' ORDER BY t.id").fetchone()

    def _person_closes_the_case(self, runner, log):
        import types
        from brokerrights import config, health, tasks
        from brokerrights.errors import UsageError
        conn = runner._conn()
        try:
            task = self._stuck_task(conn)
            letter = conn.execute("SELECT * FROM requests WHERE ref = ?", (task["task_key"],)).fetchone()
            log["case"], log["letter"] = task["case_ref"], dict(letter)
            log["list"] = tasks._task_summary(conn, task, runner.day)["done_command"]
            for name, act in (("done", lambda: tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)),
                              ("dismiss", lambda: tasks.dismiss(conn, int(task["id"]), "fixed the address"))):
                try:
                    act()
                    log[name] = None
                except UsageError as exc:
                    log[name] = str(exc)
            if log["done"] is None or log["dismiss"] is None:
                return  # accepted: the caller's assertions say so
            log["open_after_refusals"] = conn.execute("SELECT status FROM human_tasks WHERE id = ?", (task["id"],)).fetchone()[0]
            log["health_before"] = {f["code"] for f in health.check(conn, config.load_config())}
        finally:
            conn.close()
        args = types.SimpleNamespace(ref=log["case"], reason="the owner wrote to the broker", json=True)
        with helpers.human_gate_passes(), contextlib.redirect_stdout(io.StringIO()) as out:
            log["show"] = followup.cmd_cases_show(types.SimpleNamespace(ref=log["case"], reply=False, json=True))
            followup.cmd_cases_close(args)
        conn = runner._conn()
        try:
            try:
                log["done_after_close"] = tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)["status"]
            except UsageError as exc:
                log["done_after_close"] = f"refused: {exc}"
            log["open_tasks"] = conn.execute("SELECT COUNT(*) FROM human_tasks WHERE status = 'open'").fetchone()[0]
            log["stage"] = conn.execute("SELECT stage FROM cases WHERE ref = ?", (log["case"],)).fetchone()[0]
            log["health_after"] = {f["code"] for f in health.check(conn, config.load_config())}
        finally:
            conn.close()
        log["final"] = self._counts(runner, log["case"])
        log["after"].append(log["final"])

    def _check_one_kind(self, shape):
        log, found = self._play(shape, self._person_closes_the_case)
        kind = self.SHAPES[shape][2]
        self.assertEqual((log["letter"]["kind"], log["letter"]["state"], log["letter"]["attempts"]), (kind, "failed", 3))
        for name in ("done", "dismiss"):  # both are refused, in plain words that name the letter, the case and the way out
            message = log[name]
            self.assertIsNotNone(message, f"tasks {name} was accepted on a letter that never left")
            self.assertIn(f"letter {log['letter']['ref']} ({kind}) was NOT sent", message)
            self.assertIn("the program will not send it", message)
            self.assertIn("write to the broker yourself", message)
            self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", message)
            self.assertIn("after that this task can be closed", message)
            # R35: real runs reached the follow-up step after the letter got stuck, so the program itself says closing is safe
            self.assertIn("a real run of the program reached the follow-up step after this case last changed", message)
            self.assertLess(message.index("reached the follow-up step"), message.index("cases close"), message)
        self.assertEqual(log["open_after_refusals"], "open")
        task_id = log["list"].rsplit(" ", 1)[1]
        # R33: the line starts with this task's own retry (no other task is open here), never with cases close
        self.assertIn(f"python -m brokerrights tasks done {task_id}  # letter {log['letter']['ref']} ({kind}) "
                      "was NOT sent", log["list"])
        self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", log["list"])
        self.assertTrue(log["list"].endswith(": python -m brokerrights tasks done " + task_id))
        self.assertNotIn("|", log["list"])
        self.assertIn(log["letter"]["ref"], json.dumps(log["show"], default=str))  # cases show names the letter
        self.assertEqual(log["done_after_close"], "done")
        self.assertEqual(log["open_tasks"], 0)
        self.assertTrue(log["stage"].startswith("closed"), log["stage"])
        self.assertLessEqual(log["health_after"], log["health_before"])  # no new finding
        self.assertTrue(log["after"] and all(row == log["final"] for row in log["after"]),
                        "a later run changed the closed case: " + str(log["after"]))  # no new task, letter, date or mail
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")

    def test_t3_a_first_access_letter_refused_three_times_keeps_its_task_until_the_case_is_closed(self):
        self._check_one_kind("access")

    def test_t3_a_reminder_refused_three_times_keeps_its_task_until_the_case_is_closed(self):
        self._check_one_kind("reminder")

    def test_t3_an_erasure_letter_refused_three_times_keeps_its_task_until_the_case_is_closed(self):
        self._check_one_kind("erasure")

    def test_t3_an_id_answer_refused_three_times_keeps_its_task_until_the_case_is_closed(self):
        self._check_one_kind("id_answer")

    def _person_tries(self, runner, log):
        """The cases in which the task is NOT the only trace of a letter that never left: each is closed as before."""
        from brokerrights import tasks
        conn = runner._conn()
        try:
            task = self._stuck_task(conn)
            log["case"] = task["case_ref"]
            letter = conn.execute("SELECT * FROM requests WHERE ref = ?", (task["task_key"],)).fetchone()
            case_id = int(task["case_id"])
            stage = conn.execute("SELECT stage FROM cases WHERE id = ?", (case_id,)).fetchone()[0]

            def closes(name, undo_sql, undo_args=()):
                """Change the row as the case needs, close the task, then put the task back open."""
                conn.execute(undo_sql, undo_args)
                conn.commit()
                try:
                    log[name] = tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)["status"]
                except Exception as exc:  # noqa: BLE001 - the refusal is what the test records
                    log[name] = f"refused: {exc}"
                conn.execute("UPDATE human_tasks SET status = 'open', decision_json = NULL, done_at = NULL WHERE id = ?",
                             (task["id"],))
                conn.execute("UPDATE requests SET state = ?, attempts = ?, state_reason = ? WHERE id = ?",
                             (letter["state"], letter["attempts"], letter["state_reason"], letter["id"]))
                conn.execute("UPDATE cases SET held_at = NULL, stage = ? WHERE id = ?", (stage, case_id))
                conn.commit()

            closes("held", "UPDATE cases SET held_at = ? WHERE id = ?", (util.utcnow_iso(), case_id))
            closes("closed", "UPDATE cases SET stage = 'closed_by_human' WHERE id = ?", (case_id,))
            closes("fewer_attempts", "UPDATE requests SET attempts = 2 WHERE id = ?", (letter["id"],))
            closes("not_tempfail", "UPDATE requests SET state_reason = 'smtp 550' WHERE id = ?", (letter["id"],))
            closes("cancelled", "UPDATE requests SET state = 'cancelled' WHERE id = ?", (letter["id"],))
            closes("sent", "UPDATE requests SET state = 'sent' WHERE id = ?", (letter["id"],))
            # a task of the same kind about a dead address (heal.py: keyed on the contact id) is not about a letter at all
            other = tasks.open_task(conn, "dead_address", case_id=case_id, broker_id=task["broker_id"], key="999",
                                    payload={"contact_id": 999, "value": "old@example.net", "reason": "dns"})
            log["bounce"] = tasks.done(conn, other, outcome="address fixed", today=runner.day)["status"]
            other = tasks.open_task(conn, "dead_address", case_id=case_id, broker_id=task["broker_id"], key="998",
                                    payload={"contact_id": 998, "value": "old2@example.net", "reason": "dns"})
            log["bounce_dismissed"] = tasks.dismiss(conn, other, "not needed")["status"]
            conn.commit()
        finally:
            conn.close()

    def test_t3_a_held_case_a_cancelled_letter_and_a_hard_bounce_task_close_as_before(self):
        log, _found = self._play("access", self._person_tries)
        for name in ("held", "closed", "fewer_attempts", "not_tempfail", "cancelled", "sent", "bounce", "bounce_dismissed"):
            self.assertNotIn("refused", str(log[name]), f"{name}: {log[name]}")
        self.assertEqual(log["bounce"], "done")
        self.assertEqual(log["bounce_dismissed"], "dismissed")

    def test_t3_cases_cancel_pending_ends_the_stuck_state_without_closing_the_case(self):
        import types
        from brokerrights import tasks

        def person(runner, log):
            conn = runner._conn()
            try:
                task = self._stuck_task(conn)
                log["case"] = task["case_ref"]
                with helpers.human_gate_passes(), contextlib.redirect_stdout(io.StringIO()):
                    followup.cmd_cases_cancel_pending(types.SimpleNamespace(ref=task["case_ref"], json=True))
                log["done"] = tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)["status"]
            finally:
                conn.close()

        log, _found = self._play("access", person)
        self.assertEqual(log["done"], "done")

    def test_t3_the_drain_step_leaves_the_stuck_task_open_and_i11_holds(self):
        # the model's person (``dead_done``) tries ``tasks done`` on every dead_address task of a letter; a refusal is legal.
        # Without the product's refusal the task closes, nothing follows the case and I11 fires (seeds: logs/round29-red.md)
        slugs, events, _kind = self.SHAPES["access"]
        self.assertEqual([e for e in model.DRAIN if e[0] == "dead_done"], [("dead_done",)] * 6)
        seen = {}

        def probe(runner, step, event):
            if step == len(events) + 2:  # the first drain round: enable_all, time, dead_done
                conn = runner._conn()
                try:
                    seen["open"] = conn.execute("SELECT COUNT(*) FROM human_tasks WHERE kind = 'dead_address' "
                                                "AND status = 'open'").fetchone()[0]
                    seen["refused"] = dict(runner.refused)
                finally:
                    conn.close()

        found = model.play(slugs, events, probe, False)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(seen["open"], 1)  # the refused done left the stuck task open
        self.assertNotIn("dead_done", seen["refused"])  # and a legal refusal is not one R1 counts


class Round29Stands(wp13._FollowupBase):
    """FIX170 (round 29, T1): the hold note says what the earlier handling left only when the database holds it (logs/round29-stands.md).
    Each test that changes a sentence is red on ab62aca; the positive tests keep the sentence where it is true."""

    def _fresh(self):
        return self._rows("SELECT * FROM cases")[0]

    def _stands(self, previous, cancelled=()):
        return followup._stands(self.conn, self._fresh(), previous, list(cancelled))

    def _planned(self, kind, ref, state="planned"):
        letter = self._request(self.case, kind, ref, wp13.ACCESS_REF)
        self.conn.execute("UPDATE requests SET state = ? WHERE id = ?", (state, letter["id"]))

    def _more_info(self, payload):
        followup._open_task(self.conn, "more_info", self._fresh(), "", payload)

    def _pack(self, reason):
        self.conn.execute("INSERT INTO authorities (code, country, name, website, languages_json, source_urls_json, checked_on) "
                          "VALUES ('PT', 'PT', 'Authority', 'https://authority.example', '[]', '[]', '2027-01-01')")
        self.conn.execute("INSERT INTO complaints (case_id, authority_code, reason, pack_dir, pack_sha256, status, created_at) "
                          "VALUES (?, 'PT', ?, 'x', 'x', 'ready', ?)", (int(self.case["id"]), reason, util.utcnow_iso()))

    def _extended(self, status):
        now = util.utcnow_iso()
        self.conn.execute("INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, created_at, updated_at) "
                          "VALUES (?, ?, 'extended_response', '2027-04-05', '2027-06-07', 'L03;E05', ?, ?, ?)",
                          (int(self.case["id"]), int(self.request["id"]), status, now, now))

    # refused
    def test_t1_refused_with_no_refusal_incident_says_nothing(self):
        self.assertEqual(self._stands("refused"), "")

    def test_t1_refused_with_an_incident_and_no_pack_does_not_say_a_pack_stays(self):
        followup._incident(self.conn, self._fresh(), "refusal", None, {})
        self.assertEqual(self._stands("refused"), "the refusal incident stays")

    def test_t1_refused_with_an_incident_and_a_pack_keeps_the_sentence(self):
        followup._incident(self.conn, self._fresh(), "refusal", None, {})
        self._pack("refusal")
        self.assertEqual(self._stands("refused"), "the refusal incident and its complaint pack stay")
        self.conn.execute("UPDATE complaints SET status = 'withdrawn'")  # a withdrawn pack is not one that stays
        self.assertEqual(self._stands("refused"), "the refusal incident stays")

    def _paused(self, kind="statutory_response", status="open"):
        """R30, U5: a response date of the case that stands paused. It is the deadline row that _extended inserts (same
        INSERT, same case), given this kind and paused_from='2027-04-08'."""
        self._extended(status)
        self.conn.execute("UPDATE deadlines SET kind = ?, paused_from = '2027-04-08' "
                          "WHERE rowid = (SELECT MAX(rowid) FROM deadlines)", (kind,))

    def _dismiss_more_info(self):
        self.conn.execute("UPDATE human_tasks SET status = 'dismissed' WHERE case_id = ? AND kind = 'more_info'",
                          (int(self.case["id"]),))

    # more_info_request, rewritten for R30 (the paused date is the fact, not the task payload)
    def test_t1_more_info_with_no_open_task_says_nothing(self):
        # no paused response date and no open more_info task: nothing stands
        self.assertEqual(self._stands("more_info_request"), "")

    def test_t1_more_info_task_without_a_pause_does_not_say_a_pause_stays(self):
        self._more_info({"note": "answer the broker"})  # no open response date stands paused
        self.assertEqual(self._stands("more_info_request"), "its more_info task stays open until it is answered")

    def test_t1_more_info_task_with_its_pause_keeps_the_sentence(self):
        self._paused()
        self._more_info({"paused_from": "2027-04-08", "note": "answer the broker"})
        self.assertEqual(self._stands("more_info_request"), "the pause it took stays until its more_info task is answered")

    # id_request, open more_info task
    def test_t1_id_request_task_without_a_pause_does_not_say_a_pause_stays(self):
        self._more_info({"note": "answer the broker"})  # no open response date stands paused
        said = self._stands("id_request")
        self.assertTrue(said.startswith("its more_info task stays open until it is answered (tasks done on it"), said)
        self.assertNotIn("the pause it took", said)

    # R30, U3: a live id_wall letter
    def test_u3_sent_id_wall_letter_without_a_paused_date_says_only_the_letter(self):
        self._planned("id_wall_reply", "W-301", state="sent")
        said = self._stands("id_request")
        self.assertEqual(said, "its id_wall letter stays")
        self.assertNotIn("pause", said)

    def test_u3_sent_id_wall_letter_with_a_paused_date_keeps_the_full_sentence(self):
        self._paused()
        self._planned("id_wall_reply", "W-301", state="sent")
        self.assertEqual(self._stands("id_request"), "the pause it took and the id_wall letter stay")

    def test_u3_send_unknown_id_wall_letter_keeps_the_full_sentence(self):
        # note_letter_not_sent rewrites exactly this sentence, so it is kept in full
        self._planned("id_wall_reply", "W-301", state="send_unknown")
        self.assertEqual(self._stands("id_request"), "the pause it took and the id_wall letter stay")

    # R30, U5: more_info_request
    def test_u5_more_info_pause_with_a_dismissed_task_claims_no_task(self):
        self._paused()
        self._more_info({"paused_from": "2027-04-08", "note": "answer the broker"})
        self._dismiss_more_info()
        said = self._stands("more_info_request")
        self.assertEqual(said, "the pause it took stays; no open more_info task restarts it")
        self.assertNotIn("until its more_info task", said)

    def test_u5_more_info_pause_without_a_task(self):
        self._paused()
        self.assertEqual(self._stands("more_info_request"), "the pause it took stays; no open more_info task restarts it")

    def test_u5_more_info_pause_on_an_extended_date(self):
        self._paused("extended_response")
        self._more_info({"note": "answer the broker"})
        self.assertEqual(self._stands("more_info_request"), "the pause it took stays until its more_info task is answered")

    def test_u5_more_info_task_without_paused_from_mentions_the_pause(self):
        self._paused()
        self._more_info({"note": "answer the broker"})  # opened before the pause: no paused_from in its payload
        self.assertEqual(self._stands("more_info_request"), "the pause it took stays until its more_info task is answered")

    def test_u5_more_info_payload_pause_without_a_paused_date_says_no_pause(self):
        self._more_info({"paused_from": "2027-04-08", "note": "answer the broker"})  # the payload is no longer the fact
        said = self._stands("more_info_request")
        self.assertEqual(said, "its more_info task stays open until it is answered")
        self.assertNotIn("pause", said)

    def test_u5_open_unpaused_date_is_not_a_pause(self):
        self._extended("open")  # an open response date with no paused_from
        self._more_info({"note": "answer the broker"})
        self.assertEqual(self._stands("more_info_request"), "its more_info task stays open until it is answered")

    def test_u5_paused_date_no_longer_open_is_not_a_pause(self):
        self._paused(status="cancelled")
        self._more_info({"note": "answer the broker"})
        self.assertEqual(self._stands("more_info_request"), "its more_info task stays open until it is answered")

    # R30, U5: id_request with no live id_wall letter
    def test_u5_id_request_task_without_paused_from_mentions_the_pause(self):
        self._paused()
        self._more_info({"note": "answer the broker"})
        self.assertEqual(self._stands("id_request"),
                         "the pause it took stays until its more_info task is answered"
                         " (tasks done on it, once you have answered the broker's ID demand)")

    def test_u5_id_request_payload_pause_without_a_paused_date_says_no_pause(self):
        self._more_info({"paused_from": "2027-04-08", "note": "answer the broker"})
        said = self._stands("id_request")
        self.assertEqual(said, "its more_info task stays open until it is answered"
                               " (tasks done on it, once you have answered the broker's ID demand)")
        self.assertNotIn("pause", said)

    def test_u5_id_request_pause_without_a_task(self):
        self._paused()
        self.assertEqual(self._stands("id_request"), "the pause it took stays; no open more_info task restarts it")

    def test_u5_id_request_pause_after_a_cancelled_letter(self):
        self._paused()
        self._planned("id_wall_reply", "W-302", state="cancelled")
        self.assertEqual(self._stands("id_request", cancelled=("W-302",)),
                         "its id_wall letter was cancelled above; the pause it took stays; no open more_info task restarts it")

    # extension
    def test_t1_extension_that_opened_no_extended_date_says_nothing(self):
        self.assertEqual(self._stands("extension"), "")
        self._extended("cancelled")
        self.assertEqual(self._stands("extension"), "")

    def test_t1_extension_with_its_extended_date_keeps_the_sentence(self):
        self._extended("open")
        self.assertEqual(self._stands("extension"), "the extended response date it opened stays")

    # no_data, erasure_confirmed
    def test_t1_no_data_and_erasure_confirmed_do_not_say_the_case_stays_closed_while_it_is_open(self):
        for previous in ("no_data", "erasure_confirmed"):
            self.assertEqual(self._stands(previous), "", previous)

    def test_t1_no_data_and_erasure_confirmed_say_it_stays_closed_when_it_is_closed(self):
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data' WHERE id = ?", (int(self.case["id"]),))
        for previous in ("no_data", "erasure_confirmed"):
            self.assertEqual(self._stands(previous), "the case it closed stays closed", previous)

    # data_provided
    def test_t1_data_provided_does_not_say_the_erasure_letter_was_cancelled_when_only_a_letter_by_hand_was(self):
        self._planned("erasure_objection", "BR-ABCDEFGH-02", "cancelled")  # cancelled by the first correction
        self._planned("objection_dm", "BR-ABCDEFGH-03", "cancelled")  # the letter by hand the second one cancelled
        self.assertEqual(self._stands("data_provided", ["BR-ABCDEFGH-03"]), "")
        self.assertEqual(self._stands("data_provided", []), "")

    def test_t1_data_provided_says_the_erasure_letter_was_cancelled_when_it_is_in_the_line_above_and_names_a_route_that_exists(self):
        self._planned("erasure_objection", "BR-ABCDEFGH-02", "cancelled")
        said = self._stands("data_provided", ["BR-ABCDEFGH-02"])
        self.assertEqual(said, "the erasure letter it planned was cancelled above; write one outside the tool if it is still wanted")
        self.assertNotIn("by hand", said)  # no command plans an erasure letter: tasks letter makes only objection_dm and withdraw_consent

    def test_t1_data_provided_with_a_live_erasure_letter_keeps_the_sentence(self):
        self._planned("erasure_objection", "BR-ABCDEFGH-02")
        self.assertEqual(self._stands("data_provided"), "the erasure letter it planned stays")

    def test_t1_a_class_with_no_stands_key_says_nothing(self):
        for previous in ("use_form", "verify_link", "moved", "unknown", "acknowledged"):
            self.assertEqual(self._stands(previous, ["BR-ABCDEFGH-02"]), "", previous)

    def test_t1_the_review_repro_a_data_reply_a_letter_by_hand_and_a_second_correction(self):
        from brokerrights import classify
        pk = self._msg("data_provided")
        self.conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (util.utcnow_iso(), pk))
        self._planned("erasure_objection", "BR-ABCDEFGH-02")
        with db.transaction(self.conn):
            classify.set_class(self.conn, pk, "acknowledged")  # cancels the erasure letter -02
        self._planned("objection_dm", "BR-ABCDEFGH-03")
        with db.transaction(self.conn):
            classify.set_class(self.conn, pk, "extension")  # cancels only the letter by hand
        (task,) = self._rows("SELECT * FROM human_tasks WHERE kind = 'review_reply' AND task_key = 'hold' AND status = 'open'")
        note = json.loads(task["payload_json"])["note"]
        self.assertIn("Letters not yet sent were cancelled: BR-ABCDEFGH-03.", note)
        self.assertNotIn("the erasure letter it planned was cancelled above", note)


class Round30(unittest.TestCase):
    """FIX172 (round 30, U1): the dead_address task of a letter refused on every allowed attempt is held open only while nothing
    else of the program's follows the case (another letter waiting to go, an open unpaused response or reminder date, a ready
    complaint pack).  When something follows, `tasks done` and `tasks dismiss` close the task as in v0.3.1 and the case runs on;
    when nothing follows, the T3 refusal of round 29 stays.  Real functions behind the commands, model home, loopback SMTP."""

    RUN = ("run_real",)
    W = [("time", 7), RUN]
    D = [("time", 1), RUN]
    AFTER_REPAIR = [("time", 1), ("reply", 0, "data_provided", "linked"), RUN] + D
    TAIL = D  # one more day after the person's act: nothing may be sent or dated again
    SHAPES = {
        # name: (slugs, events up to the stuck state, events after the person repaired the address or None, stuck letter kind)
        "rem_data_provided": (["pt-people"], [RUN, ("time", 34), ("mailbox_down", 0), RUN] + W * 4, AFTER_REPAIR, "reminder"),
        "id_data_provided": (["pt-people"], [RUN, ("mailbox_down", 0), ("reply", 0, "id_request", "linked"), RUN] + W * 4,
                             AFTER_REPAIR, "id_wall_reply"),
        "hand3": (["pt-people"], [RUN, ("time", 3), ("reply", 0, "use_form", "linked"), RUN, ("mailbox_down", 0),
                                  ("tasks_letter", 0), RUN] + W * 4, None, "objection_dm"),
    }
    FOLLOWS_EXPECTED = {
        # label: (tasks._something_follows(...), tasks._stuck_letter(...) is not None)
        "nothing": (False, True),
        "another letter drafted": (True, False),
        "another letter failed on tempfail with attempts left": (True, False),
        "another letter failed on tempfail with every attempt used": (False, True),
        "another letter failed on a hard bounce with attempts left": (False, True),
        "open statutory_response date": (True, False),
        "open statutory_response date, paused": (False, True),
        "open reminder_window date": (True, False),
        "ready complaint pack": (True, False),
        "complaint pack filed_by_human": (False, True),
        "another open task only": (False, True),
        "nothing, after every undo": (False, True),
    }

    # ----- shared helpers -------------------------------------------------------------------------------------------------

    def _play(self, slugs, events, acts):
        """Play *events*; after each step named in *acts* call acts[step](runner, log); after the last act keep the counts
        every later step saw in log['later']."""
        log = {"later": []}
        last_act = max(acts)

        def probe(runner, step, event):
            if step in acts:
                acts[step](runner, log)
            elif last_act < step < len(events) and "case_id" in log:  # the events only: the time drain after them sends on its own
                log["later"].append(self._counts(runner))

        found = model.play(slugs, list(events), probe, False)
        return log, found

    @staticmethod
    def _counts(runner, conn=None):
        """(letters, dates, messages) of the model home."""
        own = conn is None
        conn = runner._conn() if own else conn
        try:
            return (conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM deadlines").fetchone()[0], len(runner.server.messages))
        finally:
            if own:
                conn.close()

    @staticmethod
    def _insert(conn, table, values, day, *sources):
        """Insert one row of *table*: *values* as given; every other NOT NULL column without a default is copied from the first
        of *sources* (dicts) that has a value for it, else gets a neutral invented value (0, the model date, or 'u1-test').
        Returns the rowid.  Nothing here names a person."""
        row = dict(values)
        for info in conn.execute(f"PRAGMA table_info({table})").fetchall():
            name, ctype, notnull, default, pk = info[1], str(info[2] or "").upper(), info[3], info[4], info[5]
            if name in row or pk or not notnull or default is not None:
                continue
            for source in sources:
                if source.get(name) is not None:
                    row[name] = source[name]
                    break
            else:
                if any(t in ctype for t in ("INT", "REAL", "NUM")):
                    row[name] = 0
                elif name.endswith(("_on", "_at", "date", "day")):
                    row[name] = str(day)
                else:
                    row[name] = "u1-test"
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        return conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(row.values())).lastrowid

    def _repair(self, runner, log):
        """The person's repair, the stand-in for the human command `brokers set-contact`: the broker's address works again."""
        conn = runner._conn()
        try:
            task = Round29._stuck_task(conn)
            log["task_at_repair"] = None if task is None else int(task["id"])
            if task is None:
                return
            broker_id = conn.execute("SELECT broker_id FROM cases WHERE id = ?", (task["case_id"],)).fetchone()[0]
            conn.execute("UPDATE broker_contacts SET value = 'privacy@pt-people.example' WHERE broker_id = ? "
                         "AND kind IN ('privacy_email','dpo_email')", (broker_id,))
            conn.commit()
        finally:
            conn.close()

    def _person(self, *actions):
        """The person's tries on the open dead_address task: each of *actions* ('done', 'dismiss') in turn, on the same state."""
        def act(runner, log):
            from brokerrights import tasks
            from brokerrights.errors import UsageError
            conn = runner._conn()
            try:
                task = Round29._stuck_task(conn)
                if task is None:
                    log["no_task"] = True
                    return
                log["task"], log["case"], log["case_id"] = int(task["id"]), task["case_ref"], int(task["case_id"])
                log["letter"] = dict(conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?",
                                                  (task["case_id"], task["task_key"])).fetchone())
                log["before"] = self._counts(runner, conn)
                for name in actions:
                    try:
                        if name == "done":
                            log[name] = tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)["status"]
                        else:
                            tasks.dismiss(conn, int(task["id"]), "fixed the address")
                            log[name] = "accepted"
                    except UsageError as exc:
                        log[name] = f"refused: {exc}"
                conn.commit()
                log["status"] = conn.execute("SELECT status FROM human_tasks WHERE id = ?", (task["id"],)).fetchone()[0]
                log["after_act"] = self._counts(runner, conn)
                log["stage"] = conn.execute("SELECT stage FROM cases WHERE id = ?", (task["case_id"],)).fetchone()[0]
                log["erasure_letters"] = conn.execute("SELECT COUNT(*) FROM requests WHERE case_id = ? AND kind = 'erasure_objection'",
                                                      (task["case_id"],)).fetchone()[0]
                log["open_dates"] = conn.execute(
                    "SELECT COUNT(*) FROM deadlines WHERE case_id = ? AND status = 'open' AND paused_from IS NULL "
                    "AND kind IN ('statutory_response', 'extended_response', 'reminder_window')", (task["case_id"],)).fetchone()[0]
            finally:
                conn.close()
        return act

    def _check_accepted(self, shape, action):
        """Play *shape* (repairing the address when the shape says so), let the person try *action* at the end, and check the
        task closed while the case runs on, with no letter, date or mail added by the act or by the day after."""
        from brokerrights import mailer
        slugs, before, after, kind = self.SHAPES[shape]
        events = list(before) + list(after or []) + list(self.TAIL)
        acts = {len(before) + len(after or []) - 1: self._person(action)}
        if after:
            acts[len(before) - 1] = self._repair
        log, found = self._play(slugs, events, acts)
        if after:
            self.assertIsNotNone(log.get("task_at_repair"), "no dead_address task was open when the person repaired the address")
        self.assertNotIn("no_task", log, "no dead_address task was open when the person acted")
        if after:
            self.assertEqual(log["task"], log["task_at_repair"])
        letter = log["letter"]
        self.assertEqual((letter["kind"], letter["state"], int(letter["attempts"] or 0)),
                         (kind, "failed", mailer.MAX_TEMPFAIL_ATTEMPTS))
        self.assertTrue(str(letter["state_reason"] or "").startswith("tempfail"), letter["state_reason"])
        self.assertEqual(log[action], "done" if action == "done" else "accepted",
                         f"tasks {action} was refused on a case the program still follows")
        self.assertNotEqual(log["status"], "open")
        self.assertFalse(log["stage"].startswith("closed"), log["stage"])
        self.assertEqual(log["after_act"], log["before"], "the act changed letters, dates or mail")
        self.assertTrue(log["later"] and all(row == log["after_act"] for row in log["later"]),
                        "a later run added a letter, date or mail: " + str(log["later"]))
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        return log

    def _check_still_refused(self, shape):
        """A Round29 T3 shape, where nothing else follows the case: done and dismiss both stay refused."""
        slugs, events, kind = Round29.SHAPES[shape]
        log, _found = self._play(slugs, events, {len(events) - 1: self._person("done", "dismiss")})
        self.assertNotIn("no_task", log, "no dead_address task was open when the person acted")
        self.assertEqual(log["letter"]["kind"], kind)
        for name in ("done", "dismiss"):
            self.assertTrue(str(log[name]).startswith("refused: "), f"tasks {name} was accepted on a letter that never left")
            self.assertIn("was NOT sent", log[name])
        self.assertEqual(log["status"], "open")
        self.assertEqual(log["after_act"], log["before"])

    def _probe_follows(self, runner, log):
        """At the stuck state of the access shape: insert one row at a time, read the helper and the refusal, undo the row."""
        from brokerrights import mailer, tasks
        conn = runner._conn()
        try:
            task = Round29._stuck_task(conn)
            if task is None:
                log["no_task"] = True
                return
            case_id, ref = int(task["case_id"]), str(task["task_key"])
            letter = dict(conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?", (case_id, ref)).fetchone())
            case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
            own_task = dict(conn.execute("SELECT * FROM human_tasks WHERE id = ?", (task["id"],)).fetchone())
            ids = {"case_id": case_id, "request_id": letter.get("id")}
            day = runner.day
            seen = {}

            def look(label):
                seen[label] = (tasks._something_follows(conn, case_id, ref), tasks._stuck_letter(conn, task) is not None)

            def once(label, table, values, *sources):
                rowid = self._insert(conn, table, dict(values, case_id=case_id), day, ids, *sources)
                try:
                    look(label)
                finally:
                    conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))

            look("nothing")
            other = {"ref": ref + "-u1", "kind": "objection_dm", "state_reason": None, "attempts": 0}
            once("another letter drafted", "requests", dict(other, state="drafted"), letter, case)
            once("another letter failed on tempfail with attempts left", "requests",
                 dict(other, state="failed", state_reason="tempfail: 451 mailbox busy", attempts=1), letter, case)
            once("another letter failed on tempfail with every attempt used", "requests",
                 dict(other, state="failed", state_reason="tempfail: 451 mailbox busy", attempts=mailer.MAX_TEMPFAIL_ATTEMPTS),
                 letter, case)
            once("another letter failed on a hard bounce with attempts left", "requests",
                 dict(other, state="failed", state_reason="hard bounce: 550 no such mailbox", attempts=1), letter, case)
            # R31: a date of the stuck letter itself (request_id set); a date of no letter never follows (Round31A's table)
            once("open statutory_response date", "deadlines",
                 {"kind": "statutory_response", "status": "open", "paused_from": None, "request_id": letter["id"]}, letter, case)
            once("open statutory_response date, paused", "deadlines",
                 {"kind": "statutory_response", "status": "open", "paused_from": str(day), "request_id": letter["id"]},
                 letter, case)
            once("open reminder_window date", "deadlines",
                 {"kind": "reminder_window", "status": "open", "paused_from": None}, letter, case)
            self._insert(conn, "authorities", {"code": "ZZ", "country": "ZZ", "name": "Authority", "website": "https://authority.example",
                                               "languages_json": "[]", "source_urls_json": "[]", "checked_on": "2027-01-01"}, day)
            try:
                for label, status in (("ready complaint pack", "ready"), ("complaint pack filed_by_human", "filed_by_human")):
                    once(label, "complaints", {"status": status, "reason": "other", "authority_code": "ZZ"}, letter, case)
            finally:
                conn.execute("DELETE FROM authorities WHERE code = 'ZZ'")
            once("another open task only", "human_tasks",
                 {"kind": own_task["kind"], "task_key": ref + "-u1", "status": "open"}, own_task, case)
            look("nothing, after every undo")
            log["follows"] = seen
        finally:
            conn.close()  # every row was deleted above; the close also rolls back

    # ----- tests ----------------------------------------------------------------------------------------------------------

    def test_u1_something_follows_counts_only_waiting_letters_open_unpaused_dates_and_ready_packs(self):
        slugs, events, _kind = Round29.SHAPES["access"]
        log, _found = self._play(slugs, events, {len(events) - 1: self._probe_follows})
        self.assertNotIn("no_task", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertEqual(log.get("follows"), self.FOLLOWS_EXPECTED)

    def test_u1_rem_data_provided_done_closes_the_dead_address_task_while_the_erasure_date_runs(self):
        log = self._check_accepted("rem_data_provided", "done")
        self.assertEqual(log["erasure_letters"], 1, "the erasure letter was planned twice")
        self.assertGreaterEqual(log["open_dates"], 1, "the erasure letter's date is not running")

    def test_u1_id_data_provided_done_closes_the_dead_address_task_while_the_erasure_date_runs(self):
        log = self._check_accepted("id_data_provided", "done")
        self.assertEqual(log["erasure_letters"], 1, "the erasure letter was planned twice")
        self.assertGreaterEqual(log["open_dates"], 1, "the erasure letter's date is not running")

    def test_u1_hand3_done_closes_the_task_of_a_by_hand_letter_while_the_access_date_runs(self):
        self._check_accepted("hand3", "done")

    def test_u1_hand3_dismiss_closes_the_task_of_a_by_hand_letter_while_the_access_date_runs(self):
        self._check_accepted("hand3", "dismiss")

    def test_u1_a_data_reply_in_the_same_second_as_the_letter_is_no_answer_so_the_date_follows_and_done_is_accepted(self):
        """The tie (round 30): the reply is stamped in the same frozen second as the access letter, so the program does not read it
        as an answer to that letter and the access date stays open (due 2027-04-01).  Something follows, so ``done`` is accepted;
        the person then sees the date missed, a reminder tried three times, and a NEW dead_address task for the reminder."""
        events = [self.RUN, ("mailbox_down", 0), ("reply", 0, "data_provided", "linked"), self.RUN] + self.W * 4
        full = events + self.W * 8

        def end(runner, log):
            conn = runner._conn()
            try:
                log["date"] = conn.execute("SELECT status FROM deadlines WHERE kind = 'statutory_response'").fetchone()[0]
                log["reminder"] = [tuple(r) for r in conn.execute(
                    "SELECT state, attempts FROM requests WHERE kind = 'reminder'")]
                log["open_tasks"] = [tuple(r) for r in conn.execute(
                    "SELECT t.kind, r.kind FROM human_tasks t JOIN requests r ON r.ref = t.task_key WHERE t.status = 'open'")]
            finally:
                conn.close()

        log, found = self._play(["pt-people"], full, {len(events) - 1: self._person("done"), len(full) - 1: end})
        self.assertEqual(log["done"], "done")
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertEqual(log["date"], "missed")  # past 04-01 the date is marked missed ...
        self.assertEqual(log["reminder"], [("failed", 3)])  # ... a reminder is tried on three runs ...
        self.assertEqual(log["open_tasks"], [("dead_address", "reminder")])  # ... and the person gets a new task about it

    def test_u1_t3_access_with_nothing_else_following_still_refuses_done_and_dismiss(self):
        self._check_still_refused("access")

    def test_u1_t3_reminder_with_nothing_else_following_still_refuses_done_and_dismiss(self):
        self._check_still_refused("reminder")

    def test_u1_t3_erasure_with_nothing_else_following_still_refuses_done_and_dismiss(self):
        self._check_still_refused("erasure")

    def test_u1_t3_id_answer_with_nothing_else_following_still_refuses_done_and_dismiss(self):
        self._check_still_refused("id_answer")


class Round30B(unittest.TestCase):
    """FIX173 (round 30, U2): a letter the mail server rejects with a 5xx answer opens exactly one dead_address task keyed on the
    letter; nothing else moves (no stage, date, letter or mail).  Real functions in a model home, loopback SMTP; the 5xx is made by
    giving the broker's contact a local part FakeSMTP rejects (the stand-in for the human command ``brokers set-contact``)."""

    RUN = ("run_real",)
    W = [("time", 7), RUN]
    #: name: (events, index of the step that makes the 5xx, kind of the rejected letter)
    SHAPES = {
        "smtp550": ([("t_addr", "bounce"), RUN] + W * 6, 1, "access"),
        "smtp550_rem": ([RUN, ("time", 34), ("t_addr", "bounce"), RUN] + W * 10, 3, "reminder"),
        # a reply stamped in the same second as its letter is a tie and no answer (round 30): a day passes first
        "smtp550_era": ([RUN, ("t_addr", "bounce"), ("time", 1), ("reply", 0, "data_provided", "linked"), RUN] + W * 10, 4,
                        "erasure_objection"),
        "smtp550_id": ([RUN, ("t_addr", "bounce"), ("time", 1), ("reply", 0, "id_request", "linked"), RUN] + W * 10, 4,
                       "id_wall_reply"),
        "smtp550_one": ([("t_addr1", "bounce"), RUN] + W * 6, 1, "access"),
    }

    @contextlib.contextmanager
    def _bounce_events(self):
        """The test-local events ("t_addr", "bounce") (every email contact of the broker) and ("t_addr1", "bounce") (only the
        contact the first letter goes to; the other keeps working)."""
        from brokerrights import brokers
        real = model.Runner._apply

        def apply(runner, event, step):
            if event[0] not in ("t_addr", "t_addr1"):
                return real(runner, event, step)
            conn = runner._conn()
            try:
                if event[0] == "t_addr":
                    conn.execute("UPDATE broker_contacts SET value = ? WHERE broker_id = ? AND kind IN ('privacy_email', 'dpo_email')",
                                 (event[1] + "@pt-people.example", model.BROKERS["pt-people"]))
                else:
                    cid = brokers.pick_contact(conn, model.BROKERS["pt-people"])["id"]
                    conn.execute("UPDATE broker_contacts SET value = ? WHERE id = ?", (event[1] + "@pt-people.example", cid))
                conn.commit()
            finally:
                conn.close()
            return None

        with mock.patch.object(model.Runner, "_apply", apply):
            yield

    def _run(self, events, acts, slugs=("pt-people",)):
        log = {}

        def probe(runner, step, event):
            if step in acts:
                acts[step](runner, log)

        with self._bounce_events():
            found = model.play(list(slugs), list(events), probe, False)
        return log, found

    @staticmethod
    def _snap(runner):
        conn = runner._conn()
        try:
            return {"letters": [tuple(r) for r in conn.execute("SELECT ref, kind, state, state_reason, attempts FROM requests ORDER BY id")],
                    "dates": [tuple(r) for r in conn.execute("SELECT kind, status, due_date, paused_from FROM deadlines ORDER BY id")],
                    "packs": [tuple(r) for r in conn.execute("SELECT reason, status FROM complaints ORDER BY id")],
                    "mails": len(runner.server.messages),
                    "stage": [r[0] for r in conn.execute("SELECT stage FROM cases ORDER BY id")],
                    "tasks": [tuple(r) for r in conn.execute("SELECT kind, task_key, status FROM human_tasks ORDER BY id")]}
        finally:
            conn.close()

    def _check_shape(self, name):
        from brokerrights import tasks
        from brokerrights.errors import UsageError
        events, reject_step, kind = self.SHAPES[name]
        last = len(events) - 1

        def end(runner, log):
            log["end"] = self._snap(runner)
            conn = runner._conn()
            try:
                log["task"] = [dict(r) for r in conn.execute("SELECT * FROM human_tasks WHERE kind = 'dead_address' AND status = 'open'")]
                if log["task"]:
                    log["refusals"] = {}
                    for verb in ("done", "dismiss"):
                        try:
                            if verb == "done":
                                tasks.done(conn, int(log["task"][0]["id"]), outcome="address fixed", today=runner.day)
                            else:
                                tasks.dismiss(conn, int(log["task"][0]["id"]), "fixed the address")
                            log["refusals"][verb] = None
                        except UsageError as exc:
                            log["refusals"][verb] = str(exc)
            finally:
                conn.close()

        log, found = self._run(events, {reject_step: lambda runner, log: log.update(after=self._snap(runner)), last: end})
        rejected = [row for row in log["end"]["letters"] if row[2] == "bounced"]
        self.assertEqual([(row[1], row[3]) for row in rejected], [(kind, "smtp 550")])
        # exactly one task, keyed on the rejected letter; one per letter over every later run
        self.assertEqual([t["task_key"] for t in log["task"]], [rejected[0][0]])
        self.assertEqual(len([t for t in log["end"]["tasks"] if t[0] == "dead_address"]), 1)
        self.assertEqual(json.loads(log["task"][0]["payload_json"])["request_ref"], rejected[0][0])
        # the task shows right at the run that made the rejection, and nothing but it changed from there on
        after = log["after"]
        self.assertEqual([t for t in after["tasks"] if t[0] == "dead_address"], [("dead_address", rejected[0][0], "open")])
        for key in ("letters", "dates", "packs", "mails", "stage"):
            self.assertEqual(log["end"][key], after[key], key)
        for verb in ("done", "dismiss"):  # the person is told, in words that do not blame the broker's server
            said = log["refusals"][verb]
            self.assertIsNotNone(said, f"tasks {verb} was accepted on a letter the mail server rejected")
            self.assertIn("was NOT sent", said)
            self.assertIn("the mail server rejected it (smtp 550)", said)
            self.assertNotIn("broker's server", said)
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        return log

    def test_u2_first_letter_rejected_opens_one_task(self):
        self._check_shape("smtp550")

    def test_u2_reminder_rejected_opens_one_task(self):
        self._check_shape("smtp550_rem")

    def test_u2_erasure_letter_rejected_opens_one_task(self):
        self._check_shape("smtp550_era")

    def test_u2_id_answer_rejected_opens_one_task_and_the_date_stays_paused(self):
        log = self._check_shape("smtp550_id")
        self.assertTrue(any(d[3] for d in log["end"]["dates"]), log["end"]["dates"])  # the paused date is as before

    def test_u2_first_letter_rejected_while_the_broker_has_a_second_address(self):
        self._check_shape("smtp550_one")

    def test_u2_the_hard_bounce_record_and_the_task_are_one_event_one_task(self):
        log, _found = self._run([("t_addr", "bounce"), self.RUN],
                                {1: lambda runner, log: log.update(snap=self._snap(runner), health=self._hard_bounces(runner))})
        self.assertEqual(log["health"], 1)
        self.assertEqual([t for t in log["snap"]["tasks"] if t[2] == "open"], [("dead_address", log["snap"]["letters"][0][0], "open")])

    @staticmethod
    def _hard_bounces(runner):
        conn = runner._conn()
        try:
            return conn.execute("SELECT COUNT(*) FROM list_health_events WHERE kind = 'hard_bounce'").fetchone()[0]
        finally:
            conn.close()

    def test_u2_a_letter_bounced_by_mail_is_not_taken_for_a_rejected_one_and_the_new_address_route_works(self):
        from brokerrights import tasks

        def act(runner, log):
            conn = runner._conn()
            try:
                letter = conn.execute("SELECT * FROM requests ORDER BY id LIMIT 1").fetchone()
                log["reason"] = letter["state_reason"]
                rows = conn.execute("SELECT * FROM human_tasks WHERE status = 'open' ORDER BY id").fetchall()
                log["kinds"] = [r["kind"] for r in rows]
                log["stuck"] = [tasks._stuck_letter(conn, r) for r in rows]
                new = [r for r in rows if r["kind"] == "new_address"]
                if new:
                    tasks.done(conn, int(new[0]["id"]), outcome="readdress", today=runner.day)
                    log["letters_after"] = [r[0] for r in conn.execute("SELECT kind FROM requests ORDER BY id")]
            finally:
                conn.close()

        # es-lists has ONE address, so a mail bounce really leaves the case without one and the route offers a new address
        log, _found = self._run([self.RUN, ("hard_bounce", 0), self.RUN], {2: act}, slugs=("es-lists",))
        self.assertTrue(str(log["reason"]).startswith("hard bounce"), log["reason"])
        self.assertEqual(log["stuck"], [None] * len(log["stuck"]))
        self.assertIn("new_address", log["kinds"])
        self.assertIn("readdress", log["letters_after"])  # the route that offers a new address still plans the letter

    def test_u2_only_a_smtp_5xx_reason_makes_a_bounced_letter_stuck(self):
        from brokerrights import tasks

        def act(runner, log):
            conn = runner._conn()
            try:
                task = conn.execute("SELECT * FROM human_tasks WHERE kind = 'dead_address' AND status = 'open'").fetchone()
                log["now"] = tasks._stuck_letter(conn, task) is not None
                for reason in ("hard bounce (mail)", "smtp 421", "tempfail 451"):
                    conn.execute("UPDATE requests SET state_reason = ? WHERE ref = ?", (reason, task["task_key"]))
                    log[reason] = tasks._stuck_letter(conn, task)
            finally:
                conn.close()

        log, _found = self._run([("t_addr", "bounce"), self.RUN], {1: act})
        self.assertTrue(log["now"])
        for reason in ("hard bounce (mail)", "smtp 421", "tempfail 451"):  # a letter bounced by mail is not held open by this rule
            self.assertIsNone(log[reason], reason)

    def test_u2_a_dry_run_changes_nothing(self):
        log, _found = self._run([("t_addr", "bounce"), ("run_dry",), ("time", 7), ("run_dry",)],
                                {0: lambda runner, log: log.update(a=self._snap(runner)), 3: lambda runner, log: log.update(b=self._snap(runner))})
        self.assertEqual([t for t in log["b"]["tasks"] if t[0] == "dead_address"], [])
        self.assertEqual([l for l in log["b"]["letters"] if l[2] == "bounced"], [])
        self.assertEqual(log["a"]["dates"], log["b"]["dates"])

    def test_u2_the_task_is_written_in_the_transaction_of_the_letter(self):
        from brokerrights import mailer
        real = mailer._open_task

        def boom(conn, kind, **kwargs):
            if kind == "dead_address":
                raise RuntimeError("task insert failed")
            return real(conn, kind, **kwargs)

        seen = {}
        with mock.patch.object(mailer, "_open_task", boom):
            try:
                self._run([("t_addr", "bounce"), self.RUN], {1: lambda runner, log: seen.update(snap=self._snap(runner))})
            except RuntimeError:
                pass
            except Exception as exc:  # noqa: BLE001 - the run may wrap it; the rows below say whether the letter was kept
                seen["wrapped"] = exc
        self.assertIn("snap", seen)
        if True:
            self.assertEqual([l for l in seen["snap"]["letters"] if l[2] == "bounced"], [], "the letter was marked bounced without its task")



class _ExcuseStub:
    """FIX175: just enough of a Runner for _excuse/_excused/_scope/_enable_all, on a throwaway sqlite file.
    ``inbound`` stands in for the replies that reached a case."""
    _excuse = model.Runner._excuse
    _excused = model.Runner._excused
    _scope = model.Runner._scope
    _enable_all = model.Runner._enable_all

    def __init__(self, path):
        self.path = path
        self.slugs = sorted(model.BROKERS)[:2]
        self.round14 = True
        self.excuses = {}
        self.person_silenced = set()
        self.inbound = {}
        conn = self._conn()
        try:
            conn.execute("CREATE TABLE brokers (id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1)")
            conn.execute("CREATE TABLE cases (ref TEXT PRIMARY KEY, broker_id TEXT NOT NULL)")
            for slug in self.slugs:
                conn.execute("INSERT INTO brokers (id) VALUES (?)", (model.BROKERS[slug],))
            conn.execute("INSERT INTO cases (ref, broker_id) VALUES ('C-1', ?)", (model.BROKERS[self.slugs[0]],))
            conn.commit()
        finally:
            conn.close()

    def _conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _inbound(self, conn, ref):
        return self.inbound.get(ref, 0)

    def excused(self):
        conn = self._conn()
        try:
            return self._excused(conn)
        finally:
            conn.close()

    def cancel_pending(self, ref):
        conn = self._conn()
        try:
            self._excuse(conn, ref)
        finally:
            conn.close()


class Round30C(unittest.TestCase):
    """FIX175: the cancel-pending excuse survives scope (seed 20190, I11); the random tier draws dead_done and
    mailbox_reject (U1, U2) without changing any existing seed's events."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.stub = _ExcuseStub(os.path.join(self._tmp.name, "fix175.sqlite"))

    def tearDown(self):
        self._tmp.cleanup()

    # (1) seed 20190's essence: cancel_pending 0, scope 0 0, then scope 0 1 or the drain's enable_all.

    def test_a_cancel_pending_excuse_survives_scope_out_and_back(self):
        self.stub.cancel_pending("C-1")
        self.stub._scope(0, 0)
        self.assertIn("C-1", self.stub.excused())
        self.stub._scope(0, 1)
        self.assertIn("C-1", self.stub.excused())
        self.assertEqual(self.stub.excuses["C-1"][1], "")

    def test_a_cancel_pending_excuse_survives_scope_out_and_the_drain(self):
        self.stub.cancel_pending("C-1")
        self.stub._scope(0, 0)
        self.stub._enable_all()
        self.assertIn("C-1", self.stub.excused())

    def test_a_scope_excuse_alone_still_works_and_ends_back_in_scope(self):
        self.stub._scope(0, 0)
        self.assertIn("C-1", self.stub.excused())
        self.stub._scope(0, 1)
        self.assertNotIn("C-1", self.stub.excused())
        self.stub._scope(0, 0)
        self.stub._enable_all()
        self.assertNotIn("C-1", self.stub.excused())

    def test_a_stale_cancel_pending_excuse_gives_way_to_the_scope_excuse(self):
        self.stub.cancel_pending("C-1")
        self.stub.inbound["C-1"] = 1  # a reply: the cancel-pending excuse ends
        self.assertNotIn("C-1", self.stub.excused())
        self.stub._scope(0, 0)
        self.assertIn("C-1", self.stub.excused())
        self.stub._scope(0, 1)
        self.assertNotIn("C-1", self.stub.excused())


    # (2) the dispatch of the two events



    def test_seed_20190_gives_no_i11_violation(self):
        # the long tier's own run of the seed (tests/model_invariants.py main), without the fixed sequences
        summary = model.run(1, 20190, model.DEFAULT_MAX_STEPS, fixed=False, refusal_check=False, reach_check=False,
                            round14=True, round15=True, round16=True, round17=True, round18=True, round19=True)
        self.assertEqual(summary["by_invariant"].get("I11", 0), 0, summary["violations"])



    # (2) the generator

    def test_dead_done_is_dispatched_in_the_middle_of_a_sequence(self):
        seen = []
        real = mock.MagicMock()

        def probe(runner, step, event):
            if step == 1:
                seen.append((event[0], real.call_count))

        with mock.patch.object(model.Runner, "_dead_done", real):
            model.play(["pt-people"], [("run_real",), ("dead_done",), ("run_real",)], probe, False)
        self.assertEqual(seen, [("dead_done", 1)])  # called once, by the event itself (the drain comes later)

    def test_mailbox_reject_makes_the_next_letter_bounce_with_a_550(self):
        log = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                if step == 1:
                    log["contacts"] = [r[0] for r in conn.execute(
                        "SELECT value FROM broker_contacts WHERE broker_id = ? AND kind IN ('privacy_email', 'dpo_email')",
                        (model.BROKERS["pt-people"],))]
                if step == 3:
                    log["letters"] = [tuple(r) for r in conn.execute("SELECT kind, state, state_reason FROM requests ORDER BY id")]
            finally:
                conn.close()

        # a first run makes the case; the broker's mailbox then rejects; the reminder 34 days later meets the 550
        model.play(["pt-people"], [("run_real",), ("mailbox_reject", 0), ("time", 34), ("run_real",)], probe, False)
        self.assertTrue(log["contacts"] and all(v.startswith("bounce@") for v in log["contacts"]), log["contacts"])
        self.assertIn(("reminder", "bounced", "smtp 550"), log["letters"])

    def test_the_random_tier_draws_the_new_events_in_place(self):
        kinds = set()
        for seed in range(1, 60):
            events = model.generate(seed)["events"]
            self.assertLessEqual(len(events), model.DEFAULT_MAX_STEPS + 5)  # R42: up to three late events
            for i, event in enumerate(events):
                kinds.add(event[0])
                if event[0] == "mailbox_reject":
                    self.assertEqual(len(event), 2)
                    self.assertIsInstance(event[1], int)
                    self.assertEqual(events[i + 1][0], "run_real")
                if event[0] == "dead_done" and "dead_done" in model.LATE_KINDS:
                    self.assertGreater(i, 0)
                    self.assertEqual(events[i - 1][0], "run_real")
        self.assertLessEqual({"dead_done", "mailbox_reject"}, kinds)

    def test_the_old_events_are_unchanged(self):
        late = set(model.LATE_KINDS)
        weighted = {name for name, _weight in model.EVENT_WEIGHTS + model.ROUND14_WEIGHTS}
        self.assertEqual(late & weighted, set())  # so the kinds filter removes only inserted events
        for seed in range(1, 31):
            for options in ({}, {"round14": True}):
                new = model.generate(seed, **options)
                with mock.patch.object(model, "_late_events", lambda _seed, events: list(events)):
                    old = model.generate(seed, **options)
                kept = [event for event in new["events"] if event[0] not in late]
                self.assertEqual(kept, old["events"], (seed, options))
                self.assertLessEqual(len(new["events"]) - len(old["events"]), 3)  # R42: info_after_id is the third
                self.assertEqual({key: value for key, value in new.items() if key != "events"},
                                 {key: value for key, value in old.items() if key != "events"})

    # I16 and a rejected erasure letter (round 30): the stage label stays erasure_queued, so I16 accepts it only with an open
    # dead_address task keyed on that very letter
    RUN = ("run_real",)
    I16_EVENTS = [RUN, ("reply", 0, "data_provided", "linked"), ("mailbox_reject", 0), RUN, ("time", 7), RUN]

    def _i16(self, tamper):
        """Play run, data reply, mailbox_reject, run; then *tamper* the rows and call the runner's round-14 check."""
        out = {}

        def probe(runner, step, event):
            if step != len(self.I16_EVENTS) - 1:
                return
            conn = runner._conn()
            try:
                case = conn.execute("SELECT id, ref, stage FROM cases ORDER BY id LIMIT 1").fetchone()
                out["stage"] = case["stage"]
                out["letter"] = [tuple(r) for r in conn.execute(
                    "SELECT kind, state, state_reason FROM requests WHERE kind = 'erasure_objection'")]
                tamper(conn, case)
                conn.commit()
                try:
                    runner._check_round14(conn, step, {case["ref"]: case["stage"]})
                    out["raised"] = None
                except model.Violation as exc:
                    out["raised"] = exc.invariant
            finally:
                conn.close()

        model.play(["pt-people"], list(self.I16_EVENTS), probe, False, round14=True)
        return out

    def test_i16_accepts_a_rejected_erasure_letter_with_its_own_open_task(self):
        out = self._i16(lambda conn, case: None)
        self.assertEqual(out["stage"], "erasure_queued")
        self.assertEqual(out["letter"], [("erasure_objection", "bounced", "smtp 550")])
        self.assertIsNone(out["raised"])

    def test_i16_fires_when_the_rejected_letter_has_no_task(self):
        out = self._i16(lambda conn, case: conn.execute("DELETE FROM human_tasks WHERE kind = 'dead_address'"))
        self.assertEqual(out["raised"], "I16")

    def test_i16_accepts_the_label_when_the_task_is_closed_or_dismissed(self):  # I16 judges the label only; silence is I5 and I11
        for status in ("done", "dismissed"):
            out = self._i16(lambda conn, case, status=status: conn.execute(
                "UPDATE human_tasks SET status = ? WHERE kind = 'dead_address'", (status,)))
            self.assertIsNone(out["raised"], status)

    def test_a_rejected_erasure_letter_whose_task_was_closed_is_still_followed_by_the_program(self):
        """Seed 20644's shape: the dead_address task of the rejected erasure letter is closed (allowed: another letter, the
        interrupted readdress, still waits), that letter is then confirmed not sent, and weeks pass.  The case is not silent
        (I5 and I11 stay quiet): the program sends a reminder and builds the silence packs, so the person gets filing tasks."""
        real = model.Runner._apply
        view = {}

        def apply(runner, event, step):
            if event[0] == "t_addr":
                conn = runner._conn()
                try:
                    conn.execute("UPDATE broker_contacts SET value = 'bounce@pt-people.example' WHERE broker_id = ? "
                                 "AND kind IN ('privacy_email', 'dpo_email')", (model.BROKERS["pt-people"],))
                    conn.commit()
                finally:
                    conn.close()
                return None
            if event[0] == "t_close":
                from brokerrights import tasks
                conn = runner._conn()
                try:
                    for row in conn.execute("SELECT id FROM human_tasks WHERE kind = 'dead_address' AND status = 'open'").fetchall():
                        view["closed"] = tasks.done(conn, int(row[0]), outcome="address fixed", today=runner.day)["status"]
                finally:
                    conn.close()
                return None
            return real(runner, event, step)

        run = ("run_real",)
        events = [run, ("reply", 0, "moved", "linked"), run, ("interrupt", 0, "readdress"), ("reply", 0, "data_provided", "linked"),
                  ("t_addr",), run, ("time", 8), run, ("time", 8), run, ("t_close",), ("unknown_confirm", 0, "not_sent"),
                  run] + [("time", 7), run] * 8

        def probe(runner, step, event):
            if step == len(events) - 1:
                conn = runner._conn()
                try:
                    view["letters"] = [tuple(r) for r in conn.execute("SELECT kind, state FROM requests ORDER BY id")]
                    view["tasks"] = [tuple(r) for r in conn.execute("SELECT kind, status FROM human_tasks ORDER BY id")]
                    view["stage"] = [r[0] for r in conn.execute("SELECT stage FROM cases ORDER BY id")]
                finally:
                    conn.close()

        with mock.patch.object(model.Runner, "_apply", apply):
            found = model.play(["pt-people", "uk-search"], events, probe, False, round14=True, round15=True, round16=True,
                               round17=True, round18=True, round19=True)
        self.assertEqual(view["closed"], "done")  # the task was closed while the readdress letter still waited
        self.assertTrue(found is None or found.invariant not in ("I5", "I11"), None if found is None else found.detail)
        self.assertIn(("erasure_objection", "bounced"), view["letters"])
        self.assertIn(("reminder", "sent"), view["letters"])  # the program goes on: a reminder ...
        self.assertIn(("complaint_filing", "open"), view["tasks"])  # ... and the person gets a filing task
        self.assertIn("erasure_queued", view["stage"])  # the label stays, as in v0.3.1 (a known minor fault)

    def test_i16_fires_when_the_task_names_another_letter(self):
        out = self._i16(lambda conn, case: conn.execute("UPDATE human_tasks SET task_key = 'BR-OTHER-99' WHERE kind = 'dead_address'"))
        self.assertEqual(out["raised"], "I16")

    def test_i16_fires_when_no_erasure_letter_exists(self):
        def tamper(conn, case):
            conn.execute("DELETE FROM human_tasks WHERE kind = 'dead_address'")
            conn.execute("UPDATE requests SET kind = 'objection_dm' WHERE kind = 'erasure_objection'")  # no erasure letter is left
        self.assertEqual(self._i16(tamper)["raised"], "I16")

    def test_i16_fires_when_the_letter_is_rejected_with_a_4xx_reason(self):  # only smtp 5xx is accepted
        out = self._i16(lambda conn, case: conn.execute("UPDATE requests SET state_reason = 'smtp 421' WHERE kind = 'erasure_objection'"))
        self.assertEqual(out["raised"], "I16")


class Round31A(unittest.TestCase):
    """R31 (part 1 and 2): a date follows the case of a stuck letter only if its passing still makes the program act
    (``tasks._date_follows``).  Shapes A to D of the review (a date open and unpaused, but extended, not current, covered by
    the stuck reminder, or held by a pause) are refused; the closable cases of round 30 are still accepted; the refusal ends
    once something really follows.  Real functions behind the commands, model home, loopback SMTP.  Part 3 (model fixes)
    is at the end of the class."""

    RUN = ("run_real",)
    SHAPES = {
        # name: (slugs, events up to the stuck state, kind of the stuck letter)
        # A: extension reviewed, then a "moved" reply readdresses; the extended date passes and the reminder meets a 550
        "A": (["pt-people"], [RUN, ("time", 19), ("reply", 0, "extension", "linked"), RUN, ("review", 0, "extension"), RUN,
                              ("time", 2), ("reply", 0, "moved", "linked"), RUN, ("mailbox_reject", 0), ("time", 74), RUN],
              "reminder"),
        # B: the extension is reviewed late: the first date passes, the reminder meets a 550, then the review opens the extended date
        "B": (["pt-people"], [RUN, ("time", 19), ("reply", 0, "extension", "linked"), RUN, ("mailbox_reject", 0), ("time", 15),
                              RUN, ("review", 0, "extension"), RUN],
              "reminder"),
        # C: access and reminder sent, window open, extended date open; the ID answer meets a 550 and the date stays paused
        "C": (["pt-people"], [RUN, ("reply", 0, "extension", "linked"), RUN, ("time", 34), RUN, ("review", 0, "extension"), RUN,
                              ("time", 1), ("reply", 0, "id_request", "linked"), ("mailbox_reject", 0), RUN],
              "id_wall_reply"),
        # D: the 4xx twin of A: needs_address, readdress letter extended (reviewed), the reminder fails on 451 three times
        "D": (["es-lists"], [RUN, ("hard_bounce", 0), RUN, ("new_address", 0), RUN, ("reply_readdress", 0, "extension", "linked"),
                             RUN, ("review", 0, "extension"), RUN, ("mailbox_down", 0), ("time", 95), RUN, ("time", 7), RUN,
                             ("time", 7), RUN],
              "reminder"),
    }

    # ----- helpers ----------------------------------------------------------------------------------------------------------

    @staticmethod
    def _task_of(conn, kind):
        """The open dead_address task keyed on a letter of *kind* (heal.py's tasks are keyed on a contact, not a letter)."""
        return conn.execute(
            "SELECT t.*, c.ref AS case_ref FROM human_tasks t JOIN cases c ON c.id = t.case_id "
            "JOIN requests r ON r.ref = t.task_key AND r.case_id = t.case_id "
            "WHERE t.kind = 'dead_address' AND t.status = 'open' AND r.kind = ? ORDER BY t.id DESC LIMIT 1", (kind,)).fetchone()

    def _view(self, runner, kind, log, before_act=None, actions=("done", "dismiss")):
        """At the stuck state: the letter, the open dates, the helper, then the person's tries on the task."""
        from brokerrights import followup, tasks
        from brokerrights.errors import UsageError
        conn = runner._conn()
        try:
            task = self._task_of(conn, kind)
            if task is None:
                log["no_task"] = True
                return
            case_id = int(task["case_id"])
            letter = conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?", (case_id, task["task_key"])).fetchone()
            log["letter"] = (letter["kind"], letter["state"], str(letter["state_reason"] or ""), int(letter["attempts"] or 0))
            log["dates"] = [
                (row["kind"], row["letter_kind"], row["paused_from"] is not None,
                 followup.deadline_outcome(conn, row, runner.day)[0])
                for row in conn.execute(
                    "SELECT d.*, r.kind AS letter_kind FROM deadlines d LEFT JOIN requests r ON r.id = d.request_id "
                    "WHERE d.case_id = ? AND d.status = 'open' "
                    "AND d.kind IN ('statutory_response', 'extended_response', 'reminder_window') ORDER BY d.id", (case_id,))]
            # what the rule before R31 counted: any open unpaused date
            log["old_rule"] = sum(1 for _kind, _letter, paused, _outcome in log["dates"] if not paused)
            if before_act is not None:
                before_act(conn, case_id)
            log["follows"] = tasks._something_follows(conn, case_id, task["task_key"])  # reads BR_TODAY, the model's day
            for name in actions:
                try:
                    if name == "done":
                        log[name] = tasks.done(conn, int(task["id"]), outcome="address fixed", today=runner.day)["status"]
                    else:
                        tasks.dismiss(conn, int(task["id"]), "fixed the address")
                        log[name] = "accepted"
                except UsageError as exc:
                    log[name] = f"refused: {exc}"
            conn.commit()
            log["status"] = conn.execute("SELECT status FROM human_tasks WHERE id = ?", (task["id"],)).fetchone()[0]
        finally:
            conn.close()

    def _shape(self, name, before_act=None, actions=("done", "dismiss")):
        slugs, events, kind = self.SHAPES[name]
        log = {}
        last = len(events) - 1

        def probe(runner, step, event):
            if step == last:
                self._view(runner, kind, log, before_act, actions)

        model.play(slugs, list(events), probe, False)
        self.assertNotIn("no_task", log, f"shape {name}: no dead_address task of a {kind} letter was open")
        return log

    def _refused(self, name):
        log = self._shape(name)
        self.assertGreaterEqual(log["old_rule"], 1, "no open unpaused date: the rule before R31 would refuse this shape too")
        self.assertFalse(log["follows"], log["dates"])
        for action in ("done", "dismiss"):
            self.assertTrue(str(log[action]).startswith("refused: "), f"shape {name}: tasks {action} was accepted: {log['dates']}")
            self.assertIn("was NOT sent", log[action])
        self.assertEqual(log["status"], "open")
        return log

    # ----- shapes A to D: refused ------------------------------------------------------------------------------------------

    def test_shape_a_extended_readdress_date_does_not_follow_a_rejected_reminder(self):
        log = self._refused("A")
        self.assertEqual(log["letter"][:3], ("reminder", "bounced", "smtp 550"))
        # the readdress letter's own date reads extended: the extension notice of the chain moved it (as in the seed)
        self.assertTrue(any(kind == "statutory_response" and letter == "readdress" and not paused and outcome == "extended"
                            for kind, letter, paused, outcome in log["dates"]), log["dates"])

    def test_shape_b_extended_date_covered_by_the_rejected_reminder_does_not_follow(self):
        log = self._refused("B")
        self.assertEqual(log["letter"][:3], ("reminder", "bounced", "smtp 550"))
        self.assertTrue(any(kind == "extended_response" and not paused for kind, _letter, paused, _outcome in log["dates"]),
                        log["dates"])

    def test_shape_c_window_held_by_a_paused_date_does_not_follow_a_rejected_id_answer(self):
        log = self._refused("C")
        self.assertEqual(log["letter"][:3], ("id_wall_reply", "bounced", "smtp 550"))
        self.assertTrue(any(kind == "reminder_window" and not paused for kind, _letter, paused, _outcome in log["dates"]),
                        log["dates"])
        self.assertTrue(any(kind == "extended_response" and paused for kind, _letter, paused, _outcome in log["dates"]),
                        log["dates"])

    def test_shape_d_extended_statutory_date_does_not_follow_a_reminder_failed_on_451(self):
        from brokerrights import mailer
        log = self._refused("D")
        self.assertEqual((log["letter"][0], log["letter"][1], log["letter"][3]), ("reminder", "failed", mailer.MAX_TEMPFAIL_ATTEMPTS))
        self.assertTrue(log["letter"][2].startswith("tempfail"), log["letter"])
        self.assertTrue(any(kind == "statutory_response" and not paused and outcome == "extended"
                            for kind, _letter, paused, outcome in log["dates"]), log["dates"])

    def test_the_refusal_ends_once_the_paused_date_runs_again(self):
        """Shape C with the pause lifted (the stand-in for the broker's answer to the ID demand): the extended date is the chain's
        current date and its reminder went out before it with its window open, so its passing makes the program act."""
        def unpause(conn, case_id):
            conn.execute("UPDATE deadlines SET paused_from = NULL WHERE case_id = ? AND kind = 'extended_response' "
                         "AND status = 'open'", (case_id,))

        log = self._shape("C", unpause, actions=("done",))
        self.assertTrue(log["follows"], log["dates"])
        self.assertEqual(log["done"], "done")
        self.assertNotEqual(log["status"], "open")

    # ----- the closable cases of round 30 and the refused T3 shapes of round 29 ---------------------------------------------

    @staticmethod
    def _r30(method):
        return Round30(method)

    def test_closable_reminder_failed_for_good_with_the_erasure_date_open(self):
        log = self._r30("test_u1_rem_data_provided_done_closes_the_dead_address_task_while_the_erasure_date_runs")._check_accepted(
            "rem_data_provided", "done")
        self.assertGreaterEqual(log["open_dates"], 1)

    def test_closable_id_answer_failed_while_another_request_has_a_live_date(self):
        log = self._r30("test_u1_id_data_provided_done_closes_the_dead_address_task_while_the_erasure_date_runs")._check_accepted(
            "id_data_provided", "done")
        self.assertGreaterEqual(log["open_dates"], 1)

    def test_closable_letter_by_hand_failed_while_the_access_date_runs(self):
        for action in ("done", "dismiss"):
            self._r30("test_u1_hand3_done_closes_the_task_of_a_by_hand_letter_while_the_access_date_runs")._check_accepted(
                "hand3", action)

    def test_a_case_with_nothing_else_stays_refused(self):
        for shape in ("access", "reminder", "erasure", "id_answer"):
            self._r30("test_u1_t3_access_with_nothing_else_following_still_refuses_done_and_dismiss")._check_still_refused(shape)

    # ----- each condition of the rule, on invented rows at the stuck state of Round29's access shape ------------------------

    SYNTHETIC_EXPECTED = {
        # label: tasks._something_follows(...)
        "nothing": False,
        "a date that is not the chain's current one": False,
        "the current date's reminder was rejected": False,
        "the current date is reminded through another letter of the chain": False,
        "the reminder went out after the date, its window is over": False,
        "the reminder went out before the date, its window is over": False,
        "the reminder went out before the extended date, its window is open": True,
        "a window held by a paused date": False,
        "a window whose date has not passed plus the grace": True,
        "a window whose date moved, the extended date's reminder rejected": False,
        "a window whose silence escalates": True,
        "a resumed case still owes its held reminder": True,
        "a date answered before it passed": False,
        "a statutory_response date of no letter (request_id NULL)": False,
        "nothing, after every undo": False,
    }

    def _synthetic(self, runner, log):
        import datetime as _dt
        from brokerrights import tasks
        conn = runner._conn()
        try:
            task = Round29._stuck_task(conn)
            if task is None:
                log["no_task"] = True
                return
            case_id, ref = int(task["case_id"]), str(task["task_key"])
            access = dict(conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?", (case_id, ref)).fetchone())
            case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
            day = runner.day
            seen = {}
            made = []

            def on(n):
                return (day + _dt.timedelta(days=n)).isoformat()

            def letter(suffix, kind, parent, state="sent", receipt=None, reason=None, round_add=0):
                values = {"case_id": case_id, "ref": f"{ref}-r31{suffix}", "kind": kind, "parent_ref": parent, "state": state,
                          "state_reason": reason, "attempts": 1, "receipt_date": receipt,
                          "sent_at": None if receipt is None else receipt + "T10:00:00+00:00",
                          "round": int(access["round"]) + round_add}
                rowid = Round30._insert(conn, "requests", values, day, access, case)
                made.append(("requests", rowid))
                return dict(conn.execute("SELECT * FROM requests WHERE id = ?", (rowid,)).fetchone())

            def date(request, kind, due, status="open", paused=None):
                values = {"case_id": case_id, "request_id": request["id"], "kind": kind, "status": status, "due_date": due,
                          "start_date": on(-40), "paused_from": paused}
                rowid = Round30._insert(conn, "deadlines", values, day, case)
                made.append(("deadlines", rowid))
                return rowid

            def look(label, build):
                try:
                    build()
                    seen[label] = tasks._something_follows(conn, case_id, ref)
                finally:
                    while made:
                        table, rowid = made.pop()
                        conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))

            def not_current():  # R31B: the readdress date is the chain's current one and its reminder was rejected
                date(access, "statutory_response", on(10))
                moved = letter("x", "readdress", ref, receipt=on(-30))
                date(moved, "statutory_response", on(30))
                letter("z", "reminder", moved["ref"], state="bounced", reason="smtp 550")

            def rejected():  # R31C: the current date's only reminder was rejected by the server
                date(access, "statutory_response", on(-5))
                letter("z", "reminder", ref, state="bounced", reason="smtp 550")

            def reminded_elsewhere():  # R31D: two readdress letters carry one date; the reminder hangs on the other one
                x = letter("x", "readdress", ref, receipt=on(-30))
                y = letter("y", "readdress", x["ref"], receipt=on(-29))
                date(y, "statutory_response", on(-5))
                date(x, "statutory_response", on(-5))  # same date, higher id: the current row
                letter("z", "reminder", y["ref"], receipt=on(-2))

            def after_the_date():  # R31E: the reminder went out after the date; its window is over (missed)
                date(access, "statutory_response", on(-10))
                reminder = letter("z", "reminder", ref, receipt=on(-5))
                date(reminder, "reminder_window", on(-1), status="missed")

            def before_the_date_over():  # R31G: the reminder went out before the date; its window is over (missed)
                date(access, "statutory_response", on(-5))
                reminder = letter("z", "reminder", ref, receipt=on(-10))
                date(reminder, "reminder_window", on(-1), status="missed")

            def before_the_extended_date_open():  # R31F: the open window of the reminder is moved to the extended date
                date(access, "statutory_response", on(10))
                date(access, "extended_response", on(60))
                reminder = letter("z", "reminder", ref, receipt=on(-10))
                date(reminder, "reminder_window", on(5))

            def held_by_pause():  # R31H: the response date is paused; the window never ends while the pause stands
                date(access, "statutory_response", on(10), paused=on(-3))
                reminder = letter("z", "reminder", ref, receipt=on(-30))
                date(reminder, "reminder_window", on(5))

            def not_passed_yet():  # R31J: the date passed yesterday; the window waits for the grace, then escalates
                date(access, "statutory_response", on(-1))
                reminder = letter("z", "reminder", ref, receipt=on(0))
                date(reminder, "reminder_window", on(2))

            def moved_and_rejected():  # R31I: the window's date moved to the extended one, whose second reminder was rejected
                date(access, "statutory_response", on(-30))
                date(access, "extended_response", on(30))
                reminder = letter("z", "reminder", ref, receipt=on(-25))
                letter("w", "reminder", ref, state="bounced", reason="smtp 550", round_add=1)
                date(reminder, "reminder_window", on(5))

            def escalates():  # R31M: the window has passed and the silence is real: the next run escalates
                date(access, "statutory_response", on(-10))
                reminder = letter("z", "reminder", ref, receipt=on(-5))
                date(reminder, "reminder_window", on(-1))

            def held_reminder():  # R31K: a missed date of a resumed case whose reminder is still owed (health's H023 rule)
                rowid = date(access, "statutory_response", on(-5), status="missed")
                made.append(("meta", Round30._insert(conn, "meta", {"key": f"held_reminder:{rowid}", "value": "1"}, day)))

            def answered():  # R31A: a data reply came before the date: it reads met, and its passing changes nothing
                date(access, "statutory_response", on(10))
                made.append(("messages", Round30._insert(conn, "messages", {
                    "direction": "in", "case_id": case_id, "request_id": access["id"], "match_method": "in_reply_to",
                    "classification": "data_provided", "needs_review": 0, "received_at": on(-1) + "T12:00:00+00:00",
                    "message_id_hdr": f"<{ref}-r31a@broker.example>"}, day, case)))

            def no_letter():  # R31T: a passed date with request_id NULL belongs to no letter: the program never acts on it
                values = {"case_id": case_id, "request_id": None, "kind": "statutory_response", "status": "open",
                          "due_date": on(-5), "start_date": on(-40), "paused_from": None}
                made.append(("deadlines", Round30._insert(conn, "deadlines", values, day, case)))

            seen["nothing"] = tasks._something_follows(conn, case_id, ref)  # reads BR_TODAY, the model's day
            for label, build in (
                    ("a date that is not the chain's current one", not_current),
                    ("the current date's reminder was rejected", rejected),
                    ("the current date is reminded through another letter of the chain", reminded_elsewhere),
                    ("the reminder went out after the date, its window is over", after_the_date),
                    ("the reminder went out before the date, its window is over", before_the_date_over),
                    ("the reminder went out before the extended date, its window is open", before_the_extended_date_open),
                    ("a window held by a paused date", held_by_pause),
                    ("a window whose date has not passed plus the grace", not_passed_yet),
                    ("a window whose date moved, the extended date's reminder rejected", moved_and_rejected),
                    ("a window whose silence escalates", escalates),
                    ("a resumed case still owes its held reminder", held_reminder),
                    ("a date answered before it passed", answered),
                    ("a statutory_response date of no letter (request_id NULL)", no_letter)):
                look(label, build)
            seen["nothing, after every undo"] = tasks._something_follows(conn, case_id, ref)
            log["follows"] = seen
        finally:
            conn.close()  # every row was deleted above; the close also rolls back

    def test_each_condition_of_the_rule_on_invented_rows(self):
        slugs, events, _kind = Round29.SHAPES["access"]
        log = {}
        last = len(events) - 1
        model.play(slugs, list(events), lambda runner, step, event: self._synthetic(runner, log) if step == last else None, False)
        self.assertNotIn("no_task", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertEqual(log.get("follows"), self.SYNTHETIC_EXPECTED)

    # ----- part 3: the model --------------------------------------------------------------------------------------------------

    def test_mailbox_events_keep_unique_contacts_when_a_broker_has_two_rows_of_one_kind(self):
        """Seeds 20179 and 21867: a broker with two contact rows of one kind.  Both mailbox events still change every row, each
        to its own value, and the later letter meets the 550."""
        import sqlite3
        log = {}

        def probe(runner, step, event):
            conn = runner._conn()
            try:
                if step == 0:
                    stamp = runner.day.isoformat() + "T00:00:00+00:00"  # created_at and updated_at are NOT NULL
                    conn.execute("INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, created_at, "
                                 "updated_at) VALUES (?, 'privacy_email', 'second@pt-people.example', 'active', 'human', 'own', "
                                 "?, ?)", (model.BROKERS["pt-people"], stamp, stamp))
                    conn.commit()
                if step in (1, 2):
                    log[step] = [tuple(r) for r in conn.execute(
                        "SELECT kind, value FROM broker_contacts WHERE broker_id = ? AND kind IN ('privacy_email', 'dpo_email') "
                        "ORDER BY id", (model.BROKERS["pt-people"],))]
                if step == 4:
                    log["letters"] = [tuple(r) for r in conn.execute("SELECT kind, state, state_reason FROM requests ORDER BY id")]
            finally:
                conn.close()

        try:
            model.play(["pt-people"], [self.RUN, ("mailbox_down", 0), ("mailbox_reject", 0), ("time", 34), self.RUN], probe, False)
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" not in str(exc):
                raise  # another IntegrityError is not a broken UNIQUE: it errors, it is not reported as one
            self.fail(f"a mailbox event broke UNIQUE(broker_id, kind, value): {exc}")
        for step, needle in ((1, "tempfail"), (2, "bounce")):
            rows = log[step]
            self.assertEqual(sum(1 for kind, _value in rows if kind == "privacy_email"), 2, rows)
            self.assertTrue(all(needle in value.split("@")[0] for _kind, value in rows), rows)
            self.assertEqual(len(set(rows)), len(rows), rows)
        self.assertIn(("reminder", "bounced", "smtp 550"), log["letters"])

    # I21 and a released erasure letter the mail server rejected (part 3.3)
    I21_EVENTS = [RUN, ("reply", 0, "data_provided", "linked"), ("mailbox_reject", 0), RUN, ("time", 7), RUN]  # Round30C's I16 shape

    def _i21(self, tamper):
        out = {}

        def probe(runner, step, event):
            if step != len(self.I21_EVENTS) - 1:
                return
            conn = runner._conn()
            try:
                case = conn.execute("SELECT id, ref FROM cases ORDER BY id LIMIT 1").fetchone()
                out["letter"] = [tuple(r) for r in conn.execute(
                    "SELECT state, state_reason FROM requests WHERE kind = 'erasure_objection'")]
                out["keyed"] = conn.execute(
                    "SELECT COUNT(*) FROM human_tasks t JOIN requests r ON r.ref = t.task_key WHERE t.kind = 'dead_address' "
                    "AND r.kind = 'erasure_objection'").fetchone()[0]
                tamper(conn)
                conn.commit()
                runner.released = {str(case["ref"])}
                try:
                    runner._check_release_sent(conn, step)
                    out["raised"] = None
                except model.Violation as exc:
                    out["raised"] = exc.invariant
                runner.released = set()
            finally:
                conn.close()

        model.play(["pt-people"], list(self.I21_EVENTS), probe, False, round14=True)
        return out

    def test_i21_accepts_a_released_erasure_letter_rejected_with_its_own_task(self):
        out = self._i21(lambda conn: None)
        self.assertEqual(out["letter"], [("bounced", "smtp 550")])
        self.assertEqual(out["keyed"], 1)
        self.assertIsNone(out["raised"])

    def test_i21_fires_when_the_rejected_letter_has_no_task_of_its_own(self):
        out = self._i21(lambda conn: conn.execute("UPDATE human_tasks SET task_key = 'BR-OTHER-99' WHERE kind = 'dead_address'"))
        self.assertEqual(out["raised"], "I21")

    def test_i21_fires_when_the_letter_bounced_by_mail_not_by_the_server(self):
        out = self._i21(lambda conn: conn.execute(
            "UPDATE requests SET state_reason = 'hard bounce (550 no such user)' WHERE kind = 'erasure_objection'"))
        self.assertEqual(out["raised"], "I21")

    # R5 and the bounce-rate stop of heal.auto_pause (part 3.4)
    R5_EVENTS = [RUN, ("mailbox_reject", 0), ("time", 34), RUN, ("time", 1), RUN, ("time", 1), RUN]

    def _r5(self, before=None):
        """Play R5_EVENTS with a window of one send (heal.PAUSE_MIN_SENDS 1): the reminder meets a 550, auto_pause stops the
        program.  *before(runner)* runs just before the model judges the stop."""
        from brokerrights import heal
        real = model.Runner._bounce_stop
        seen = {}

        def judged(runner):
            if before is not None:
                before(runner)
            try:
                seen["kill"] = (runner.home / "KILL").read_text(encoding="utf-8").splitlines()[0]
            except (OSError, IndexError):
                seen["kill"] = None
            seen["result"] = real(runner)
            seen["runner"] = runner
            return seen["result"]

        with mock.patch.object(heal, "PAUSE_MIN_SENDS", 1), mock.patch.object(model.Runner, "_bounce_stop", judged):
            found = model.play(["pt-people"], list(self.R5_EVENTS), None, False, round14=True)
        return found, seen

    def test_r5_accepts_the_bounce_rate_stop_and_ends_the_sequence(self):
        found, seen = self._r5()
        self.assertTrue(seen.get("kill", "").startswith("bounce rate "), seen)
        self.assertTrue(seen["result"])
        self.assertIsNone(found, None if found is None else f"{found.invariant}: {found.detail}")
        self.assertIsNotNone(seen["runner"].ended_at)

    def test_r5_fires_when_the_stop_file_gives_another_reason(self):
        def by_hand(runner):
            (runner.home / "KILL").write_text("stopped by hand\n2027-04-05T10:00:00Z\n", encoding="utf-8")
        found, _seen = self._r5(by_hand)
        self.assertEqual(None if found is None else found.invariant, "R5")

    def test_r5_fires_when_the_rows_do_not_bear_the_rate_out(self):
        """The stop file says the bounce rate, but by the model's own count the rate is not over the limit (a limit of 0.99
        given to the model's read only, after the product wrote the stop): the stop is not excused."""
        real = model.safety.load_safety
        patches = []

        def load(*args, **kwargs):
            values = dict(real(*args, **kwargs))
            values["pause_if_bounce_rate_over"] = 0.99
            return values

        def before(runner):
            patches.append(mock.patch.object(model.safety, "load_safety", load))
            patches[-1].start()

        try:
            found, seen = self._r5(before)
        finally:
            for patch in patches:
                patch.stop()
        self.assertTrue(str(seen.get("kill") or "").startswith("bounce rate "), seen)
        self.assertEqual(None if found is None else found.invariant, "R5")

    def test_r5_fires_when_no_send_follows_the_last_resume(self):
        def resumed(runner):
            (runner.home / "last_resume").write_text("2999-01-01T00:00:00+00:00\n", encoding="utf-8")
        found, _seen = self._r5(resumed)
        self.assertEqual(None if found is None else found.invariant, "R5")


class Round32(unittest.TestCase):
    """R32: the refusal of a stuck letter's task names the case's other open tasks first (F1); a right bounce-rate stop excuses
    the paused exit only and its step is still judged (F4); the long-tier seeds get no late events (F5).  Real functions behind
    the commands, model home, loopback SMTP.  Each test is RED on 5c1f5af by an assertion."""

    RUN = ("run_real",)
    W = [("time", 7), RUN]
    # F1, the review's replay: Round30's hand3 with a more_info reply in place of use_form.  The model's reply class is
    # ``more_info`` (REPLY_FIXTURE); the product reads it as more_info_request (REPLY_DIRECT).  The access date stands paused,
    # the letter by hand (objection_dm, ordered on the more_info task) fails on 451 three times, and nothing else follows.
    MORE_INFO = [RUN, ("time", 3), ("reply", 0, "more_info", "linked"), RUN, ("mailbox_down", 0), ("tasks_letter", 0), RUN] + W * 4
    # the flags ``model_invariants.py --long-seeds`` runs the long-tier seeds with (model.main)
    LONG = {"round14": True, "round16": True, "round17": True, "round18": True}
    R5_EVENTS = Round31A.R5_EVENTS

    @staticmethod
    def _at_end(slugs, events, act):
        """Play *events*; at the last of them (before the time drain) call act(runner, log)."""
        log = {}
        last = len(events) - 1

        def probe(runner, step, event):
            if step == last:
                act(runner, log)

        model.play(list(slugs), list(events), probe, False)
        return log

    @staticmethod
    def _refusal(conn, task_id, day):
        from brokerrights import tasks
        from brokerrights.errors import UsageError
        try:
            tasks.done(conn, int(task_id), outcome="address fixed", today=day)
        except UsageError as exc:
            return str(exc)
        return None

    def _more_info_person(self, runner, log):
        """At the stuck state of MORE_INFO: the refusal and the tasks-list line; then the person answers the more_info task and
        tries again."""
        from brokerrights import replysafety, tasks
        conn = runner._conn()
        try:
            dead = Round29._stuck_task(conn)
            if dead is None:
                return
            log["dead"], log["case"] = int(dead["id"]), dead["case_ref"]
            log["letter"] = dict(conn.execute("SELECT kind, state, attempts FROM requests WHERE case_id = ? AND ref = ?",
                                              (dead["case_id"], dead["task_key"])).fetchone())
            log["more_info"] = [int(r[0]) for r in conn.execute(
                "SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open' ORDER BY id",
                (dead["case_id"],))]
            log["excerpts"] = [str(json.loads(r[0] or "{}").get("excerpt") or "") for r in conn.execute(
                "SELECT payload_json FROM human_tasks WHERE case_id = ? AND kind = 'more_info'", (dead["case_id"],))]
            with mock.patch.object(replysafety, "agent_mode", lambda: True):
                log["agent_refused"] = self._refusal(conn, dead["id"], runner.day)
                log["agent_list"] = tasks._task_summary(conn, dead, runner.day)["done_command"]
            log["refused"] = self._refusal(conn, dead["id"], runner.day)
            log["list"] = tasks._task_summary(conn, dead, runner.day)["done_command"]
            if log["more_info"]:
                tasks.done(conn, log["more_info"][0], outcome="answered_by_human", today=runner.day)
            log["after"] = self._refusal(conn, dead["id"], runner.day)
        finally:
            conn.close()

    # ----- F1 -----------------------------------------------------------------------------------------------------------------

    def test_f1_the_refusal_names_the_open_more_info_task_before_cases_close_and_answering_it_closes_the_task(self):
        from brokerrights import mailer
        log = self._at_end(["pt-people"], self.MORE_INFO, self._more_info_person)
        self.assertIn("dead", log, "no dead_address task was open at the end of the replay")
        self.assertEqual((log["letter"]["kind"], log["letter"]["state"], int(log["letter"]["attempts"] or 0)),
                         ("objection_dm", "failed", mailer.MAX_TEMPFAIL_ATTEMPTS))
        self.assertEqual(len(log["more_info"]), 1, log["more_info"])
        named = f"task {log['more_info'][0]} (more_info)"
        refused = log["refused"]
        self.assertIsNotNone(refused, "tasks done was accepted while the access date stands paused and nothing else follows")
        self.assertIn("was NOT sent", refused)
        self.assertIn(named, refused)
        # R35: with another task named, closing is not named at all; the other task comes before the next real run
        self.assertNotIn("cases close", refused)
        self.assertLess(refused.index(named), refused.index(Round33.NEXT_RUN), refused)
        command = log["list"]
        self.assertFalse(command.startswith("python -m brokerrights cases close"), command)  # killer of R32G
        self.assertTrue(command.startswith(f"python -m brokerrights tasks show {log['more_info'][0]}  # "), command)
        self.assertIn(named, command)
        self.assertNotIn("cases close", command)
        self.assertLess(command.index(named), command.index(Round33.NEXT_RUN), command)
        self.assertNotIn("|", command)
        self.assertIsNone(log["after"], "the dead_address task stays refused after the more_info task was answered: "
                          + str(log["after"]))

    def test_f1_a_stuck_case_with_no_other_open_task_keeps_the_closing_advice_and_says_it_cannot_be_undone(self):
        from brokerrights import tasks

        def act(runner, log):
            conn = runner._conn()
            try:
                dead = Round29._stuck_task(conn)
                if dead is None:
                    return
                log["case"], log["dead"] = dead["case_ref"], int(dead["id"])
                # a done task of this case (killer of R32C) and an open task of no case (killer of R32D): neither is another open
                # task of this case
                done = tasks.open_task(conn, "more_info", case_id=int(dead["case_id"]), broker_id=dead["broker_id"], key="r32-done",
                                       payload={})
                conn.execute("UPDATE human_tasks SET status = 'done' WHERE id = ?", (done,))
                loose = tasks.open_task(conn, "contact_change", broker_id=dead["broker_id"], key="r32-loose", payload={})
                conn.commit()
                log["others"] = (done, loose)
                log["refused"] = self._refusal(conn, dead["id"], runner.day)
                log["list"] = tasks._task_summary(conn, dead, runner.day)["done_command"]
                conn.execute("DELETE FROM human_tasks WHERE id IN (?, ?)", (done, loose))
                conn.commit()
            finally:
                conn.close()

        slugs, events, _kind = Round29.SHAPES["access"]
        log = self._at_end(slugs, events, act)
        self.assertIn("case", log, "no dead_address task was open at the stuck state of the access shape")
        refused = log["refused"]
        self.assertIsNotNone(refused)
        self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", refused)
        self.assertIn("a closed case cannot be opened again", refused)
        self.assertIn("after that this task can be closed", refused)
        self.assertNotIn("first work", refused)
        for task_id in log["others"]:
            self.assertNotIn(f"task {task_id} (", refused)
            self.assertNotIn(f"task {task_id} (", log["list"])
        # R33: the line starts with this task's own retry; the closing advice (with its warning) still follows in the comment
        self.assertFalse(log["list"].startswith("python -m brokerrights cases close"), log["list"])
        self.assertTrue(log["list"].startswith(f"python -m brokerrights tasks done {log['dead']}  # "), log["list"])
        self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", log["list"])
        self.assertIn("a closed case cannot be opened again", log["list"])

    def test_f1_two_stuck_dead_address_tasks_do_not_name_each_other_and_both_give_the_closing_advice(self):
        from brokerrights import mailer, tasks

        def act(runner, log):
            conn = runner._conn()
            try:
                dead = Round29._stuck_task(conn)
                if dead is None:
                    return
                case_id, ref = int(dead["case_id"]), str(dead["task_key"])
                log["case"] = dead["case_ref"]
                letter = dict(conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?", (case_id, ref)).fetchone())
                case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
                own = dict(conn.execute("SELECT * FROM human_tasks WHERE id = ?", (dead["id"],)).fetchone())
                ids = {"case_id": case_id, "request_id": letter.get("id")}
                twin_ref = ref + "-r32"  # a second letter of the case, refused on every attempt, with its own dead_address task
                letter_id = Round30._insert(conn, "requests", {
                    "case_id": case_id, "ref": twin_ref, "kind": "objection_dm", "state": "failed",
                    "state_reason": "tempfail: 451 mailbox busy", "attempts": mailer.MAX_TEMPFAIL_ATTEMPTS}, runner.day, ids, letter, case)
                twin = Round30._insert(conn, "human_tasks", {"case_id": case_id, "kind": "dead_address", "task_key": twin_ref,
                                                             "status": "open"}, runner.day, own, case)
                conn.commit()
                log["ids"] = (int(dead["id"]), int(twin))
                for task_id in log["ids"]:
                    row = conn.execute("SELECT * FROM human_tasks WHERE id = ?", (task_id,)).fetchone()
                    log[task_id] = (self._refusal(conn, task_id, runner.day),
                                    tasks._task_summary(conn, row, runner.day)["done_command"])
                conn.execute("DELETE FROM human_tasks WHERE id = ?", (twin,))
                conn.execute("DELETE FROM requests WHERE id = ?", (letter_id,))
                conn.commit()
            finally:
                conn.close()

        slugs, events, _kind = Round29.SHAPES["access"]
        log = self._at_end(slugs, events, act)
        self.assertIn("ids", log, "no dead_address task was open at the stuck state of the access shape")
        first, second = log["ids"]
        for me, other in ((first, second), (second, first)):
            text, command = log[me]
            self.assertIsNotNone(text, f"task {me} was accepted, though nothing follows its case")
            self.assertNotIn(f"task {other} (", text)  # killer of R32E (the stuck twin is no way out)
            self.assertNotIn(f"task {other} (", command)
            self.assertNotIn("first work", text)
            self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", text)
            self.assertIn("a closed case cannot be opened again", text)
            # R33: with no other task named, the line starts with this task's own retry, not with cases close
            self.assertTrue(command.startswith(f"python -m brokerrights tasks done {me}  # "), command)
            self.assertIn(f"python -m brokerrights cases close {log['case']} --reason TEXT", command)

    def test_f1_in_agent_mode_the_named_tasks_are_ids_kinds_and_the_case_reference_only(self):
        import re
        log = self._at_end(["pt-people"], self.MORE_INFO, self._more_info_person)
        self.assertIn("dead", log, "no dead_address task was open at the end of the replay")
        listed = rf"first work the other open task\(s\) of case {re.escape(log['case'])}, each as you decide " \
                 r"\(`python -m brokerrights tasks show ID` says what it asks\): (.*?); then " + re.escape(Round33.NEXT_RUN)
        for text in (log["agent_refused"], log["agent_list"]):
            self.assertIsNotNone(text)
            found = re.search(listed, text)
            self.assertIsNotNone(found, text)
            self.assertRegex(found.group(1), r"\Atask \d+ \([a-z_]+\)(?:, task \d+ \([a-z_]+\))*\Z")
            self.assertEqual(found.group(1), f"task {log['more_info'][0]} (more_info)")
            self.assertNotIn("date of birth", text)  # the broker's words in the reply (model REPLY_BODY)
            for excerpt in log["excerpts"]:
                inner = excerpt.replace("<<UNTRUSTED>>", "").replace("<<END UNTRUSTED>>", "").strip()
                if len(inner) > 12:
                    self.assertNotIn(inner[:40], text)

    # ----- F4 -----------------------------------------------------------------------------------------------------------------

    def test_f4_r5_fires_when_the_stop_is_right_but_the_run_also_failed_otherwise(self):
        real = model.run_failures

        def failures(code, data):
            bad = real(code, data)
            return bad + ["step send: an invented second failure"] if bad else bad

        with mock.patch.object(model, "run_failures", failures):
            found, seen = Round31A._r5(self)
        self.assertTrue(seen.get("result"), seen)  # the stop itself is the right one
        self.assertEqual(None if found is None else found.invariant, "R5")

    def test_f4_a_state_check_broken_at_the_stop_step_fires_and_is_not_silenced(self):
        broken = {}
        real = model.check_i6

        def check_i6(rows):
            return ["an invented second reminder, read at the stop step"] if broken else real(rows)

        def before(runner):
            broken["at"] = True  # from the stop step on (the model judges the stop inside that step's run)

        with mock.patch.object(model, "check_i6", check_i6):
            found, seen = Round31A._r5(self, before)
        self.assertTrue(seen.get("result"), seen)
        self.assertEqual(None if found is None else found.invariant, "I6")

    # ----- F5 -----------------------------------------------------------------------------------------------------------------

    def test_f5_the_long_tier_seeds_get_no_late_events(self):
        for seed in model.LONG_TIER_SEEDS:
            for options in ({}, self.LONG):
                events = model.generate(seed, **options)["events"]
                self.assertEqual([event for event in events if event[0] in model.LATE_KINDS], [], (seed, options))

    def test_f5_every_other_seed_of_1_to_200_keeps_what_late_events_gives(self):
        for seed in range(1, 201):
            for options in ({}, self.LONG):
                new = model.generate(seed, **options)
                with mock.patch.object(model, "_late_events", lambda _seed, events: list(events)):
                    drawn = model.generate(seed, **options)
                expected = (list(drawn["events"]) if seed in model.LONG_TIER_SEEDS
                            else model._late_events(seed, drawn["events"]))
                self.assertEqual(new["events"], expected, (seed, options))
                self.assertEqual({key: value for key, value in new.items() if key != "events"},
                                 {key: value for key, value in drawn.items() if key != "events"})


class Round33(unittest.TestCase):
    """R33: closing the case is never advised before one more real run (review 32, finding 1).  Declining the named
    ``more_info`` task, or reviewing a refusal, leaves the case ``escalation_ready``; only the next real run builds its
    complaint pack, and then the ``dead_address`` task closes.  So the refusal and the ``tasks list`` line of a stuck letter's
    task say, in both branches, to try the task again after the next real run, and only then to close the case; the list line
    never starts with ``cases close``.  Real functions behind the commands, model home, loopback SMTP.  Each test is RED on
    8f9d101 by an assertion: there the refusal holds no "after the next real run", and with no other open task the list line
    starts with ``cases close``."""

    RUN = ("run_real",)
    # R35: the next real run, after fixing what health shows stops a run before the follow-up step (no exit codes; R34 named 20)
    # R36 (review 35, finding 3): H015 (templates changed since the last sample review) is named too
    # R37 (review 36, finding 2): and the latest run report, which names a step that fails after preflight on every run
    NEXT_RUN = ("let the next real run of the program happen (`python -m brokerrights auto --send`, or the scheduled daily run) "
                "after fixing what `python -m brokerrights health` shows stops a run before the follow-up step (H014: KILL is "
                "present; H004: no valid consent; H005: the mail password is not set for the run; H015: the templates changed "
                "since the last sample review; H022: no scheduler proof; or an error finding), and check that the latest run "
                "report names no failed step (H010 also warns when runs keep failing), then try this task again")
    # R35: said before the closing advice, only once a real run reached the follow-up step after the case last changed
    RUN_SEEN = ("a real run of the program reached the follow-up step after this case last changed, and nothing of the "
                "program's follows the case any more; ")
    CLOSE = "python -m brokerrights cases close"
    DECLINE = ("more_info_done", 0, "declined")
    # replay C (``_orch/decl2.py``): a refusal attributed by domain waits for review; the review answers it ``refused``
    REFUSAL = ("reply", 0, "refused", "domain")
    REVIEW = ("review", 0, "refused")

    @staticmethod
    def _play(slugs, events, act_at):
        """Play *events*; after the event at each step in *act_at*, call act_at[step](runner, log)."""
        log = {}

        def probe(runner, step, event):
            if step in act_at:
                act_at[step](runner, log)

        model.play(list(slugs), list(events), probe, False)
        return log

    @staticmethod
    def _stuck(key):
        """An act that records, under *key*, the refusal of ``tasks done`` on the open dead_address task and its tasks-list line,
        and the ids of the case's other open tasks.  The refusal writes nothing (``tasks.done`` raises inside its transaction)."""
        def act(runner, log):
            from brokerrights import tasks
            conn = runner._conn()
            try:
                dead = Round29._stuck_task(conn)
                if dead is None:
                    return
                log["dead"], log["case"], log["case_id"] = int(dead["id"]), dead["case_ref"], int(dead["case_id"])
                log["others"] = [int(row[0]) for row in conn.execute(
                    "SELECT id FROM human_tasks WHERE case_id = ? AND status = 'open' AND id <> ? ORDER BY id",
                    (dead["case_id"], dead["id"]))]
                log["more_info"] = [int(row[0]) for row in conn.execute(
                    "SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open' ORDER BY id",
                    (dead["case_id"],))]
                log[key] = (Round32._refusal(conn, dead["id"], runner.day),
                            tasks._task_summary(conn, dead, runner.day)["done_command"])
            finally:
                conn.close()
        return act

    @staticmethod
    def _after_run(runner, log):
        """After the next real run: try the same task again (None = it closed), and read the case's complaint packs."""
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            log["after_run"] = Round32._refusal(conn, log["dead"], runner.day)
            log["packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
        finally:
            conn.close()

    def _waits_for_the_next_run(self, refused, command):
        """The refusal and the list line both hold the retry after the next real run and (R35) name no closing at all: no real
        run has reached the follow-up step since the case last changed."""
        self.assertIsNotNone(refused, "tasks done was accepted although nothing follows the case")
        for text in (refused, command):
            self.assertIn(self.NEXT_RUN, text)  # RED on 8f9d101: no such retry there
            self.assertNotIn(self.CLOSE, text)
            self.assertNotIn(self.RUN_SEEN, text)
        self.assertFalse(command.startswith(self.CLOSE), command)

    def test_a_right_after_declining_more_info_both_texts_wait_for_the_next_real_run_and_that_run_closes_the_task(self):
        """Replay A of review 32: the more_info task declined, the dead_address task tried at once."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [self.DECLINE, self.RUN]
        log = self._play(["pt-people"], events, {n: self._stuck("declined"), n + 1: self._after_run})
        self.assertIn("declined", log, "no dead_address task was open right after declining")
        self.assertEqual(log["more_info"], [], "the declined more_info task is still open")
        refused, command = log["declined"]
        self.assertNotIn("first work", refused)  # finding 1: the retry lands in the branch without other tasks
        self._waits_for_the_next_run(refused, command)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)
        self.assertIsNone(log["after_run"], "the dead_address task is still refused after the next real run: "
                          + str(log["after_run"]))
        self.assertIn(("other", "ready"), log["packs"])

    def test_c_right_after_a_refusal_is_reviewed_both_texts_wait_for_the_next_real_run_and_that_run_closes_the_task(self):
        """Replay C of review 32 (``refused`` through the review task): the other open task is named first, then the retry."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [self.REFUSAL, self.RUN, self.REVIEW, self.RUN]
        log = self._play(["pt-people"], events, {n + 2: self._stuck("reviewed"), n + 3: self._after_run})
        self.assertIn("reviewed", log, "no dead_address task was open right after the review")
        self.assertEqual(len(log["more_info"]), 1, log["more_info"])
        refused, command = log["reviewed"]
        named = f"task {log['more_info'][0]} (more_info)"
        self._waits_for_the_next_run(refused, command)
        for text in (refused, command):
            self.assertIn(named, text)
            self.assertLess(text.index(named), text.index(self.NEXT_RUN), text)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks show {log['more_info'][0]}  # "), command)
        self.assertIsNone(log["after_run"], "the dead_address task is still refused after the next real run: "
                          + str(log["after_run"]))
        self.assertIn(("refusal", "ready"), log["packs"])

    def test_a_stuck_case_with_no_other_open_task_says_to_retry_after_the_next_real_run_before_cases_close(self):
        """Round32's access shape: no other open task of the case at all.  R35: real runs reached the follow-up step after the
        letter got stuck (the shape ends with two weekly runs after the third failed attempt), so closing is advised, with no
        retry before it; the list line still starts with this task's own ``tasks done``."""
        slugs, events, _kind = Round29.SHAPES["access"]
        log = Round32._at_end(slugs, events, self._stuck("stuck"))
        self.assertIn("stuck", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertEqual(log["others"], [])
        refused, command = log["stuck"]
        self.assertNotIn("first work", refused)
        for text in (refused, command):
            self.assertIn(self.RUN_SEEN + "write to the broker yourself, then `" + self.CLOSE, text)
            self.assertNotIn(self.NEXT_RUN, text)
            self.assertIn("a closed case cannot be opened again", text)
        self.assertFalse(command.startswith(self.CLOSE), command)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)
        self.assertTrue(command.endswith(f": python -m brokerrights tasks done {log['dead']}"), command)


class Round34(unittest.TestCase):
    """R34 (review 33): the retry waits for a real run the kill switch does not stop (finding 1), and closing is advised only if
    the task is still refused after that run AND the refusal names no other task (finding 2).  A run that ends with exit code
    20 (``Paused`` in ``preflight``, health H014) stops before ``followup``, so it builds no complaint pack; a case closed after
    it loses the pack the first unpaused run would build.  Exit codes 30 and 40 are not named: 40 also comes from the send step,
    after ``followup`` ran.  Real functions behind the commands, model home, loopback SMTP.  Each test is RED on e286bc3 by an
    assertion: there the texts name no kill switch, no exit code 20 and no H014, and say "only if it is still refused, ".
    R35: the same replays, read with the R35 rule: no exit code is named, H014 is named among the health findings that stop a run
    before the follow-up step, closing is named only once the program has seen a real run reach that step after the case last
    changed, and never while another task is named."""

    KILL_WORDS = ("H014: KILL is present",)
    CLOSE = Round33.CLOSE
    WRITE = "write to the broker yourself, then `"

    @classmethod
    def setUpClass(cls):
        """Replay A of review 32 (the more_info task declined), once.  Right after the decline, with KILL present: the refusal,
        the tasks-list line and H009's advice; then one real run (``auto --send``) and the same task tried again; then KILL is
        removed and the next real run of the replay follows."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [Round33.DECLINE, Round33.RUN]
        cls.log = Round33._play(["pt-people"], events, {n: cls._paused, n + 1: Round33._after_run})

    @staticmethod
    def _paused(runner, log):
        from brokerrights import errors, health, paths
        kill = runner.home / paths.KILL_NAME
        util.atomic_write(kill, b"test stop\n")
        try:
            Round33._stuck("paused")(runner, log)
            if "dead" not in log:
                return
            conn = runner._conn()
            try:
                out = []  # the task is old enough for H009 on a later day; _work only reads
                health._work(conn, runner.day + _dt.timedelta(days=health.TASK_MAX_DAYS + 1), out)
                log["h009"] = next((item["fix"] for item in out if item["code"] == "H009"), None)
            finally:
                conn.close()
            try:
                log["paused_code"] = routine._execute(send=True, offline=True)[0]
            except Exception as exc:  # recorded, so the test fails by an assertion
                log["paused_code"] = f"raised {exc!r}"
            log["paused_expected"] = errors.PAUSED
            conn = runner._conn()
            try:
                log["paused_after"] = Round32._refusal(conn, log["dead"], runner.day)
                log["paused_packs"] = [tuple(row) for row in conn.execute(
                    "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
            finally:
                conn.close()
        finally:
            kill.unlink()

    def _kill_words_and_no_close(self, text):
        """R35: H014 is named among the findings that stop a run before the follow-up step; no exit code, no closing."""
        self.assertIsNotNone(text)
        for words in self.KILL_WORDS:
            self.assertIn(words, text)
        self.assertNotIn("exit code", text)
        self.assertNotIn(self.CLOSE, text)

    def test_a_with_the_kill_switch_active_the_refusal_and_the_list_line_name_h014_and_no_cases_close(self):
        log = self.log
        self.assertIn("paused", log, "no dead_address task was open right after declining")
        refused, command = log["paused"]
        self.assertIsNotNone(refused, "tasks done was accepted although nothing follows the case")
        for text in (refused, command):
            self._kill_words_and_no_close(text)
            self.assertIn(Round33.NEXT_RUN, text)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)
        self.assertFalse(command.startswith(self.CLOSE), command)

    def test_b_a_run_stopped_by_the_kill_switch_ends_with_exit_code_20_builds_no_pack_and_the_task_stays_refused(self):
        """What the words say is true: the paused run does nothing, the first unpaused run builds the pack and the task closes."""
        log = self.log
        self.assertIn("paused", log, "no dead_address task was open right after declining")
        self.assertEqual(log["paused_code"], log["paused_expected"])
        self.assertNotIn(("other", "ready"), log["paused_packs"])
        self._kill_words_and_no_close(log["paused_after"])  # still refused, and it still names no closing
        self.assertIsNone(log["after_run"], "the dead_address task is still refused after the first unpaused run: "
                          + str(log["after_run"]))
        self.assertIn(("other", "ready"), log["packs"])

    def test_c_h009_names_the_findings_that_stop_a_run_and_closes_only_when_the_refusal_says_so(self):
        fix = self.log.get("h009")
        self.assertIsNotNone(fix, "H009 did not fire for the open dead_address task")
        for code in ("H014", "H004", "H005", "H015", "H022"):  # R36 (review 35, finding 3): H015 too
            self.assertIn(code, fix)
            self.assertLess(fix.index(code), fix.index("'cases close REF --reason TEXT'"), fix)
        self.assertIn("(H014, H004, H005, H015, H022, or an error finding)", fix)  # R36: killer of R36G
        self.assertNotIn("exit code", fix)
        # R37 (review 36, finding 1): the signal is that the refusal names cases close, not a sentence of the refusal
        self.assertIn("close the case only when the refusal itself names 'cases close'", fix)
        self.assertNotIn("refusal itself says", fix)
        self.assertNotIn("only if it is still refused", fix)

    def test_d_with_no_other_open_task_the_closing_step_follows_a_real_run_the_program_has_seen(self):
        """Round32's access shape: no other open task of the case at all (the run_seen branch of ``_stuck_sentence``)."""
        slugs, events, _kind = Round29.SHAPES["access"]
        log = Round32._at_end(slugs, events, Round33._stuck("stuck"))
        self.assertIn("stuck", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertEqual(log["others"], [])
        refused, command = log["stuck"]
        self.assertNotIn("first work", refused)
        for text in (refused, command):
            self.assertIn(Round33.RUN_SEEN + self.WRITE + self.CLOSE, text)
            self.assertNotIn("only if it is still refused", text)

    def test_e_with_another_open_task_no_closing_is_named(self):
        """Replay C of review 32: the more_info task is named first (the branch with other tasks), and no closing at all."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [Round33.REFUSAL, Round33.RUN, Round33.REVIEW, Round33.RUN]
        log = Round33._play(["pt-people"], events, {n + 2: Round33._stuck("reviewed")})
        self.assertIn("reviewed", log, "no dead_address task was open right after the review")
        self.assertEqual(len(log["more_info"]), 1, log["more_info"])
        refused, command = log["reviewed"]
        named = f"task {log['more_info'][0]} (more_info)"
        for text in (refused, command):
            self.assertNotIn(self.CLOSE, text)
            self.assertIn(named + "; then " + Round33.NEXT_RUN, text)


class Round35(unittest.TestCase):
    """R35 (probe 34): the program itself decides when closing a stuck letter's case is safe.  The refusal of the task, and its
    ``tasks list`` line, name ``cases close`` only when the program's own database shows a real (``--send``) run that reached the
    follow-up step without failing there (``runs.followup_ok = 1``, migration 0010) and started after the case last changed
    (``tasks._last_change``: the case row, every worked task of the case, every letter of the case), and no other task is
    named.  Until then they ask for the next real run, after fixing what ``health`` shows stops a run before the follow-up step
    (H014, H004, H005, H015 since R36, H022), and name no closing.  Real functions behind the commands, model home, loopback SMTP.  Each test is
    RED on S34 by an assertion: there the refusal always ends in "... cases close", never says that a run was seen, and the
    ``runs`` table has no ``followup_ok`` column."""

    CLOSE = Round33.CLOSE
    WRITE = "write to the broker yourself, then `"

    @classmethod
    def setUpClass(cls):
        """Three replays, once each; no act closes or changes a task, case or letter that a later act or test reads (R35b):
        every ``tasks done`` here is tried with ``_try``, which rolls back before the task is closed.  (1) Replay A of review
        32 (the more_info task declined), then a day, then one real run: after the day, a dry run, an invented dry run row, a
        send run the kill switch stops and a send run with every consent revoked (none of them reaches followup, so none
        changes the case), each followed by the refusal; then the replay's own run.  (2) The same replay with, after the day,
        a send run whose complaint pack cannot be built (it reaches followup, so it resumes the paused access date: a replay
        of its own); then the replay's own run, which builds the pack.  (3) Round29's access shape (nothing else follows the
        case, runs went on after the letter got stuck): the refusal, then the same with another open task of the case, then
        with each part of the last change moved after every run."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [Round33.DECLINE, ("time", 1), Round33.RUN]
        cls.log = Round33._play(["pt-people"], events,
                                {n: cls._stuck("declined"), n + 1: cls._stopped_runs, n + 2: cls._full_run})
        cls.nopack = Round33._play(["pt-people"], events,
                                   {n: cls._declined_dates, n + 1: cls._nopack_run, n + 2: cls._after_nopack})
        slugs, shape, _kind = Round29.SHAPES["access"]
        cls.seen = Round32._at_end(slugs, shape, cls._seen)

    # ----- helpers ----------------------------------------------------------------------------------------------------------

    class _Accepted(Exception):
        """Raised in place of ``tasks._close``: ``tasks.done`` got past every refusal; its transaction rolls back."""

    @staticmethod
    def _try(conn, task_id, day):
        """R35b: ``Round32._refusal`` without the commit.  ``tasks.done`` runs as written up to its first write (the task row
        read, ``_refuse_stuck``, the outcome check); there ``_close`` raises ``_Accepted`` inside ``db.transaction``, which
        rolls back.  The refusal text, or ``None`` when ``tasks done`` would have been accepted; nothing is written."""
        from brokerrights import tasks
        from brokerrights.errors import UsageError

        def accepted(*_args, **_kwargs):
            raise Round35._Accepted()

        with mock.patch.object(tasks, "_close", accepted):
            try:
                tasks.done(conn, int(task_id), outcome="address fixed", today=day)
            except UsageError as exc:
                return str(exc)
            except Round35._Accepted:
                return None
        return "tasks done returned without closing the task"

    @staticmethod
    def _stuck(key):
        """``Round33._stuck`` with ``_try`` in place of ``Round32._refusal``: the refusal (or ``None``) and the tasks-list line
        under *key*, and the case's other open tasks; nothing is written, also when ``tasks done`` would be accepted."""
        def act(runner, log):
            from brokerrights import tasks
            conn = runner._conn()
            try:
                dead = Round29._stuck_task(conn)
                if dead is None:
                    return
                log["dead"], log["case"], log["case_id"] = int(dead["id"]), dead["case_ref"], int(dead["case_id"])
                log["others"] = [int(row[0]) for row in conn.execute(
                    "SELECT id FROM human_tasks WHERE case_id = ? AND status = 'open' AND id <> ? ORDER BY id",
                    (dead["case_id"], dead["id"]))]
                log["more_info"] = [int(row[0]) for row in conn.execute(
                    "SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open' ORDER BY id",
                    (dead["case_id"],))]
                log[key] = (Round35._try(conn, dead["id"], runner.day),
                            tasks._task_summary(conn, dead, runner.day)["done_command"])
            finally:
                conn.close()
        return act

    @staticmethod
    def _line(conn, task_id, day):
        """The refusal (``_try``) and the tasks-list line of one task, read now."""
        from brokerrights import tasks
        row = conn.execute("SELECT * FROM human_tasks WHERE id = ?", (int(task_id),)).fetchone()
        return Round35._try(conn, task_id, day), tasks._task_summary(conn, row, day)["done_command"]

    @staticmethod
    def _runs(conn):
        """The run rows as dicts, oldest first, or a string when the table has no ``followup_ok`` column (S34)."""
        try:
            return [dict(row) for row in conn.execute(
                "SELECT id, mode, exit_code, followup_ok, summary_json FROM runs ORDER BY id").fetchall()]
        except sqlite3.OperationalError as exc:
            return f"no followup_ok column: {exc}"

    @staticmethod
    def _read(runner, log, key):
        """The refusal and list line (``_stuck``, nothing written), the newest run row and the case's packs, under *key*."""
        Round35._stuck(key)(runner, log)
        conn = runner._conn()
        try:
            rows = Round35._runs(conn)
            log[key + "_run"] = rows[-1] if isinstance(rows, list) and rows else rows
            log[key + "_packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
        finally:
            conn.close()

    @staticmethod
    def _execute(send):
        try:
            return routine._execute(send=send, offline=True)[0]
        except Exception as exc:  # recorded, so the test fails by an assertion
            return f"raised {exc!r}"

    @staticmethod
    def _stopped_runs(runner, log):
        from brokerrights import errors, paths
        if "dead" not in log:
            return
        log["codes"] = {"paused": errors.PAUSED, "not_ready": errors.NOT_READY}
        # (e) a dry run (auto without --send): it works on a throwaway copy and builds nothing here
        log["dry_code"] = Round35._execute(False)
        Round35._read(runner, log, "dry")
        # (e) an invented dry run row, later than every change and marked as if its followup had passed; removed at once
        later = f"{runner.day + _dt.timedelta(days=1)}T12:00:00Z"
        conn = runner._conn()
        try:
            try:
                row = conn.execute("INSERT INTO runs (started_at, finished_at, mode, exit_code, followup_ok) "
                                   "VALUES (?, ?, 'dry', 0, 1)", (later, later)).lastrowid
            except sqlite3.OperationalError as exc:
                row, log["dry_row"] = None, f"not inserted: {exc}"
            else:
                log["dry_row"] = "inserted"
            log["dry_row_refusal"] = Round35._try(conn, log["dead"], runner.day)
            if row is not None:
                conn.execute("DELETE FROM runs WHERE id = ?", (row,))
        finally:
            conn.close()
        # (b) a send run the kill switch stops in preflight (exit code 20)
        kill = runner.home / paths.KILL_NAME
        util.atomic_write(kill, b"test stop\n")
        try:
            log["kill_code"] = Round35._execute(True)
        finally:
            kill.unlink()
        Round35._read(runner, log, "kill")
        # (a) a send run with every consent revoked: no subject with valid consent (preflight, exit code 30)
        conn = runner._conn()
        try:
            ids = [int(row[0]) for row in conn.execute("SELECT id FROM consents WHERE revoked_at IS NULL")]
            conn.execute("UPDATE consents SET revoked_at = ? WHERE revoked_at IS NULL", (f"{runner.day}T12:00:00Z",))
        finally:
            conn.close()
        try:
            log["consent_code"] = Round35._execute(True)
        finally:
            conn = runner._conn()
            try:
                conn.executemany("UPDATE consents SET revoked_at = NULL WHERE id = ?", [(i,) for i in ids])
            finally:
                conn.close()
        Round35._read(runner, log, "consent")
        # (f) the send run whose complaint pack cannot be built has a replay of its own (``_nopack_run``): it reaches followup,
        # which resumes the paused access date, so it would change what the replay's own run (test c) is judged on

    @staticmethod
    def _full_run(runner, log):
        """``Round33._after_run`` with ``_try``: after the replay's own run, the task tried again (``None``: it would close;
        nothing is written) and the case's packs; and the newest run row."""
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            log["after_run"] = Round35._try(conn, log["dead"], runner.day)
            log["packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
            rows = Round35._runs(conn)
            log["full_run"] = rows[-1] if isinstance(rows, list) and rows else rows
        finally:
            conn.close()

    _DATES = ("SELECT id, kind, status, due_date, paused_from, paused_days FROM deadlines WHERE case_id = ?"
              " AND kind IN ('statutory_response', 'extended_response') ORDER BY id")

    @staticmethod
    def _declined_dates(runner, log):
        """Right after declining (replay 2): the refusal and list line, and the case's response dates (the access date
        stands paused, Round32.MORE_INFO)."""
        Round35._stuck("declined")(runner, log)
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            log["declined_dates"] = [dict(row) for row in conn.execute(Round35._DATES, (log["case_id"],))]
        finally:
            conn.close()

    @staticmethod
    def _nopack_run(runner, log):
        """(f) A send run that reaches followup, but the complaint pack cannot be built (``complaints.build_ready`` counts it).
        Then: the refusal and list line, the run row and packs (``_read``), the case's stage and response dates, and whether
        ``tasks._run_reached_followup`` holds.  Then the same refusal with the paused access date put back as it stood before
        that run (the one thing the run's followup changed for this case besides the run row), and the dates restored."""
        from brokerrights import complaints, tasks
        if "dead" not in log:
            return
        with mock.patch.object(complaints, "build_pack", side_effect=OSError("invented: the pack folder cannot be written")):
            log["nopack_code"] = Round35._execute(True)
        Round35._read(runner, log, "nopack")
        conn = runner._conn()
        try:
            log["nopack_stage"] = conn.execute("SELECT stage FROM cases WHERE id = ?", (log["case_id"],)).fetchone()[0]
            after = [dict(row) for row in conn.execute(Round35._DATES, (log["case_id"],))]
            log["nopack_dates"] = after
            seen = getattr(tasks, "_run_reached_followup", None)
            log["nopack_seen"] = "no tasks._run_reached_followup" if seen is None else seen(conn, log["case_id"])
            before = {row["id"]: row for row in log.get("declined_dates", [])}
            moved = [row for row in after if row["id"] in before and before[row["id"]]["paused_from"] is not None]
            for row in moved:
                old = before[row["id"]]
                conn.execute("UPDATE deadlines SET status = ?, due_date = ?, paused_from = ?, paused_days = ? WHERE id = ?",
                             (old["status"], old["due_date"], old["paused_from"], old["paused_days"], row["id"]))
            log["nopack_paused"] = Round35._line(conn, log["dead"], runner.day)
            for row in moved:
                conn.execute("UPDATE deadlines SET status = ?, due_date = ?, paused_from = ?, paused_days = ? WHERE id = ?",
                             (row["status"], row["due_date"], row["paused_from"], row["paused_days"], row["id"]))
            log["nopack_back"] = Round35._line(conn, log["dead"], runner.day)
            log["nopack_dates_back"] = [dict(row) for row in conn.execute(Round35._DATES, (log["case_id"],))]
        finally:
            conn.close()

    @staticmethod
    def _after_nopack(runner, log):
        """After the replay's own run (replay 2): the pack the failed run could not build, the run row, the task."""
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            log["retry_packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
            rows = Round35._runs(conn)
            log["retry_run"] = rows[-1] if isinstance(rows, list) and rows else rows
            log["retry"] = Round35._try(conn, log["dead"], runner.day)
        finally:
            conn.close()

    @staticmethod
    def _seen(runner, log):
        """At the end of the access shape: the refusal; with another open task of the case; with each part of the last change
        moved after every run (then put back); with the case row stamped in the same second as the newest send run."""
        from brokerrights import tasks
        Round35._stuck("stuck")(runner, log)
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            dead = conn.execute("SELECT t.*, c.ref AS case_ref FROM human_tasks t JOIN cases c ON c.id = t.case_id "
                                "WHERE t.id = ?", (log["dead"],)).fetchone()
            case_id = int(dead["case_id"])

            def both():
                return (Round35._try(conn, log["dead"], runner.day),
                        tasks._task_summary(conn, dead, runner.day)["done_command"])

            other = tasks.open_task(conn, "more_info", case_id=case_id, broker_id=dead["broker_id"], key="r35-other", payload={})
            log["other"] = int(other)
            log["with_other"] = both()
            conn.execute("DELETE FROM human_tasks WHERE id = ?", (other,))
            later = f"{runner.day + _dt.timedelta(days=1)}T12:00:00Z"
            case_stamp = conn.execute("SELECT updated_at FROM cases WHERE id = ?", (case_id,)).fetchone()[0]
            letter = conn.execute("SELECT id, updated_at FROM requests WHERE case_id = ? AND ref = ?",
                                  (case_id, str(dead["task_key"]))).fetchone()
            log["moved"] = {}
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (later, case_id))
            log["moved"]["case"] = both()
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (case_stamp, case_id))
            conn.execute("UPDATE requests SET updated_at = ? WHERE id = ?", (later, int(letter["id"])))
            log["moved"]["letter"] = both()
            conn.execute("UPDATE requests SET updated_at = ? WHERE id = ?", (letter["updated_at"], int(letter["id"])))
            worked = tasks.open_task(conn, "more_info", case_id=case_id, broker_id=dead["broker_id"], key="r35-worked",
                                     payload={})
            conn.execute("UPDATE human_tasks SET status = 'done', done_at = ? WHERE id = ?", (later, worked))
            log["moved"]["task"] = both()
            conn.execute("DELETE FROM human_tasks WHERE id = ?", (worked,))
            newest = conn.execute("SELECT MAX(started_at) FROM runs WHERE mode = 'send'").fetchone()[0]
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (newest, case_id))
            log["moved"]["same_second"] = both()
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (case_stamp, case_id))
            log["back"] = both()
        finally:
            conn.close()

    def _no_close(self, text, *words):
        self.assertIsNotNone(text, "tasks done was accepted although nothing follows the case")
        self.assertNotIn(self.CLOSE, text)  # RED on S34: there every refusal ends in "... cases close REF --reason TEXT"
        self.assertNotIn(Round33.RUN_SEEN, text)
        self.assertNotIn("exit code", text)
        self.assertIn(Round33.NEXT_RUN, text)
        for word in words:
            self.assertIn(word, text)

    # ----- the tests --------------------------------------------------------------------------------------------------------

    def test_a_consent_revoked_the_stopped_send_run_leaves_no_cases_close_and_names_h004(self):
        """Probe 34: the next ``auto --send`` stops in preflight with exit code 30 and builds no pack; the refusal must not
        advise closing (S34 did, after "only if it is still refused after that run")."""
        log = self.log
        self.assertIn("consent", log, "no dead_address task was open after declining")
        refused, command = log["declined"]
        self._no_close(refused)  # right after the decline, in the same second as the last run (killer of R35D)
        self._no_close(command)
        self.assertEqual(log["consent_code"], log["codes"]["not_ready"])
        self.assertNotIn(("other", "ready"), log["consent_packs"])
        refused, command = log["consent"]
        self._no_close(refused, "H004: no valid consent")
        self._no_close(command, "H004: no valid consent")
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)

    def test_b_kill_switch_the_stopped_send_run_leaves_no_cases_close_and_names_h014(self):
        log = self.log
        self.assertIn("kill", log, "no dead_address task was open after declining")
        self.assertEqual(log["kill_code"], log["codes"]["paused"])
        self.assertNotIn(("other", "ready"), log["kill_packs"])
        refused, command = log["kill"]
        self._no_close(refused, "H014: KILL is present")
        self._no_close(command, "H014: KILL is present")
        self.assertFalse(command.startswith(self.CLOSE), command)

    def test_c_after_the_next_full_run_the_task_closes_the_pack_is_ready_and_only_that_run_is_marked(self):
        """As Round33: the replay's own run builds the pack and the task closes.  That run is marked as having reached the
        follow-up step without failing there; the runs stopped in preflight are not.  R36 (review 35, finding 1): the run whose
        pack failed is marked too; the pack still owed is judged per case (``complaints.pack_owed``), not per run."""
        log = self.log
        self.assertIn("kill", log, "no dead_address task was open after declining")
        self.assertIn("nopack", self.nopack, "no dead_address task was open after declining (replay 2)")
        runs = {key: log.get(key) for key in ("kill_run", "consent_run", "full_run")}
        runs["nopack_run"] = self.nopack.get("nopack_run")  # R35b: the failed-pack run has a replay of its own
        for key, row in runs.items():
            self.assertIsInstance(row, dict, f"{key}: {row!r}")  # RED on S34: no followup_ok column
        for key in ("kill_run", "consent_run"):
            self.assertEqual((log[key]["mode"], log[key]["followup_ok"]), ("send", 0), log[key])
            self.assertEqual(json.loads(log[key]["summary_json"])["steps"], ["preflight"], log[key])
        self.assertEqual((runs["nopack_run"]["mode"], runs["nopack_run"]["followup_ok"]), ("send", 1), runs["nopack_run"])  # R36
        self.assertEqual((log["full_run"]["mode"], log["full_run"]["followup_ok"]), ("send", 1), log["full_run"])
        self.assertIsNone(log["after_run"], "the dead_address task is still refused after the next full run: "
                          + str(log["after_run"]))
        self.assertIn(("other", "ready"), log["packs"])

    def test_d_a_full_run_after_the_last_change_with_nothing_following_advises_cases_close(self):
        log = self.seen
        self.assertIn("stuck", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertEqual(log["others"], [])
        refused, command = log["stuck"]
        for text in (refused, command):
            self.assertIn(Round33.RUN_SEEN + self.WRITE + f"{self.CLOSE} {log['case']} --reason TEXT", text)  # RED on S34
            self.assertIn("a closed case cannot be opened again", text)
            self.assertNotIn(Round33.NEXT_RUN, text)
        self.assertFalse(command.startswith(self.CLOSE), command)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)
        self.assertEqual(log["back"], log["stuck"])  # the stamps were put back as they were

    def test_e_a_dry_run_does_not_count(self):
        log = self.log
        self.assertIn("dry", log, "no dead_address task was open after declining")
        self.assertNotIn(("other", "ready"), log["dry_packs"])  # the dry run built its pack in the throwaway copy only
        refused, command = log["dry"]
        self._no_close(refused)
        self._no_close(command)
        self.assertEqual(log["dry_row"], "inserted")  # RED on S34: no followup_ok column
        self._no_close(log["dry_row_refusal"])  # killer of R35B: a dry row, even marked and later, never counts

    def test_f_a_send_run_whose_complaint_pack_could_not_be_built_does_not_count(self):
        """R35b (Main, r35 run): after the failed-pack run ``tasks done`` is accepted, and rightly.  That run is the first to
        reach followup after the decline; ``followup._resume_paused`` (``_resume_date``: the more_info task is done, declined
        or not) restarts the paused access date, a live date the program still acts on (``tasks._something_follows`` (b)).
        The pack is not lost: the case stays ``escalation_ready`` with no complaint row (``build_pack`` writes the row only
        after the files), so ``complaints.build_ready`` builds it on the next run.  R36 (review 35, finding 1): the run itself
        counts (``followup_ok = 1``), and the pack still owed is read per case: with the access date put back as it stood, the
        refusal still names no closing (it says the pack could not be built, Round36)."""
        log = self.nopack
        self.assertIn("nopack", log, "no dead_address task was open after declining (replay 2)")
        self.assertIsInstance(log["nopack_run"], dict, log["nopack_run"])  # RED on S34: no followup_ok column
        self.assertEqual((log["nopack_run"]["mode"], log["nopack_run"]["followup_ok"]), ("send", 1), log["nopack_run"])  # R36
        self.assertIs(log["nopack_seen"], True)  # R36 (RED on S34: no _run_reached_followup)
        self.assertNotIn(("other", "ready"), log["nopack_packs"])
        self.assertEqual(log["nopack_stage"], "escalation_ready")
        # what follows the case after that run: the access date, paused before it and resumed by it
        self._no_close(log["declined"][0])
        paused = [row["id"] for row in log["declined_dates"] if row["status"] == "open" and row["paused_from"] is not None]
        self.assertTrue(paused, log["declined_dates"])
        after = {row["id"]: row for row in log["nopack_dates"]}
        for date_id in paused:
            self.assertEqual((after[date_id]["status"], after[date_id]["paused_from"]), ("open", None), after[date_id])
        self.assertIsNone(log["nopack"][0], "tasks done is refused although the resumed access date follows the case")
        # without that date, the failed-pack run leaves the refusal waiting for the next run (the S35 check of this test); R36:
        # because the pack is still owed to this case, not because the run is unmarked
        refused, command = log["nopack_paused"]
        self._no_close(refused)  # RED on S34: there the refusal ends in "... cases close"; killer of R36B
        self._no_close(command)
        self.assertEqual(log["nopack_back"], log["nopack"])  # the dates were put back as the run left them
        self.assertEqual(log["nopack_dates_back"], log["nopack_dates"])
        # the next run builds the pack the failed run could not; that run counts, and the task closes
        self.assertIn(("other", "ready"), log["retry_packs"])
        self.assertEqual((log["retry_run"]["mode"], log["retry_run"]["followup_ok"]), ("send", 1), log["retry_run"])
        self.assertIsNone(log["retry"], log["retry"])

    def test_g_a_later_change_of_the_case_its_letter_or_a_worked_task_takes_the_closing_advice_back(self):
        log = self.seen
        self.assertIn("moved", log, "no dead_address task was open at the stuck state of the access shape")
        for part in ("case", "letter", "task", "same_second"):
            refused, command = log["moved"][part]
            self._no_close(refused)
            self._no_close(command)

    def test_h_with_another_open_task_closing_is_not_named_even_after_a_full_run(self):
        log = self.seen
        self.assertIn("with_other", log, "no dead_address task was open at the stuck state of the access shape")
        named = f"task {log['other']} (more_info)"
        refused, command = log["with_other"]
        for text in (refused, command):
            self._no_close(text, named)
            self.assertLess(text.index(named), text.index(Round33.NEXT_RUN), text)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks show {log['other']}  # "), command)

    def test_i_a_followup_counts_only_without_an_error_and_with_every_pack_it_tried_built(self):
        """``routine._followup_clean`` on invented step results: a failed breach lookup does not matter; an error of the step or
        of the complaint hook does.  R36 (review 35, finding 1): a pack that could not be built (``complaints.build_ready``
        counts it as ``failed``, over every case) no longer makes the run not count; it is judged per case."""
        clean = getattr(routine, "_followup_clean", None)
        self.assertIsNotNone(clean, "routine has no _followup_clean")  # RED on S34
        hooks = {"brokerrights.complaints": {"built": 1, "no_authority": 0, "failed": 0},
                 "brokerrights.breach": {"error": "invented: the lookup failed"}}
        self.assertTrue(clean({"messages": {}, "time": {}, "hooks": hooks}))
        self.assertFalse(clean({"error": "invented: the step failed"}))
        self.assertTrue(clean({"messages": {}, "time": {},
                               "hooks": {"brokerrights.complaints": {"built": 0, "no_authority": 0, "failed": 1}}}))  # R36
        self.assertFalse(clean({"messages": {}, "time": {}, "hooks": {"brokerrights.complaints": {"error": "invented"}}}))


class Round36(unittest.TestCase):
    """R36 (review 35).  Finding 1: a complaint pack still owed is a property of its own case (``complaints.pack_owed``), not
    of the run, so a pack that fails on every run in one case never holds back the closing advice of another case; the refusal
    of the case whose pack failed says what stops it (the run report's warning and the log line).  Finding 2: on a case paused
    because its broker is out of scope or disabled, a date that passed during the pause and will owe its reminder when the case
    resumes (``followup._held_reminder_due``, the rule of ``followup._resume_case``) follows the case, so its stuck letter's task
    closes as in v0.3.1 instead of advising ``cases close``.  Finding 3: H015 and "or an error finding" are named wherever the
    findings that stop a run before the follow-up step are listed.  Real functions behind the commands, model home, loopback
    SMTP.  Each test is RED on e29eb98 by an assertion (said per test); nothing here contacts anyone and every datum is
    invented.

    R36b (round 36 run on Main: R35A, R35B, R35C and R35N survived, because each of their killers replays a case owed a pack,
    and there ``complaints.pack_owed`` holds back ``cases close`` whatever ``_run_reached_followup`` answers).  Tests f to j
    replay a case owed no pack whose next real run still has work only the run gate protects: a reply under review whose
    ``review_reply`` task the person dismissed (the next run reopens that task, ``followup._handle_one``; the refusal then names
    it).  A missing run, a dry run (and an invented dry run row), a send run stopped by KILL or by consent, and a send run whose
    follow-up step failed must each leave the refusal without ``cases close``; the next clean run reopens the review task.
    Test k: a run whose classify step fails still reaches the follow-up step and counts, though its followup skipped the
    case's new reply; R36b holds such a reply per case (``tasks._reply_to_apply``)."""

    CLOSE = Round33.CLOSE
    WRITE = "write to the broker yourself, then `"
    NONE = ("R36-none",)  # ``model.play(only=...)``: an invariant no check names, so the replay goes on past any finding

    @classmethod
    def setUpClass(cls):
        """Five replays, once each.  (1) Round29's access shape (the stuck case Y, nothing else follows it): at its end a
        second case X of the same subject, ``escalation_ready`` and owed a pack, is invented, and Y changes; a day later one
        real run whose ``build_pack`` fails for X.  (2) Replay A of review 32 (the more_info task declined), a day, then a real
        run whose complaint pack cannot be built for the stuck case itself.  (3) Round32.MORE_INFO: the more_info task
        answered, the broker disabled, the case paused by the next real run, its access date passing during the pause.
        (4) R36b: Round29's reminder shape (the stuck reminder, nothing else follows, no other task, owed no pack), then a
        refusal tied to the case by the broker's domain only and a real run that opens its review task; the person dismisses
        that task; a day later the runs that must not count, then the replay's own run.  (5) R36b: the same shape, a day, a
        refusal threaded on the access letter and a real run whose classify step fails; then ``classify set`` on that reply;
        then the replay's own run."""
        slugs, shape, _kind = Round29.SHAPES["access"]
        n = len(shape)
        cls.other = cls._play(slugs, list(shape) + [("time", 1)], {n - 1: cls._other_case, n: cls._failing_run})
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [Round33.DECLINE, ("time", 1), Round33.RUN]
        cls.nopack = cls._play(["pt-people"], events, {n: Round35._declined_dates, n + 1: cls._nopack})
        cls.paused = cls._play(["pt-people"], list(Round32.MORE_INFO), {n - 1: cls._scope_paused})
        slugs, shape, _kind = Round29.SHAPES["reminder"]
        n = len(shape)
        events = list(shape) + [Round33.REFUSAL, Round33.RUN, ("time", 1), Round33.RUN]
        cls.review = cls._play(slugs, events, {n - 1: Round35._stuck("end"), n + 1: cls._dismissed,
                                               n + 2: cls._review_runs, n + 3: cls._reopened})
        events = list(shape) + [("time", 1), Round33.RUN]
        cls.unread = cls._play(slugs, events, {n - 1: Round35._stuck("end"), n: cls._unread_run, n + 1: Round35._full_run})

    # ----- helpers ----------------------------------------------------------------------------------------------------------

    @classmethod
    def _play(cls, slugs, events, act_at):
        """``Round33._play`` that goes on past an invariant finding (``only``): the acts below invent a case or move the
        date, which the model's checks may flag; what the tests judge is what the acts record."""
        log = {}

        def probe(runner, step, event):
            if step in act_at:
                act_at[step](runner, log)

        model.play(list(slugs), list(events), probe, False, only=cls.NONE)
        return log

    @staticmethod
    def _go(runner, day):
        """Move the model's day (and the product's ``BR_TODAY``) forward to *day*, inside an act."""
        runner.day = day
        os.environ["BR_TODAY"] = day.isoformat()

    # ----- finding 1, another case: the stuck case Y and a case X whose pack fails ---------------------------------------------

    @staticmethod
    def _other_case(runner, log):
        """End of the access shape (day D): Y's refusal advises closing (Round35 d).  A case X of the same subject with another
        broker, ``escalation_ready`` (reason ``other``) and with no pack, is invented; Y changes now (a stand-in for a stage
        note), so no run so far started after Y's last change.  Y's refusal and list line are read."""
        from brokerrights import authorities
        conn = runner._conn()
        try:
            dead = Round29._stuck_task(conn)
            if dead is None:
                return
            log["dead"], log["case"], log["case_id"] = int(dead["id"]), dead["case_ref"], int(dead["case_id"])
            mine = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (log["case_id"],)).fetchone())
            other_broker = conn.execute("SELECT id FROM brokers WHERE id <> ? ORDER BY id LIMIT 1",
                                        (mine["broker_id"],)).fetchone()[0]
            now = util.utcnow_iso()
            log["other_ref"] = "BR-R36XPACK"
            log["other_id"] = int(Round30._insert(conn, "cases", {
                "ref": log["other_ref"], "subject_id": mine["subject_id"], "broker_id": other_broker, "round": 1,
                "stage": "escalation_ready", "stage_reason": "other", "opened_at": now, "updated_at": now}, runner.day, mine))
            conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (now, log["case_id"]))
            conn.commit()
            subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (mine["subject_id"],)).fetchone()
            log["authority"] = authorities.for_subject(conn, subject) is not None
            log["before"] = Round35._line(conn, log["dead"], runner.day)
        finally:
            conn.close()

    @staticmethod
    def _failing_run(runner, log):
        """Day D+1: one real run in which ``build_pack`` fails (for X, the only case owed a pack).  Then the run row, X's stage
        and packs, ``complaints.pack_owed`` of X and of Y, and Y's refusal and list line; then X is removed."""
        from brokerrights import complaints
        if "other_id" not in log:
            return
        with mock.patch.object(complaints, "build_pack",
                               side_effect=OSError("invented: the pack folder cannot be written")) as built:
            log["code"] = Round35._execute(True)
        log["tried"] = [str(call.args[1]["ref"]) for call in built.call_args_list if len(call.args) > 1]
        conn = runner._conn()
        try:
            rows = Round35._runs(conn)
            log["run"] = rows[-1] if isinstance(rows, list) and rows else rows
            log["other_stage"] = conn.execute("SELECT stage FROM cases WHERE id = ?", (log["other_id"],)).fetchone()[0]
            log["other_packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ?", (log["other_id"],))]
            owed = getattr(complaints, "pack_owed", None)
            log["owed"] = None if owed is None else (owed(conn, log["other_id"]), owed(conn, log["case_id"]))
            log["after"] = Round35._line(conn, log["dead"], runner.day)
            try:
                for table in ("complaints", "human_tasks", "deadlines", "requests"):
                    conn.execute(f"DELETE FROM {table} WHERE case_id = ?", (log["other_id"],))
                conn.execute("DELETE FROM cases WHERE id = ?", (log["other_id"],))
                conn.commit()
            except sqlite3.Error as exc:  # recorded only: nothing below reads X
                log["cleanup"] = f"not removed: {exc}"
        finally:
            conn.close()

    def test_a_a_pack_that_fails_in_another_case_does_not_hold_back_the_closing_advice(self):
        """RED on e29eb98: there the run in which X's pack failed has ``followup_ok = 0`` (the hook's ``failed`` count is
        read per run), so Y's refusal still asks for the next real run instead of advising closing."""
        log = self.other
        self.assertIn("before", log, "no dead_address task was open at the stuck state of the access shape")
        self.assertTrue(log["authority"], "the subject's country has no authority entry: X would not be tried")
        for text in log["before"]:  # Y changed after every run so far: no closing yet
            self.assertIsNotNone(text)
            self.assertIn(Round33.NEXT_RUN, text)
            self.assertNotIn(self.CLOSE, text)
        self.assertIn(log["other_ref"], log["tried"])  # the run tried X's pack, and it failed
        self.assertEqual(log["other_stage"], "escalation_ready")
        self.assertEqual(log["other_packs"], [])
        self.assertIsInstance(log["run"], dict, log["run"])
        self.assertEqual((log["run"]["mode"], log["run"]["followup_ok"]), ("send", 1), log["run"])  # RED on e29eb98: 0
        self.assertEqual(log["owed"], (True, False))  # X is still owed its pack; Y is owed none
        refused, command = log["after"]
        for text in (refused, command):
            self.assertIsNotNone(text, "tasks done was accepted although nothing follows Y")
            self.assertIn(Round33.RUN_SEEN + self.WRITE + f"{self.CLOSE} {log['case']} --reason TEXT", text)  # RED on e29eb98
            self.assertNotIn("complaint pack for", text)  # X's failure is not Y's
            self.assertIn("a closed case cannot be opened again", text)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)

    # ----- finding 1, the case itself: its own pack fails ------------------------------------------------------------------

    @staticmethod
    def _nopack(runner, log):
        """Replay A, a day after the decline: a real run whose complaint pack cannot be built.  Its report and the error log
        lines of ``complaints``; the run row, stage, ``tasks._run_reached_followup``; then (as Round35 f) the access date the
        run resumed is put back paused as it stood before the run, so nothing else follows the case, and the refusal and list
        line are read; then the date is restored.  R44c: between the run and those readings the person confirms the
        restarted date (the run opened its confirm_date task) and, a day later, a second real run fails to build the pack
        again; the report, run row and readings are those of the second run."""
        import logging
        from brokerrights import complaints, tasks
        if "dead" not in log:
            return
        records = []
        handler = logging.Handler(level=logging.ERROR)
        handler.emit = records.append
        logger = logging.getLogger(complaints.__name__)
        logger.addHandler(handler)

        def failing_run():
            with mock.patch.object(complaints, "build_pack",
                                   side_effect=OSError("invented: the pack folder cannot be written")):
                try:
                    return routine._execute(send=True, offline=True)[:2]
                except Exception as exc:  # recorded, so the test fails by an assertion
                    return f"raised {exc!r}", {}
        try:
            log["nopack_first_code"] = failing_run()[0]
            # R44c: the run restarted the access date the decline left paused, a date a pause changed, so it opened a
            # confirm_date task (owner's ruling).  The person confirms the date shown (``tasks.done``, the function behind
            # the human-only command), as Round35._try reads tasks; then, a day later (a run counts only when it started
            # after the case last changed, and the confirmation is such a change), the next real run tries the pack again
            # and it fails again.  Without this step the refusal names that confirm_date task first and leaves the pack
            # out (the R36 rule for other open tasks); the person's way forward is the same: the task, then the next run.
            log["confirmed"], log["confirm_refused"] = [], []
            conn = runner._conn()
            try:
                for (task_id,) in conn.execute("SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'confirm_date' "
                                               "AND status = 'open' ORDER BY id", (log["case_id"],)).fetchall():
                    try:
                        tasks.done(conn, int(task_id), outcome="confirmed", today=runner.day)
                        log["confirmed"].append(int(task_id))
                    except Exception as exc:  # recorded, so the test fails by an assertion
                        log["confirm_refused"].append(f"{task_id}: {exc}")
                conn.commit()
            finally:
                conn.close()
            Round36._go(runner, runner.day + _dt.timedelta(days=1))
            code, data = failing_run()
        finally:
            logger.removeHandler(handler)
        log["nopack_code"] = code
        log["nopack_report"] = json.dumps(data, sort_keys=True, default=str)
        log["nopack_log"] = [record.getMessage() for record in records]
        conn = runner._conn()
        try:
            rows = Round35._runs(conn)
            log["nopack_run"] = rows[-1] if isinstance(rows, list) and rows else rows
            log["nopack_stage"] = conn.execute("SELECT stage FROM cases WHERE id = ?", (log["case_id"],)).fetchone()[0]
            log["nopack_packs"] = [tuple(row) for row in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ? ORDER BY id", (log["case_id"],))]
            log["nopack_seen"] = tasks._run_reached_followup(conn, log["case_id"])
            before = {row["id"]: row for row in log.get("declined_dates", [])}
            after = [dict(row) for row in conn.execute(Round35._DATES, (log["case_id"],))]
            moved = [row for row in after if row["id"] in before and before[row["id"]]["paused_from"] is not None]
            log["moved"] = len(moved)
            for row in moved:
                old = before[row["id"]]
                conn.execute("UPDATE deadlines SET status = ?, due_date = ?, paused_from = ?, paused_days = ? WHERE id = ?",
                             (old["status"], old["due_date"], old["paused_from"], old["paused_days"], row["id"]))
            log["nopack_paused"] = Round35._line(conn, log["dead"], runner.day)
            for row in moved:
                conn.execute("UPDATE deadlines SET status = ?, due_date = ?, paused_from = ?, paused_days = ? WHERE id = ?",
                             (row["status"], row["due_date"], row["paused_from"], row["paused_days"], row["id"]))
        finally:
            conn.close()

    def test_b_the_refusal_of_the_case_whose_pack_failed_says_what_stops_it_and_names_no_closing(self):
        """RED on e29eb98: there the refusal is the plain next-run advice; it names neither the pack nor the log line (and
        ``tasks._run_reached_followup`` is false, because the run is not marked)."""
        log = self.nopack
        self.assertIn("nopack_paused", log, "no dead_address task was open after declining (replay A)")
        # R44c: the person confirmed the restarted date the first failed-pack run asked about; the second run failed too
        self.assertEqual(log["confirm_refused"], [])
        self.assertTrue(log["confirmed"], "the run that restarted the access date opened no confirm_date task")
        self.assertTrue(log["moved"], "the run resumed no paused date: nothing to put back")
        self.assertEqual(log["nopack_stage"], "escalation_ready")
        self.assertNotIn(("other", "ready"), log["nopack_packs"])
        self.assertEqual((log["nopack_run"]["mode"], log["nopack_run"]["followup_ok"]), ("send", 1), log["nopack_run"])
        self.assertIs(log["nopack_seen"], True)  # RED on e29eb98: the run is not marked
        words = f"complaint pack for {log['case']} failed"
        # what the refusal quotes is really there: the run report's warning and the log line with the cause after it
        self.assertIn(words, log["nopack_report"])
        self.assertTrue(any(line.startswith(words + ": ") for line in log["nopack_log"]), log["nopack_log"])
        refused, command = log["nopack_paused"]
        for text in (refused, command):
            self.assertIsNotNone(text, "tasks done was accepted although nothing follows the case and its pack is not built")
            self.assertIn("could not build the complaint pack this case is owed", text)  # RED on e29eb98
            self.assertIn(f"the report of that run warns \"{words}\"", text)
            self.assertIn(f"the program's log line \"{words}: ...\" gives the cause", text)
            self.assertIn(Round33.NEXT_RUN, text)
            self.assertLess(text.index(words), text.index(Round33.NEXT_RUN), text)
            self.assertNotIn(self.CLOSE, text)  # killer of R36B
            self.assertNotIn(Round33.RUN_SEEN, text)
            self.assertNotIn("reached the follow-up step after this case last changed", text)  # R37: killer of R37A
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)

    # ----- finding 2: a scope-paused case ------------------------------------------------------------------------------------

    @staticmethod
    def _scope_paused(runner, log):
        """At the stuck state of Round32.MORE_INFO (day D): the more_info task answered (the access date runs again), then the
        broker disabled.  D+1: a real run pauses the case.  Five days after the access date's due date: a real run writes it
        missed (the case is paused).  A day later: a quiet real run.  Then the refusal and list line, the dates, and the rule
        ``_resume_case`` applies; a control with a cancelled reminder of the access letter (nothing owed on resume) added and
        removed; then the broker enabled again and one more real run, which resumes the case: its reminders."""
        from brokerrights import tasks
        conn = runner._conn()
        try:
            dead = Round29._stuck_task(conn)
            if dead is None:
                return
            log["dead"], log["case"], log["case_id"] = int(dead["id"]), dead["case_ref"], int(dead["case_id"])
            log["broker"] = str(dead["broker_id"])
            for (task_id,) in conn.execute("SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
                                           "AND status = 'open' ORDER BY id", (log["case_id"],)).fetchall():
                tasks.done(conn, int(task_id), outcome="answered_by_human", today=runner.day)
            log["answered"] = Round35._try(conn, log["dead"], runner.day)
            conn.commit()
        finally:
            conn.close()
        # R44c: under the owner's ruling the access date the answer restarts (a date a pause changed) gets no reminder, and
        # is never written ``missed``, until a person confirms it; a case paused for scope is asked only once it resumes
        # (R44b).  So, while the broker is still in scope, one real run restarts the date and opens its confirm_date task,
        # and the person confirms the date shown (``tasks.done``, the function behind the human-only command); then the
        # broker is disabled as before.  The rest is R36's replay unchanged: the confirmed date passes during the pause,
        # is written missed and owes its reminder on resume.
        log["confirm_code"] = Round35._execute(True)
        log["confirmed"], log["confirm_refused"] = [], []
        conn = runner._conn()
        try:
            for (task_id,) in conn.execute("SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'confirm_date' "
                                           "AND status = 'open' ORDER BY id", (log["case_id"],)).fetchall():
                try:
                    tasks.done(conn, int(task_id), outcome="confirmed", today=runner.day)
                    log["confirmed"].append(int(task_id))
                except Exception as exc:  # recorded, so the test fails by an assertion
                    log["confirm_refused"].append(f"{task_id}: {exc}")
            conn.execute("UPDATE brokers SET enabled = 0 WHERE id = ?", (log["broker"],))
            conn.commit()
        finally:
            conn.close()
        Round36._go(runner, runner.day + _dt.timedelta(days=1))
        log["pause_code"] = Round35._execute(True)
        conn = runner._conn()
        try:
            due = max((followup._date(row["due_date"]) for row in conn.execute(Round35._DATES, (log["case_id"],))
                       if row["status"] == "open" and followup._date(row["due_date"]) is not None), default=None)
        finally:
            conn.close()
        log["due"] = None if due is None else due.isoformat()
        if due is None:
            return
        Round36._go(runner, max(runner.day, due) + _dt.timedelta(days=5))
        log["missed_code"] = Round35._execute(True)
        Round36._go(runner, runner.day + _dt.timedelta(days=1))
        log["quiet_code"] = Round35._execute(True)
        conn = runner._conn()
        try:
            log["paused_at"] = conn.execute("SELECT paused_at FROM cases WHERE id = ?", (log["case_id"],)).fetchone()[0]
            log["dates"] = [dict(row) for row in conn.execute(Round35._DATES, (log["case_id"],))]
            missed = conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND status = 'missed' AND paused_from IS NULL "
                                  "AND kind IN ('statutory_response', 'extended_response') ORDER BY id",
                                  (log["case_id"],)).fetchall()
            log["owed"] = [bool(followup._held_reminder_due(conn, row)) for row in missed]
            log["seen"] = tasks._run_reached_followup(conn, log["case_id"])
            log["paused"] = Round35._line(conn, log["dead"], runner.day)
            access = None if not missed else conn.execute("SELECT * FROM requests WHERE id = ?",
                                                           (missed[0]["request_id"],)).fetchone()
            log["access_ref"] = None if access is None else str(access["ref"])
            if access is not None:  # control: a reminder of that letter exists (cancelled by a person): nothing owed
                case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (log["case_id"],)).fetchone())
                row_id = Round30._insert(conn, "requests", {
                    "case_id": log["case_id"], "ref": log["access_ref"] + "-r36", "kind": "reminder",
                    "parent_ref": log["access_ref"], "state": "cancelled", "state_reason": "invented: cancelled by a person"},
                    runner.day, dict(access), case)
                log["control"] = Round35._line(conn, log["dead"], runner.day)
                conn.execute("DELETE FROM requests WHERE id = ?", (row_id,))
            conn.execute("UPDATE brokers SET enabled = 1 WHERE id = ?", (log["broker"],))
            conn.commit()
        finally:
            conn.close()
        Round36._go(runner, runner.day + _dt.timedelta(days=1))
        log["resume_code"] = Round35._execute(True)
        conn = runner._conn()
        try:
            log["resumed_at"] = conn.execute("SELECT paused_at FROM cases WHERE id = ?", (log["case_id"],)).fetchone()[0]
            log["reminders"] = [str(row[0]) for row in conn.execute(
                "SELECT state FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ?",
                (log["case_id"], log.get("access_ref") or ""))]
        finally:
            conn.close()

    def test_c_a_scope_paused_case_whose_resume_owes_a_reminder_is_followed_and_its_task_closes(self):
        """RED on e29eb98: there ``tasks done`` is refused, and (a real run having reached the follow-up step after the pause)
        the refusal says nothing follows the case and advises ``cases close``, while the resume plans the reminder."""
        log = self.paused
        self.assertIn("paused", log, "no stuck letter, or no open response date to pass, in Round32.MORE_INFO")
        self.assertIsNone(log["answered"], log["answered"])  # with the access date running again, the task closes (Round32 f1)
        # R44c: the person confirmed the restarted date before the broker went out of scope (owner's ruling)
        self.assertEqual(log["confirm_refused"], [])
        self.assertTrue(log["confirmed"], "the run that restarted the access date opened no confirm_date task")
        self.assertIsNotNone(log["paused_at"], "the run with the broker disabled did not pause the case")
        self.assertIn(True, log["owed"], log["dates"])  # the access date passed during the pause and owes its reminder
        self.assertIs(log["seen"], True)  # a real run reached the follow-up step after the case last changed
        refused, command = log["paused"]
        self.assertIsNone(refused, "tasks done is refused on a paused case whose resume still owes a reminder: "
                          + str(refused))  # RED on e29eb98 (killer of R36D)
        self.assertNotIn(self.CLOSE, command)
        # what closing would have lost: once the broker is back in scope the run resumes the case and plans that reminder
        self.assertIsNone(log["resumed_at"])
        self.assertTrue(log["reminders"], "the resumed case got no reminder of the access letter")

    def test_d_a_paused_case_whose_missed_date_owes_nothing_on_resume_stays_refused(self):
        """The control of test c: with a reminder of the access letter already there (any state), ``_resume_case`` marks
        nothing, so nothing follows the paused case and its task stays refused.  Killer of R36E (every missed date of a paused
        case counted); green on e29eb98 as well."""
        log = self.paused
        self.assertIn("control", log, "no missed access date to build the control on")
        refused, _command = log["control"]
        self.assertIsNotNone(refused, "tasks done was accepted although the resume would owe nothing")
        self.assertIn("was NOT sent", refused)

    # ----- finding 3: the texts --------------------------------------------------------------------------------------------

    def test_e_h015_and_an_error_finding_are_named_wherever_the_run_stoppers_are_listed(self):
        """RED on e29eb98: H015 (templates changed since the last sample review; the send gate refuses the run) is named in
        none of these places."""
        from brokerrights import tasks
        # R37 (review 36, finding 2): the latest run report is checked after the findings (Round37 c)
        self.assertIn("H005: the mail password is not set for the run; H015: the templates changed since the last sample "
                      "review; H022: no scheduler proof; or an error finding), and check that the latest run report names no "
                      "failed step (H010 also warns when runs keep failing), then try this task again", tasks._NEXT_RUN)
        trouble = (model.ROOT / "reference" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
        self.assertIn("before the follow-up step (H014, H004, H005, H015, H022, or an error finding)", trouble)
        operations = (model.ROOT / "reference" / "OPERATIONS.md").read_text(encoding="utf-8")
        self.assertIn("H005 (the mail password is not set for the run), H015 (the templates changed since the last sample "
                      "review), H022 (no scheduler proof), or an error finding", operations)

    # ----- R36b: a case owed no pack, whose next real run still has work only the run gate protects ------------------------------

    _REPLIES = ("SELECT classification, needs_review, handled_at IS NULL FROM messages WHERE case_id = ? AND direction = 'in' "
                "ORDER BY id")

    @staticmethod
    def _state(runner, log, key):
        """What the refusal is computed from, under *key*: the case's replies (class, needs_review, not handled), its stage,
        ``complaints.pack_owed``, ``tasks._run_reached_followup`` and its open review_reply tasks."""
        from brokerrights import complaints, tasks
        conn = runner._conn()
        try:
            log[key + "_replies"] = [tuple(row) for row in conn.execute(Round36._REPLIES, (log["case_id"],))]
            log[key + "_stage"] = conn.execute("SELECT stage FROM cases WHERE id = ?", (log["case_id"],)).fetchone()[0]
            log[key + "_owed"] = complaints.pack_owed(conn, log["case_id"])
            log[key + "_seen"] = tasks._run_reached_followup(conn, log["case_id"])
            log[key + "_reviews"] = [int(row[0]) for row in conn.execute(
                "SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'review_reply' AND status = 'open' ORDER BY id",
                (log["case_id"],))]
        finally:
            conn.close()

    @staticmethod
    def _dismissed(runner, log):
        """Day D, after the run that opened the review task of the refusal tied by domain only: the person dismisses that task
        (``tasks.dismiss``, the function behind ``tasks dismiss``).  Then the refusal and list line (nothing written) and the
        state.  No run has started after the dismissal (a run in the same second does not count)."""
        from brokerrights import tasks
        if "dead" not in log:
            return
        conn = runner._conn()
        try:
            log["review_task"] = [int(row[0]) for row in conn.execute(
                "SELECT id FROM human_tasks WHERE case_id = ? AND kind = 'review_reply' AND status = 'open' ORDER BY id",
                (log["case_id"],))]
            for task_id in log["review_task"]:
                tasks.dismiss(conn, task_id, "invented: set aside by the person")
        finally:
            conn.close()
        Round35._stuck("dismissed")(runner, log)
        Round36._state(runner, log, "dismissed")

    @staticmethod
    def _review_runs(runner, log):
        """Day D+1, each followed by the refusal, the newest run row and the case's packs (``Round35._read``): a dry run; an
        invented dry run row, later than every change and marked as if its followup had passed (read, then removed); a send
        run the kill switch stops; a send run with every consent revoked; a send run whose follow-up step fails (its
        ``followup.step`` raises an invented error, which does not stop the run).  None of them changes the case."""
        from brokerrights import errors, paths
        if "dead" not in log:
            return
        log["codes"] = {"paused": errors.PAUSED, "not_ready": errors.NOT_READY}
        log["dry_code"] = Round35._execute(False)
        Round35._read(runner, log, "dry")
        later = f"{runner.day + _dt.timedelta(days=1)}T12:00:00Z"
        conn = runner._conn()
        try:
            row = conn.execute("INSERT INTO runs (started_at, finished_at, mode, exit_code, followup_ok) "
                               "VALUES (?, ?, 'dry', 0, 1)", (later, later)).lastrowid
            log["dry_row"] = Round35._line(conn, log["dead"], runner.day)
            conn.execute("DELETE FROM runs WHERE id = ?", (row,))
        finally:
            conn.close()
        kill = runner.home / paths.KILL_NAME
        util.atomic_write(kill, b"test stop\n")
        try:
            log["kill_code"] = Round35._execute(True)
        finally:
            kill.unlink()
        Round35._read(runner, log, "kill")
        conn = runner._conn()
        try:
            ids = [int(row[0]) for row in conn.execute("SELECT id FROM consents WHERE revoked_at IS NULL")]
            conn.execute("UPDATE consents SET revoked_at = ? WHERE revoked_at IS NULL", (f"{runner.day}T12:00:00Z",))
        finally:
            conn.close()
        try:
            log["consent_code"] = Round35._execute(True)
        finally:
            conn = runner._conn()
            try:
                conn.executemany("UPDATE consents SET revoked_at = NULL WHERE id = ?", [(i,) for i in ids])
            finally:
                conn.close()
        Round35._read(runner, log, "consent")
        with mock.patch.object(followup, "step", side_effect=RuntimeError("invented: the follow-up step failed")):
            log["failed_code"] = Round35._execute(True)
        Round35._read(runner, log, "failed")
        Round36._state(runner, log, "failed")

    @staticmethod
    def _reopened(runner, log):
        """After the replay's own run (day D+1): the refusal and list line, the newest run row and the state."""
        if "dead" not in log:
            return
        Round35._read(runner, log, "reopened")
        Round36._state(runner, log, "reopened")

    @staticmethod
    def _unread_run(runner, log):
        """Day D+1: a refusal threaded on the access letter is dropped in the mailbox, and a real run whose classify step fails
        (an invented error, which does not stop the run) stores it unclassified and reaches the follow-up step.  Then the
        refusal, run row and state.  Then the person gives that reply its class by hand (``classify.set_class``, behind
        ``classify set``), and the refusal and state are read again."""
        from brokerrights import classify
        if "dead" not in log:
            return
        try:
            runner._reply(0, "refused")
        except Exception as exc:  # recorded, so the test fails by an assertion
            log["reply_error"] = repr(exc)
            return
        with mock.patch.object(classify, "step", side_effect=RuntimeError("invented: the classify step failed")):
            log["unread_code"] = Round35._execute(True)
        Round35._read(runner, log, "unread")
        Round36._state(runner, log, "unread")
        conn = runner._conn()
        try:
            unread = conn.execute("SELECT id FROM messages WHERE case_id = ? AND direction = 'in' AND classification IS NULL "
                                  "ORDER BY id", (log["case_id"],)).fetchall()
            log["set_count"] = len(unread)
            with db.transaction(conn):
                for (message_id,) in unread:
                    classify.set_class(conn, int(message_id), "refused")
        finally:
            conn.close()
        Round35._read(runner, log, "set")
        Round36._state(runner, log, "set")

    def _waits(self, text, *words):
        """The refusal (or list line) asks for the next real run and names no closing (Round35's rule)."""
        self.assertIsNotNone(text, "tasks done was accepted although nothing follows the case")
        self.assertNotIn(self.CLOSE, text)
        self.assertNotIn(Round33.RUN_SEEN, text)
        self.assertIn(Round33.NEXT_RUN, text)
        for word in words:
            self.assertIn(word, text)

    def _end_closes(self, log):
        """The control: at the end of the reminder shape, runs reached the follow-up step after the case last changed and
        nothing follows it, so closing is advised (as Round29)."""
        self.assertIn("end", log, "no dead_address task was open at the stuck state of the reminder shape")
        for text in log["end"]:  # (``log["others"]`` holds the last read's other tasks, so the text is judged)
            self.assertIsNotNone(text, "tasks done was accepted at the end of the reminder shape")
            self.assertNotIn("first work", text)
            self.assertIn(Round33.RUN_SEEN + self.WRITE + f"{self.CLOSE} {log['case']} --reason TEXT", text)

    def test_f_right_after_a_review_task_is_dismissed_no_run_yet_so_no_closing(self):
        """Killer of R35A: no real run has started after the dismissal, so ``_run_reached_followup`` is false; R35A returns
        true for every case with a readable stamp, and the refusal then advises ``cases close``.  The case is owed no pack
        and the reply waits for review, so neither ``pack_owed`` nor ``_reply_to_apply`` holds the closing back: only the run
        gate does."""
        log = self.review
        self._end_closes(log)
        self.assertIn("dismissed", log, "no dead_address task was open after the dismissal")
        self.assertEqual(len(log["review_task"]), 1, "the run opened no review task for the refusal tied by domain only")
        # classified (whatever class), waits for review, not applied
        self.assertEqual([(row[0] is not None, row[1], row[2]) for row in log["dismissed_replies"]], [(True, 1, 1)])
        self.assertEqual(log["dismissed_reviews"], [])
        self.assertNotEqual(log["dismissed_stage"], "escalation_ready")
        self.assertIs(log["dismissed_owed"], False)
        self.assertIs(log["dismissed_seen"], False)
        refused, command = log["dismissed"]
        self._waits(refused)
        self._waits(command)
        self.assertNotIn("first work", refused)  # no other task is named: the branch that reads the run gate
        self.assertTrue(command.startswith(f"python -m brokerrights tasks done {log['dead']}  # "), command)

    def test_g_a_dry_run_and_a_dry_run_row_do_not_count(self):
        """Killer of R35B: the invented dry run row is later than every change and marked ``followup_ok = 1``; R35B counts a
        row of any mode, so the refusal would advise ``cases close``.  A real dry run writes no row here (it works on a
        throwaway copy), so only an invented row can show it."""
        log = self.review
        self.assertIn("dry", log, "no dead_address task was open after the dismissal")
        for text in log["dry"]:
            self._waits(text)
        for text in log["dry_row"]:
            self._waits(text)

    def test_h_a_send_run_stopped_by_kill_or_by_consent_does_not_count(self):
        """Killer of R35C: both runs wrote a ``send`` row with ``followup_ok = 0`` after the dismissal; R35C counts every send
        row, so the refusal would advise ``cases close``."""
        log = self.review
        self.assertIn("consent", log, "no dead_address task was open after the dismissal")
        self.assertEqual(log["kill_code"], log["codes"]["paused"])
        self.assertEqual(log["consent_code"], log["codes"]["not_ready"])
        for key in ("kill_run", "consent_run"):
            self.assertEqual((log[key]["mode"], log[key]["followup_ok"]), ("send", 0), log[key])
            self.assertEqual(json.loads(log[key]["summary_json"])["steps"], ["preflight"], log[key])
        for text in log["kill"]:
            self._waits(text, "H014: KILL is present")
        for text in log["consent"]:
            self._waits(text, "H004: no valid consent")

    def test_i_a_send_run_whose_follow_up_step_failed_does_not_count(self):
        """Killer of R35N (and of R35C): the run passed preflight, its follow-up step failed; R35N marks a send run once
        preflight passed, so that run counts and the refusal would advise ``cases close``."""
        log = self.review
        self.assertIn("failed", log, "no dead_address task was open after the dismissal")
        self.assertEqual((log["failed_run"]["mode"], log["failed_run"]["followup_ok"]), ("send", 0), log["failed_run"])
        self.assertEqual([(row[1], row[2]) for row in log["failed_replies"]], [(1, 1)])  # the failed followup reopened nothing
        self.assertEqual(log["failed_reviews"], [])
        self.assertIs(log["failed_owed"], False)
        self.assertIs(log["failed_seen"], False)
        for text in log["failed"]:
            self._waits(text)

    def test_j_the_next_clean_run_reopens_the_review_task_which_the_refusal_names_first(self):
        """What the gate protected: the replay's own run reaches the follow-up step and reopens the review task of the reply
        (``followup._handle_one``); the refusal names that task first and still no closing.  Closed before that run, the
        case would have lost the reply."""
        log = self.review
        self.assertIn("reopened", log, "no dead_address task was open after the dismissal")
        self.assertEqual((log["reopened_run"]["mode"], log["reopened_run"]["followup_ok"]), ("send", 1), log["reopened_run"])
        self.assertEqual(len(log["reopened_reviews"]), 1, log["reopened_reviews"])
        self.assertEqual([(row[1], row[2]) for row in log["reopened_replies"]], [(1, 1)])
        named = f"task {log['reopened_reviews'][0]} (review_reply)"
        refused, command = log["reopened"]
        for text in (refused, command):
            self._waits(text, named)
            self.assertLess(text.index(named), text.index(Round33.NEXT_RUN), text)
        self.assertTrue(command.startswith(f"python -m brokerrights tasks show {log['reopened_reviews'][0]}  # "), command)

    def test_k_a_reply_a_failed_classify_step_left_unread_holds_back_the_closing_advice(self):
        """R36b product fix; killer of R36H (the reply check dropped) and R36I (only unclassified replies held).  RED on the
        round-36 head: the run whose classify step failed reaches the follow-up step without failing there and is marked, so
        the refusal advised ``cases close`` although that run's followup skipped the new refusal, and the next run builds its
        complaint pack.  After ``classify set`` the reply is classified but still not applied, and ``classify set`` stamps
        nothing ``_last_change`` reads: still no closing.  The next run applies it, builds the pack, and the task closes."""
        log = self.unread
        self._end_closes(log)
        self.assertNotIn("reply_error", log)
        self.assertIn("unread", log, "the reply was not stored or no dead_address task was open")
        self.assertEqual([(row[0], row[2]) for row in log["unread_replies"]], [(None, 1)])  # stored, unclassified, not applied
        self.assertEqual((log["unread_run"]["mode"], log["unread_run"]["followup_ok"]), ("send", 1), log["unread_run"])
        self.assertIs(log["unread_owed"], False)
        self.assertIs(log["unread_seen"], False)  # RED on the round-36 head (killer of R36H)
        for text in log["unread"]:
            self._waits(text)  # RED on the round-36 head: "... cases close"
            self.assertNotIn("first work", text)
        self.assertEqual(log["set_count"], 1)
        self.assertEqual(log["set_replies"], [("refused", 0, 1)])  # classified by hand, not applied
        self.assertIs(log["set_seen"], False)  # killer of R36I
        for text in log["set"]:
            self._waits(text)
        self.assertIsNone(log["after_run"], "the dead_address task is still refused after the run that applied the reply: "
                          + str(log["after_run"]))
        self.assertIn(("refusal", "ready"), log["packs"])


class Round37(unittest.TestCase):
    """R37 (review 36), texts only: no change to which task is refused, nor to any letter, date, reminder, pack or stage.

    Finding 1: the refusal of a case whose complaint pack could not be built (``tasks._PACK_NOT_BUILT``) began with the very
    sentence that H009, TROUBLESHOOTING and OPERATIONS gave as the signal to close the case ("a real run of the program
    reached the follow-up step after this case last changed"), so a person working from ``health`` could close a case still
    owed its pack and lose it for good.  One rule now: the only signal to close is that the refusal itself names ``cases
    close``; no text gives any sentence as that signal, and the pack refusal no longer contains it.  Finding 2: a step that
    fails after ``preflight`` on every run also keeps a case from counting, and none of the listed findings names it, so the
    refusal, H009, TROUBLESHOOTING and OPERATIONS ask to check that the latest run report names no failed step.  Each test is
    RED on 8efa4cf by an assertion (said per test).  Model home, loopback SMTP; nothing here contacts anyone and every datum
    is invented."""

    CLOSE = Round33.CLOSE
    #: the words of the closing signal H009, TROUBLESHOOTING and OPERATIONS gave on 8efa4cf ("this case" in the refusal and
    #: TROUBLESHOOTING, "the case" in H009): no refusal that names no closing may contain them
    OLD_SIGNAL = "reached the follow-up step"
    SIGNAL_H009 = "close the case only when the refusal itself names 'cases close'"
    SIGNAL_DOC = "close the case only when the refusal itself names `cases close`"
    ONLY = "no other sentence of the refusal is a signal to close"
    REPORT = "check that the latest run report names no failed step (H010 also warns when runs keep failing)"
    #: an invented stuck letter row, as ``_stuck_letter`` returns it (only these columns are read by ``_stuck_sentence``)
    ROW = {"ref": "BR-R37LETTER-A1", "kind": "access", "state": "failed", "state_reason": "tempfail 451 (invented)"}

    @classmethod
    def setUpClass(cls):
        """One replay: Round36's replay 2 (replay A of review 32: the more_info task declined, a day, then a real run whose
        complaint pack cannot be built for the stuck case itself), with H009's advice read right after the decline."""
        n = len(Round32.MORE_INFO)
        events = Round32.MORE_INFO + [Round33.DECLINE, ("time", 1), Round33.RUN]
        cls.log = Round36._play(["pt-people"], events, {n: cls._declined, n + 1: Round36._nopack})
        root = model.ROOT / "reference"
        cls.trouble = next((line for line in (root / "TROUBLESHOOTING.md").read_text(encoding="utf-8").splitlines()
                            if line.startswith("| H009 |")), "")
        text = (root / "OPERATIONS.md").read_text(encoding="utf-8")
        start = text.index("## A letter the broker's mailbox keeps refusing")
        cls.operations = text[start:text.index("\n## ", start + 1)]

    @staticmethod
    def _declined(runner, log):
        """Right after declining: the refusal, the list line and the dates (as Round36), then H009's advice for a day on which
        the open tasks are older than the limit (``health._work`` only reads)."""
        from brokerrights import health
        Round35._declined_dates(runner, log)
        conn = runner._conn()
        try:
            out = []
            health._work(conn, runner.day + _dt.timedelta(days=health.TASK_MAX_DAYS + 1), out)
            log["h009"] = next((item["fix"] for item in out if item["code"] == "H009"), None)
        finally:
            conn.close()

    def test_a_the_pack_not_built_refusal_does_not_contain_the_sentence_h009_gave_as_the_closing_signal(self):
        """RED on 8efa4cf: there ``_PACK_NOT_BUILT`` opens with "a real run of the program reached the follow-up step after
        this case last changed", the sentence H009 and TROUBLESHOOTING gave as the signal to close.  Killer of R37A.  First
        the sentence itself, for every branch (no replay): only the branch that advises closing names ``cases close``, and no
        other branch contains the old signal; then the refusal and list line the replay really produced."""
        from brokerrights import tasks
        for others in ((), ((7, "more_info"),)):
            for run_seen in (False, True):
                for pack_owed in (False, True):
                    text = tasks._stuck_sentence(self.ROW, "BR-R37CASE", others, run_seen, pack_owed)
                    advises = not others and run_seen and not pack_owed
                    self.assertEqual(self.CLOSE in text, advises, (others, run_seen, pack_owed, text))
                    if not advises:
                        self.assertNotIn(self.OLD_SIGNAL, text, (others, run_seen, pack_owed))  # RED on 8efa4cf
        pack = tasks._stuck_sentence(self.ROW, "BR-R37CASE", (), True, True)
        self.assertIn("could not build the complaint pack this case is owed", pack)
        log = self.log
        self.assertIn("nopack_paused", log, "no dead_address task was open after declining (replay A)")
        self.assertEqual(log["confirm_refused"], [])  # R44c: Round36._nopack's person confirmed the restarted date
        self.assertTrue(log["confirmed"])
        self.assertIs(log["nopack_seen"], True)
        refused, command = log["nopack_paused"]
        for text in (refused, command):
            self.assertIsNotNone(text, "tasks done was accepted although nothing follows the case and its pack is not built")
            self.assertIn("could not build the complaint pack this case is owed", text)
            self.assertNotIn(self.OLD_SIGNAL, text)  # RED on 8efa4cf
            self.assertNotIn(self.CLOSE, text)  # what H009 now gives as the signal is absent

    def test_b_h009_and_troubleshooting_name_cases_close_in_the_refusal_as_the_only_signal(self):
        """RED on 8efa4cf: there H009 says "close the case only when the refusal itself says a real run reached the follow-up
        step after the case last changed", and TROUBLESHOOTING and OPERATIONS quote that sentence.  Killer of R37B (and of
        R35M)."""
        fix = self.log.get("h009")
        self.assertIsNotNone(fix, "H009 did not fire for the open dead_address task")
        self.assertIn(self.SIGNAL_H009, fix)  # RED on 8efa4cf
        self.assertIn(self.ONLY, fix)
        self.assertNotIn(self.OLD_SIGNAL, fix)
        self.assertNotIn("refusal itself says", fix)
        self.assertLess(fix.index(self.SIGNAL_H009), fix.index("'cases close REF --reason TEXT'"), fix)
        self.assertTrue(self.trouble, "TROUBLESHOOTING has no H009 row")
        self.assertIn(self.SIGNAL_DOC, self.trouble)  # RED on 8efa4cf
        self.assertIn(self.ONLY, self.trouble)
        self.assertNotIn(self.OLD_SIGNAL, self.trouble)
        self.assertIn("That the refusal names `cases close` is the only signal to close the case", self.operations)
        self.assertNotIn("it then says \"a real run of the program reached the follow-up step", self.operations)

    def test_c_the_refusal_h009_and_the_references_ask_to_check_the_latest_run_report(self):
        """RED on 8efa4cf: there no text names the run report, although a step that fails after ``preflight`` on every run
        (for example ``classify``) keeps the case from counting and none of the listed findings names it.  Killer of R37C
        (the refusal) and R37D (H009)."""
        from brokerrights import tasks
        self.assertIn("or an error finding), and " + self.REPORT + ", then try this task again", tasks._NEXT_RUN)
        fix = self.log.get("h009")
        self.assertIsNotNone(fix, "H009 did not fire for the open dead_address task")
        self.assertIn("or an error finding), " + self.REPORT + ", and try the task again", fix)
        self.assertIn("or an error finding), " + self.REPORT + ", and try the task again", self.trouble)
        self.assertIn("or an error finding; " + self.REPORT, self.operations)
        refused, command = self.log.get("nopack_paused", (None, None))
        for text in (refused, command):
            self.assertIsNotNone(text, "tasks done was accepted although nothing follows the case and its pack is not built")
            self.assertIn(self.REPORT, text)

    #: R37b: H024 keeps the one closing signal for a case whose ``dead_address`` task is refused (health, then the documents)
    H024_RULE = ("so the deadline resumes, or close the case, but if a 'dead_address' task of the case is refused, only once "
                 "that refusal names 'cases close'")
    H024_DOC = "if a `dead_address` task of the case is refused, close it only once that refusal names `cases close`"

    def test_d_h024_closes_a_case_with_a_refused_dead_address_task_only_when_the_refusal_names_cases_close(self):
        """RED on the R37 tree before part 2 (R37b): there H024 ends "... so the deadline resumes, or close the case", and the
        TROUBLESHOOTING H024 row and OPERATIONS (the dismissed ID-demand section) offer closing with no condition, although in
        the H024 state of the known issue on a refused ID answer (the ``id_wall_reply`` used up by temporary failures, its
        ``dead_address`` task open, nothing else following the case) that task is refused.  Killer of R37E.  H024 is read from
        a real ``health --json`` on a test home with that invented state (the fixture of ``test_wp16_health.TestHealth``)."""
        from brokerrights import tasks
        from tests import test_wp16_health as wp16
        probe = wp16.TestHealth("test_fix74_h024_is_silent_while_an_id_reply_awaits_its_tempfail_retry")
        probe.setUp()
        self.addCleanup(probe.doCleanups)
        conn = probe.conn
        case = probe._silent_case("access_sent", "BR-R37E")
        probe._request(case, "access", "sent", "BR-R37E-01")
        now = util.utcnow_iso()
        conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "paused_from, status, created_at, updated_at) VALUES (?, (SELECT id FROM requests "
            "WHERE ref = 'BR-R37E-01'), 'statutory_response', '2027-03-01', '2027-04-01', "
            "'law', '2027-03-20', 'open', ?, ?)", (case, now, now))
        probe._request(case, "id_wall_reply", "failed", "BR-R37E-02")
        conn.execute("UPDATE requests SET state_reason = 'tempfail 451 (invented)', attempts = 3, parent_ref = 'BR-R37E-01' "
                     "WHERE ref = 'BR-R37E-02'")
        task_id = conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) "
            "VALUES ('dead_address', ?, 'd-silent2-example', 'BR-R37E-02', '{}', 'open', ?)", (case, now)).lastrowid
        task = conn.execute("SELECT * FROM human_tasks WHERE id = ?", (task_id,)).fetchone()
        self.assertIsNotNone(tasks._stuck_letter(conn, task), "the dead_address task of the used-up ID answer is not refused")
        found = probe._health()[1]
        self.assertIn("H024", found, "H024 did not fire for the frozen ID pause")
        fix = found["H024"]["fix"]
        self.assertIn(self.H024_RULE, fix)  # RED before R37b
        self.assertTrue(fix.endswith("only once that refusal names 'cases close'"), fix)
        root = model.ROOT / "reference"
        trouble = next((line for line in (root / "TROUBLESHOOTING.md").read_text(encoding="utf-8").splitlines()
                        if line.startswith("| H024 |")), "")
        self.assertTrue(trouble, "TROUBLESHOOTING has no H024 row")
        self.assertIn("or closing the case with `cases close REF --reason TEXT`; " + self.H024_DOC, trouble)  # RED before R37b
        text = (root / "OPERATIONS.md").read_text(encoding="utf-8")
        start = text.index("## A dismissed ID-demand task (FIX68)")
        section = text[start:text.index("\n## ", start + 1)]
        self.assertIn("What works today: you close the case with `cases close REF --reason TEXT`; " + self.H024_DOC,
                      section)  # RED before R37b; R42g: the sentence R42e reworded


if __name__ == "__main__":
    unittest.main()
