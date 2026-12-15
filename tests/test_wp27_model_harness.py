"""Tests for FIX72: the model test harness (``tests/model_invariants.py``) runs, and its checks bite."""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from brokerrights import db, followup, mailer, routine, util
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
        late = early = 0
        for seed in range(1, 300):
            events = model.generate(seed, 12)["events"]
            self.assertLessEqual(len(events), 14)
            if events[1][0] == "reply":  # a reply right after the first run, before any later letter
                early += 1
            late += sum(1 for a, b in zip(events, events[1:]) if a[0] == "time" and b[0] == "review")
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
        for seed in range(1, 301):
            seq = model.generate(seed, 12)
            events = seq["events"]
            self.assertLessEqual(len(events), 14)
            kinds.update(event[0] for event in events)
            drafts += bool(seq["draft"])
            # the longest seeded prefix the sequence starts with (reminder_sent is a prefix of escalated)
            matches = [(len(prefix), name) for name, (prefix, draft) in model.SEEDED_STATES.items()
                       if events[:len(prefix)] == prefix and seq["draft"] == draft]
            if matches:
                name = max(matches)[1]
                starts[name] = starts.get(name, 0) + 1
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
        late = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",),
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
        with concurrent.futures.ProcessPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(model.run, 25, first, 12, fixed=False, round14=True, refusal_check=False,
                                reach_check=False) for first in (1, 26)]
            for job in jobs:
                summary = job.result()
                total += summary["reach_total"]
                for key, number in summary["reach"].items():
                    counts[key] = counts.get(key, 0) + number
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
                                 "SP1", "RP8", "E2", "AT6", "RB1"]))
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
        with concurrent.futures.ProcessPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(model.run, 25, first, 12, fixed=False, round14=True, round16=True,
                                refusal_check=False, reach_check=False) for first in (1, 26)]
            for job in jobs:
                summary = job.result()
                total += summary["reach_total"]
                for key, number in summary["reach"].items():
                    counts[key] = counts.get(key, 0) + number
                tried, refused = summary["refusals"].get("reply_readdress", [0, 0])
                readdress[0] += tried
                readdress[1] += refused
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


if __name__ == "__main__":
    unittest.main()
