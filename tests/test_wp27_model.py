"""FIX77, FIX79, FIX88: the model test is strict and part of the discovered suite.

``tests/model_invariants.py`` runs random deadline and closing sequences and checks the invariants
after every step, then drains time and checks that every open case has an outcome (I11, I12).  Two tiers:

* the suite tier, here: 200 sequences of depth 12 (half of them start from a seeded mid-life state),
  split over a few test methods so a failure names the seed range, plus every fixed sequence and the
  mutation check (``tools/mutate_check.py``: forty-one product mutations, each must be killed).  The measured
  wall-clock of the tier is printed at the end; it is meant to stay under about three minutes on a
  many-core machine.  A violation fails the test with the seed, the invariant and the shortest failing
  sequence.  The reach statistics (the share of sequences that end in each key state) must show every
  key state in at least 2% of the sequences, or the test fails (R3).
* the long tier, a separate command with progress output, never part of ``unittest discover``::

      python tests/model_invariants.py --seeds 3000 --base-seed N

Nothing is marked ``expectedFailure`` and no invariant is excused: since FIX97 the suite tier runs the strict
round-14 model (``run(round14=True)``: the generator with the round-14 events and mid-life starts, I1 to I19, R1 to
R5 and the commutation twin C1) over the seeds 1..40, 1001..1040, 2001..2040, 3001..3040, 4001..4040 (depth 12), and
any violation there fails the suite tier.  The round-14 findings and the review's scenarios are fixed sequences
(``ROUND14_FINDINGS``, ``ROUND14_PART2``) that must not fire.  Other seeds are not asserted here; the long tier
runs them.
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import os
import time
import unittest

from tests import helpers
from tests import model_invariants as model
from tests import model_round23 as round23

#: ``(first seed, sequences)``; the ranges do not overlap and add up to ``TOTAL_SEQUENCES``.
SEED_RANGES = ((1, 40), (1001, 40), (2001, 40), (3001, 40), (4001, 40))
TOTAL_SEQUENCES = 200
#: Round 13: at least 12 events (the findings need 7 to 12), where it was 6.  A sequence at this depth
#: plus its time drain costs 3 to 4 s, so the suite tier has fewer sequences than the 3000 of FIX77;
#: the 3000+ run is the long tier above.
MAX_STEPS = 12
#: Each range runs as worker processes of this many sequences.
CHUNK = 20


def worker_count(environ=None, cpus=None) -> int:
    """Worker processes: ``min(24, cpu_count)``, or ``BR_MODEL_WORKERS`` when it is set (FIX91b: to measure the
    tier on a small machine; a value that is not a whole number above 0 is ignored)."""
    asked = (os.environ if environ is None else environ).get("BR_MODEL_WORKERS", "")
    if asked.isdigit() and int(asked) > 0:
        return int(asked)
    return min(24, (os.cpu_count() or 1) if cpus is None else cpus)


WORKERS = worker_count()

_started = time.monotonic()
_done_at: list[float] = []
_mutation_seconds: list[float] = []
_futures: dict = {}
_pool = None


#: FIX117: seconds the whole model tier may take before a test fails with its name.  A normal run on the build
#: machine takes 10 to 35 minutes; the limit is 35 minutes x 3 = 6300 s (the macOS CI jobs of v0.3.1 hung for hours).
MODEL_LIMIT = 6300


def _result(future, name: str):
    """A chunk's summary, or ``helpers.PoolTimeout`` naming *name* once the tier's time is used up."""
    return helpers.result_within(future, MODEL_LIMIT - (time.monotonic() - _started), name)


def _work(first: int, count: int, fixed: bool) -> dict:
    """One chunk of seeds, run in a worker process (own environment and temporary homes).

    ``round14=True`` (FIX97): the strict model: the round-14 events and mid-life starts, the invariants I13 to I19,
    R2 both ways, R5 and the commutation twin (C1) in every sequence."""
    # FIX107b: the seven fixed sequences of ROUND15_FINDINGS run once, in the first chunk, as the other fixed ones do;
    # FIX111: every random sequence is judged for I24 and the twin over every substantive class (``strict16``); the
    # twelve fixed sequences of ROUND16_FINDINGS are in the first chunk only (the generator is the round-14 one: the
    # round-16 start states change which events the product can take, and so the refusal table)
    return model.run(count, first, MAX_STEPS, fixed=fixed, refusal_check=False, reach_check=False, round14=True,
                     round15=fixed, strict16=True, findings16=fixed)


#: FIX140 (round 23): the fixed seeds of the 8c759de long run and the hold sequences (35 in all) in chunks of this many, and the
#: random tier with class corrections (``generate23``): three chunks of 20 sequences from seed 23001, depth 12.
FIXED23_CHUNK = 9
RANDOM23 = ((23001, 20), (23021, 20), (23041, 20))
_futures23: dict = {"fixed": [], "random": [], "fixed24": []}
#: FIX146 (round 24): the fixed items of ``ROUND24_ALL`` (14 in all) in chunks of this many
FIXED24_CHUNK = 5
#: FIX151 (round 25): the 11 fixed items of ``ROUND25_ALL`` in chunks of this many, and the random tier with the round-24 rules
#: H6 to H10 forced on (``run23(hold24=True)``): three chunks of 20 ``generate23`` sequences from seed 60021, depth 12
FIXED25_CHUNK = 4
RANDOM25 = ((60021, 20), (60041, 20), (60061, 20))
_futures25: dict = {"fixed": [], "random": []}
#: FIX156 (round 26): the 14 fixed items of ``ROUND26_ALL`` in chunks of this many (each daily run is a long sequence)
FIXED26_CHUNK = 2
_futures26: list = []
#: FIX161 (round 27): the 22 fixed items of ``ROUND27_ALL`` in chunks of this many (each daily or weekly run is a long sequence)
FIXED27_CHUNK = 2
_futures27: list = []


def _work23(kind: str, first: int, count: int):
    """One chunk of the round-23 tier, in a worker process: the verdicts of fixed items ``[first, first + count)`` of
    ``ROUND23_SEEDS + ROUND23_HOLD`` (or of ``ROUND24_ALL`` for ``fixed24``), or the summary of ``count`` random sequences from
    seed *first* (with the hold rules)."""
    if kind == "fixed25":
        items = round23.ROUND25_ALL[first:first + count]
        return round23.with_runner23(lambda runner: [round23.judge_item25(runner, item) for item in items])
    if kind == "fixed26":
        items = round23.ROUND26_ALL[first:first + count]
        return round23.with_runner23(lambda runner: [round23.judge_item25(runner, item) for item in items])
    if kind == "fixed27":
        items = round23.ROUND27_ALL[first:first + count]
        return round23.with_runner23(lambda runner: [round23.judge_seed23(runner, item) for item in items])
    if kind == "random25":
        return round23.run23(first, count, MAX_STEPS, hold24=True)
    if kind == "fixed24":
        items = round23.ROUND24_ALL[first:first + count]
        return round23.with_runner23(lambda runner: [round23.judge_seed23(runner, item) for item in items])
    if kind == "fixed":
        items = (round23.ROUND23_SEEDS + round23.ROUND23_HOLD)[first:first + count]
        return round23.with_runner23(lambda runner: [round23.judge_seed23(runner, item) for item in items])
    return round23.run23(first, count, MAX_STEPS)


def setUpModule():
    global _pool, _started
    _started = time.monotonic()
    # FIX117: spawn on every system, workers that print their stacks at the limit, and a main-process watchdog
    _pool = concurrent.futures.ProcessPoolExecutor(max_workers=WORKERS, mp_context=helpers.pool_context(),
                                                   initializer=helpers.watch_worker, initargs=(MODEL_LIMIT,))
    helpers.watchdog_start(MODEL_LIMIT)
    # the round-27 items first, then round 26, 25 and 24: a scoped run (``-k Round27``, ``-k Round26``, ...) waits for its own only
    _futures27[:] = [_pool.submit(_work23, "fixed27", start, FIXED27_CHUNK)
                     for start in range(0, len(round23.ROUND27_ALL), FIXED27_CHUNK)]
    _futures26[:] = [_pool.submit(_work23, "fixed26", start, FIXED26_CHUNK)
                     for start in range(0, len(round23.ROUND26_ALL), FIXED26_CHUNK)]
    _futures25["fixed"] = [_pool.submit(_work23, "fixed25", start, FIXED25_CHUNK)
                           for start in range(0, len(round23.ROUND25_ALL), FIXED25_CHUNK)]
    _futures25["random"] = [_pool.submit(_work23, "random25", first, count) for first, count in RANDOM25]
    _futures23["fixed24"] = [_pool.submit(_work23, "fixed24", start, FIXED24_CHUNK)
                             for start in range(0, len(round23.ROUND24_ALL), FIXED24_CHUNK)]
    for first, count in SEED_RANGES:
        _futures[first] = [_pool.submit(_work, start, CHUNK, first == SEED_RANGES[0][0] and start == first)
                           for start in range(first, first + count, CHUNK)]
    total = len(round23.ROUND23_SEEDS) + len(round23.ROUND23_HOLD)
    _futures23["fixed"] = [_pool.submit(_work23, "fixed", start, FIXED23_CHUNK) for start in range(0, total, FIXED23_CHUNK)]
    _futures23["random"] = [_pool.submit(_work23, "random", first, count) for first, count in RANDOM23]


def _describe(violation: dict) -> str:
    return (f"{violation['invariant']} on {'sequence' if isinstance(violation['seed'], str) else 'seed'} "
            f"{violation['seed']} at step {violation['step']} (brokers {violation['brokers']}): "
            f"{violation['detail']}\n  shortest failing sequence: {json.dumps(violation['events'])}")


class ModelStrict(unittest.TestCase):
    def _run_range(self, first: int, count: int) -> None:
        summaries = [_result(future, f"seeds {first}..{first + count - 1}, chunk {number}")
                     for number, future in enumerate(_futures[first])]
        _done_at.append(time.monotonic() - _started)
        self.assertEqual(sum(item["sequences"] for item in summaries), count)
        # the fixed regression sequences ran once, in the first chunk
        unreached = [name for item in summaries for name in item["unreached"]]
        self.assertEqual(unreached, [], "a fixed sequence no longer reaches its key events")
        fired = [item["name"] for summary in summaries for item in summary["round15_findings"] if item["fires"]]
        self.assertEqual(fired, [], "a round-15 finding fires again")
        fired = [item["name"] for summary in summaries for item in summary["round16_findings"] if item["fires"]]
        self.assertEqual(fired, [], "a round-16 finding fires again")
        found = [v for item in summaries for v in item["violations"]]  # strict (FIX89): any violation fails
        self.assertEqual(found, [], f"seeds {first}..{first + count - 1}: {len(found)} violation(s)\n"
                         + "\n".join(_describe(v) for v in found[:3]))

    def test_seeds_0001_to_0040(self):
        self._run_range(*SEED_RANGES[0])

    def test_seeds_1001_to_1040(self):
        self._run_range(*SEED_RANGES[1])

    def test_seeds_2001_to_2040(self):
        self._run_range(*SEED_RANGES[2])

    def test_seeds_3001_to_3040(self):
        self._run_range(*SEED_RANGES[3])

    def test_seeds_4001_to_4040(self):
        self._run_range(*SEED_RANGES[4])

    def test_no_event_kind_is_refused_every_time_it_is_tried(self):
        """D (round 13): a kind the product refuses 100% of the time tests nothing."""
        table: dict[str, list[int]] = {}
        for first, _count in SEED_RANGES:
            for number, future in enumerate(_futures[first]):
                for kind, (tried, refused) in _result(future, f"refusal table, seeds {first}, chunk {number}")["refusals"].items():
                    cell = table.setdefault(kind, [0, 0])
                    cell[0] += tried
                    cell[1] += refused
        self.assertEqual(model.refusal_failures(table), [],
                         "refused every time: " + ", ".join(f"{k} {c[1]}/{c[0]}" for k, c in sorted(table.items())))

    def test_every_key_state_is_reached_in_at_least_two_percent_of_the_sequences(self):
        """R3 (FIX88): a state the generator hardly ever reaches is a state the invariants never see."""
        counts: dict[str, int] = {}
        total = 0
        for first, _count in SEED_RANGES:
            for number, future in enumerate(_futures[first]):
                summary = _result(future, f"reach table, seeds {first}, chunk {number}")
                total += summary["reach_total"]
                for key, number in summary["reach"].items():
                    counts[key] = counts.get(key, 0) + number
        print("\n" + model.reach_line(counts, total))
        self.assertEqual(total, TOTAL_SEQUENCES)
        self.assertEqual(model.reach_failures(counts, total), [], model.reach_line(counts, total))

    def test_the_ranges_are_distinct_and_deep_and_the_long_tier_is_documented(self):
        seeds = {seed for first, count in SEED_RANGES for seed in range(first, first + count)}
        self.assertEqual(sum(count for _first, count in SEED_RANGES), len(seeds))
        self.assertEqual(len(seeds), TOTAL_SEQUENCES)
        self.assertGreaterEqual(MAX_STEPS, 12)
        self.assertTrue(all(count % CHUNK == 0 for _first, count in SEED_RANGES))
        self.assertLessEqual(TOTAL_SEQUENCES, 300)  # the suite tier stays small; the long tier is the command
        self.assertIn("python tests/model_invariants.py --seeds 3000 --base-seed N", __doc__)
        self.assertIn("--seeds", model.__doc__)


def _verdicts23() -> dict:
    found = {}
    for number, future in enumerate(_futures23["fixed"]):
        for verdict in _result(future, f"round 23 fixed sequences, chunk {number}"):
            found[verdict["name"]] = verdict
    return found


class Round23Model(unittest.TestCase):
    """FIX140 (round 23, model first): the 27 violating long-tier seeds of 8c759de that the brief asks to fix, as named
    regression sequences (the shrunk sequences of ``logs/model-long-8c759de.txt``, with their brokers, events and ``draft`` as
    literals), and the hold rules.  On the unchanged product each FIRES, and each test here asserts that it fires, with the
    tag of the fix that flips it: ``FLIP-IN-FIX141`` (hold), ``FLIP-IN-FIX142`` (wrong letters), ``FLIP-IN-FIX143`` (silent and
    stuck cases).  A fix flips a test by changing its assertion to "does not fire"; none is edited to fit before then.  The
    seven seeds of I9 and C1 are listed in ``ROUND23_KNOWN`` and asserted neither way."""

    def _fires(self, prefix: str, invariant: str, flip: str, count: int, only=None) -> None:
        items = [i for i in round23.ROUND23_SEEDS if i["name"].startswith(prefix) and (only is None or i["seed"] in only)]
        self.assertEqual(len(items), count)
        verdicts = _verdicts23()
        self.assertEqual([i["name"] for i in items if not verdicts[i["name"]]["fires"]], [],
                         f"{flip}: a seed of {invariant} no longer fires (the fix landed? flip this assertion)")
        self.assertEqual({(verdicts[i["name"]]["got"], verdicts[i["name"]]["flip"]) for i in items}, {(invariant, flip)})

    def _ends_clean(self, prefix: str, count: int, flip: str = round23.FLIP_LETTERS, only=None) -> None:
        """FIX142 and FIX143 flipped: each sequence of the old fault stays as a regression and ends with no violation at all."""
        items = [i for i in round23.ROUND23_SEEDS if i["name"].startswith(prefix) and i["flip"] == flip
                 and (only is None or i["seed"] in only)]
        self.assertEqual(len(items), count)
        verdicts = _verdicts23()
        self.assertEqual([(i["name"], verdicts[i["name"]]["got"], verdicts[i["name"]]["detail"][:200])
                          for i in items if verdicts[i["name"]]["got"] is not None], [])
        self.assertFalse([i["name"] for i in items if verdicts[i["name"]]["fires"]])

    def test_i26_two_reminders_for_one_date_does_not_fire_after_fix142(self):
        self._ends_clean("I26 ", 8)

    def test_i2_a_silence_letter_before_its_date_plus_grace_does_not_fire_after_fix142(self):
        self._ends_clean("I2 ", 4)

    def test_i5_old_a_silent_case_does_not_fire_after_fix143(self):
        self._ends_clean("I5 ", 2, round23.FLIP_SILENT, only=(21305, 22528))

    def test_i5_new_since_fix120_late_review_of_an_extension_then_data_does_not_fire_after_fix143(self):
        self._ends_clean("I5 ", 2, round23.FLIP_SILENT, only=(20358, 21409))

    def test_i11_a_case_stuck_in_new_does_not_fire_after_fix143(self):
        self._ends_clean("I11 ", 8, round23.FLIP_SILENT)

    def test_i16_erasure_queued_with_no_letter_does_not_fire_after_fix143(self):
        self._ends_clean("I16 ", 2, round23.FLIP_SILENT)

    def test_i28_is_a_known_item_after_fix143_and_asserted_neither_way(self):
        self.assertEqual([i for i in round23.ROUND23_SEEDS if i["invariant"] == "I28"], [])
        self.assertEqual([k["seed"] for k in round23.ROUND23_KNOWN if k["invariant"] == "I28"], [22705])

    def test_no_hold_sequence_fires_any_rule_after_fix141(self):
        """FIX141 flipped: each hold sequence (kept as the regression of the rule it was written against) ends clean."""
        verdicts = _verdicts23()
        self.assertEqual(len(round23.ROUND23_HOLD), 8)
        for item in round23.ROUND23_HOLD:
            verdict = verdicts[item["name"]]
            self.assertIsNone(verdict["got"], f"{item['name']} ({item['invariant']}) fires again: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])
        self.assertEqual({item["invariant"] for item in round23.ROUND23_HOLD}, {"H1", "H3", "H4"})

    def test_i9_and_c1_are_listed_as_known_items_and_not_asserted(self):
        known = round23.ROUND23_KNOWN
        self.assertEqual(sorted((k["invariant"], k["seed"]) for k in known),
                         sorted([("I9", s) for s in (20644, 21134, 22102, 22168)] + [("C1", s) for s in (20326, 22412, 22812)]
                                + [("I28", 22705)]))
        self.assertFalse({k["seed"] for k in known} & {i["seed"] for i in round23.ROUND23_SEEDS})
        self.assertEqual(len(round23.ROUND23_SEEDS) + len(known), 34)  # the 34 violating seeds of 8c759de, all accounted for

    def test_the_random_tier_reaches_the_correction_paths_and_no_hold_rule_fires_after_fix141(self):
        """R3 for the new paths (at least 2% of the sequences each), and the generator's corrections end in no hold violation."""
        counts = {key: 0 for key in round23.KEY_PATHS23}
        total, fired = 0, set()
        for number, future in enumerate(_futures23["random"]):
            summary = _result(future, f"round 23 random tier, chunk {number}")
            total += summary["sequences"]
            fired |= set(summary["hold_fired"])
            for key, hits in summary["reached"].items():
                counts[key] += hits
        self.assertEqual(total, sum(count for _first, count in RANDOM23))
        self.assertEqual(model.reach_failures(counts, total, keys=round23.KEY_PATHS23), [],
                         model.reach_line(counts, total, round23.KEY_PATHS23, "REACH OF THE ROUND 23 PATHS"))
        self.assertEqual(fired, set(), f"a hold rule fires in the random tier: {sorted(fired)}")


def _verdicts24() -> dict:
    found = {}
    for number, future in enumerate(_futures23["fixed24"]):
        for verdict in _result(future, f"round 24 fixed sequences, chunk {number}"):
            found[verdict["name"]] = verdict
    return found


class Round24Model(unittest.TestCase):
    """FIX146 (round 24, model first), RED on b337afc: the three long-tier seeds still asserted (I16 21393, I26 22845, I28 22705),
    the review's repros F3, F1 and F4 judged by the rules H6 to H10 of ``tests/model_round23.py``, the three I5 seeds of FIX142
    as clean regression seeds, and the unheld twins as controls.  On the unchanged product each of the faults FIRES, and each
    test asserts that it fires, with the tag of the fix that flips it: ``FLIP-IN-FIX147`` (F3, F1, I16), ``FLIP-IN-FIX148``
    (F4), ``FLIP-IN-FIX149`` (I26, I28).  A fix flips a test by changing its assertion to "does not fire"; none is edited to fit
    before then."""

    def _fires(self, items, flip: str, count: int) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts24()
        self.assertEqual([i["name"] for i in items if not verdicts[i["name"]]["fires"]], [],
                         f"{flip}: a fault no longer fires (the fix landed? flip this assertion and drop its tag)")
        self.assertEqual({(verdicts[i["name"]]["got"], verdicts[i["name"]]["flip"]) for i in items},
                         {(i["invariant"], flip) for i in items})

    def _clean(self, items, count: int, flip: str) -> None:
        """FIX147: the fault of this item no longer fires; the sequence stays as a regression (strict flip of ``_fires``)."""
        self.assertEqual(len(items), count)
        verdicts = _verdicts24()
        for item in items:
            verdict = verdicts[item["name"]]
            self.assertEqual(item["flip"], flip)
            self.assertIsNone(verdict["got"], f"{item['name']} fires again: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])

    def _by_rule(self, rule: str) -> list:
        return [i for i in round23.ROUND24_HOLD if i["invariant"] == rule]

    def test_i16_seed_21393_the_hold_cancels_the_erasure_letter_and_the_stage_does_not_stay_since_fix147(self):
        self._clean([i for i in round23.ROUND24_SEEDS if i["invariant"] == "I16"], 1, round23.FLIP_HELD24)

    def test_i26_seed_22845_one_reminder_for_the_one_current_date_of_the_chain_since_fix149(self):
        self._clean([i for i in round23.ROUND24_SEEDS if i["invariant"] == "I26"], 1, round23.FLIP_OLD24)

    def test_i28_seed_22705_a_hard_bounce_after_a_cancelled_reminder_leaves_a_task_since_fix149(self):
        self._clean([i for i in round23.ROUND24_SEEDS if i["invariant"] == "I28"], 1, round23.FLIP_OLD24)

    def test_f3_h6_a_held_case_cancels_a_not_sent_letter_and_sends_nothing_since_fix147(self):
        self._clean(self._by_rule("H6"), 1, round23.FLIP_HELD24)

    def test_f1_h7_the_hold_note_does_not_say_a_cancelled_letter_stays_since_fix147(self):
        self._clean(self._by_rule("H7"), 2, round23.FLIP_HELD24)

    def test_f1_h8_the_id_pause_of_a_held_case_can_be_restarted_since_fix147(self):
        self._clean(self._by_rule("H8"), 1, round23.FLIP_HELD24)

    def test_f1_h9_the_stage_of_a_held_case_does_not_say_erasure_queued_with_no_letter_since_fix147(self):
        self._clean(self._by_rule("H9"), 1, round23.FLIP_HELD24)

    def test_f4_h10_a_held_closed_cases_rescan_opens_a_new_case_and_the_row_is_met_since_fix148(self):
        self._clean(self._by_rule("H10"), 1, round23.FLIP_RESCAN24)

    def test_the_i5_seeds_of_fix142_are_clean_regression_seeds_and_the_unheld_twins_are_clean_controls(self):
        verdicts = _verdicts24()
        for item in round23.ROUND24_CLEAN + round23.ROUND24_CONTROLS:
            verdict = verdicts[item["name"]]
            self.assertIsNone(verdict["got"], f"{item['name']} fires: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])
        self.assertEqual([i["seed"] for i in round23.ROUND24_CLEAN], [20028, 22276, 22358])

    def test_every_round24_item_was_judged_and_the_tags_are_the_brief(self):
        verdicts = _verdicts24()
        self.assertEqual(sorted(verdicts), sorted(i["name"] for i in round23.ROUND24_ALL))
        self.assertEqual(len(round23.ROUND24_ALL), 14)
        tags = {i["name"]: i["flip"] for i in round23.ROUND24_SEEDS + round23.ROUND24_HOLD}
        self.assertEqual(sorted(set(tags.values())), ["FLIP-IN-FIX147", "FLIP-IN-FIX148", "FLIP-IN-FIX149"])
        self.assertEqual({tag: sum(1 for t in tags.values() if t == tag) for tag in set(tags.values())},
                         {"FLIP-IN-FIX147": 6, "FLIP-IN-FIX148": 1, "FLIP-IN-FIX149": 2})


def _verdicts25() -> dict:
    found = {}
    for number, future in enumerate(_futures25["fixed"]):
        for verdict in _result(future, f"round 25 fixed sequences, chunk {number}"):
            found[verdict["name"]] = verdict
    return found


class Round25Model(unittest.TestCase):
    """FIX151 (round 25, model first), RED on a6cf676: the round-24 review's N4, N1, N2 and N3 as fixed sequences, and the rules
    H6 to H10 on RANDOM sequences (``generate23`` with hold24 forced on, as the review's ``rt24.py`` ran them).  On the unchanged
    product each fault FIRES, and each test asserts that it fires, with the tag of the fix that flips it: ``FLIP-IN-FIX152`` (N4),
    ``FLIP-IN-FIX153`` (N1), ``FLIP-IN-FIX154`` (N2, N3).  A fix flips a test by changing its assertion to "does not fire"; none
    is edited to fit before then.  N5 (H2 strict) is a rule of the model, tested in ``Round25HoldChecks`` of the harness tests."""

    def _fires(self, items, flip: str, count: int, detail: str) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts25()
        self.assertEqual([i["name"] for i in items if not verdicts[i["name"]]["fires"]], [],
                         f"{flip}: a fault no longer fires (the fix landed? flip this assertion and drop its tag)")
        self.assertEqual({(verdicts[i["name"]]["got"], verdicts[i["name"]]["flip"]) for i in items},
                         {(i["invariant"], flip) for i in items})
        for item in items:
            self.assertIn(detail, verdicts[item["name"]]["detail"], item["name"])

    def _clean(self, items, count: int, flip: str) -> None:
        """FIX152: the fault of this item no longer fires; the sequence stays as a regression (strict flip of ``_fires``)."""
        self.assertEqual(len(items), count)
        verdicts = _verdicts25()
        for item in items:
            verdict = verdicts[item["name"]]
            self.assertEqual(item["flip"], flip)
            self.assertIsNone(verdict["got"], f"{item['name']} fires again: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])

    def test_n4_a_new_id_request_on_a_held_case_opens_a_more_info_task_that_restarts_its_date_since_fix152(self):
        self._clean(round23.ROUND25_N4, 2, round23.FLIP_N4)

    def test_n1_the_erasure_letters_own_reminder_and_pack_do_not_depend_on_the_run_spacing_since_fix153(self):
        self._clean(round23.ROUND25_N1, 1, round23.FLIP_N1)
        verdict = _verdicts25()[round23.ROUND25_N1[0]["name"]]
        self.assertGreaterEqual(verdict["state"]["erasure_reminders"], 1)
        self.assertGreaterEqual(verdict["state"]["erasure_packs"], 1)

    def test_n2_not_sent_on_a_held_case_mends_the_stage_and_the_note_since_fix154(self):
        items = round23.ROUND25_N2
        self.assertEqual([i["invariant"] for i in items], ["H9", "H11", "H11"])
        self._clean(items, 3, round23.FLIP_N23)

    def test_n3_the_note_of_a_second_correction_describes_what_the_engine_did_since_fix154(self):
        self._clean(round23.ROUND25_N3, 2, round23.FLIP_N23)
        self.assertEqual([i["seed"] for i in round23.ROUND25_N3], [60076, 60235])

    def test_the_controls_are_clean_and_i26_seed_22845_stays_fixed(self):
        verdicts = _verdicts25()
        for item in round23.ROUND25_CONTROLS:
            verdict = verdicts[item["name"]]
            self.assertIsNone(verdict["got"], f"{item['name']} fires: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])
        self.assertEqual(verdicts[round23.ROUND25_CONTROLS[2]["name"]]["state"],  # the daily run: one reminder, one pack
                         {"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1})
        i26 = _verdicts24()["I26 22845"]  # I26 (two reminders for ONE date) must stay fixed while N1 is mended
        self.assertIsNone(i26["got"], i26["detail"][:300])

    def test_h6_to_h10_on_random_sequences_are_quiet_since_fix154(self):
        total, found, fired = 0, [], set()
        for number, future in enumerate(_futures25["random"]):
            summary = _result(future, f"round 25 random sequences, chunk {number}")
            total += summary["sequences"]
            fired |= set(summary["hold_fired"])
            found += [(v["invariant"], v["seed"]) for v in summary["violations"]]
        self.assertEqual(total, sum(count for _first, count in RANDOM25))
        # N3 (fixed in FIX154): the three seeds of the review's 300 that fall in these 60 sequences (60028, 60060, 60076) no
        # longer fire; H6 to H10 are quiet on every random sequence, and the harness does not crash on any
        self.assertEqual(sorted(found), [], "H6 to H10 fire on a random sequence")
        self.assertEqual(fired, set())

    def test_every_round25_item_was_judged_and_the_tags_are_the_brief(self):
        verdicts = _verdicts25()
        self.assertEqual(sorted(verdicts), sorted(i["name"] for i in round23.ROUND25_ALL))
        self.assertEqual(len(round23.ROUND25_ALL), 11)
        tags = [i["flip"] for i in round23.ROUND25_N4 + round23.ROUND25_N1 + round23.ROUND25_N2 + round23.ROUND25_N3]
        self.assertEqual({tag: tags.count(tag) for tag in set(tags)}, {"FLIP-IN-FIX152": 2, "FLIP-IN-FIX153": 1, "FLIP-IN-FIX154": 5})
        self.assertEqual({i["flip"] for i in round23.ROUND25_CONTROLS}, {""})


def _verdicts26() -> dict:
    found = {}
    for number, future in enumerate(_futures26):
        for verdict in _result(future, f"round 26 fixed sequences, chunk {number}"):
            found[verdict["name"]] = verdict
    return found


class Round26Model(unittest.TestCase):
    """FIX156 (round 26, model first), RED on 02b6b0e: the round-25 review's P1, P2, P3 as fixed sequences.  The product faults
    FIRE and each test asserts that they fire, with the tag of the fix that flips it: ``FLIP-IN-FIX157`` (P1, owner decision D2;
    flipped in FIX157), ``FLIP-IN-FIX158`` (P2; flipped in FIX158).  A fix flips a test by changing its assertion to "does not fire"; none is edited to fit before then.
    D2 (the model's I26 reads the erasure letter as its own chain) and D3 (H2 accepts a held case's date move tied to the reply
    that paused it) are rules of the MODEL: their items are clean at once, and their unit tests are in the harness tests."""

    def _fires(self, items, flip: str, count: int, detail: str) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts26()
        self.assertEqual([i["name"] for i in items if not verdicts[i["name"]]["fires"]], [],
                         f"{flip}: a fault no longer fires (the fix landed? flip this assertion and drop its tag)")
        self.assertEqual({(verdicts[i["name"]]["got"], verdicts[i["name"]]["flip"]) for i in items},
                         {(i["invariant"], flip) for i in items})
        for item in items:
            self.assertIn(detail, verdicts[item["name"]]["detail"], item["name"])

    def _clean(self, items, count: int) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts26()
        for item in items:
            verdict = verdicts[item["name"]]
            self.assertEqual(item["flip"], "")
            self.assertIsNone(verdict["got"], f"{item['name']} fires: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])

    def test_p1_the_erasure_date_of_seed_22845_is_reminded_and_gets_its_pack_whatever_the_run_spacing(self):
        # FIX157 (D2): the erasure letter is its own request, so its date is reminded and its silence_erasure pack is built at
        # ANY run spacing, also when the readdress of the access letter has its date two days later (seeded, 7 and 30 days)
        self._clean(round23.ROUND26_P1, 3)
        for item in round23.ROUND26_P1:
            self.assertEqual(_verdicts26()[item["name"]]["state"], {"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1},
                             item["name"])

    def test_p1_a_run_every_day_or_every_2_days_reminds_the_erasure_date_and_builds_its_pack(self):
        self._clean(round23.ROUND26_P1_CLEAN, 2)
        for item in round23.ROUND26_P1_CLEAN:
            self.assertEqual(_verdicts26()[item["name"]]["state"], {"erasure_sent": 1, "erasure_reminders": 1, "erasure_packs": 1})

    def test_d2_the_two_reminders_of_two_requests_on_seed_22845_are_not_an_i26_duplicate(self):
        self._clean(round23.ROUND26_I26, 2)
        self.assertEqual([i["only"] for i in round23.ROUND26_I26], [("I26",), ("I26",)])  # judged by I26 alone, as the review did

    def test_p2_the_note_after_correcting_a_held_cases_new_id_request_says_only_what_the_engine_did(self):
        # FIX158: no cancelled id_wall letter when none existed, and the pause stated truthfully while a date is paused
        self._clean(round23.ROUND26_P2, 1)

    def test_p3_d3_a_held_cases_date_moves_when_its_id_more_info_task_is_answered_or_declined_and_h2_is_quiet(self):
        self._clean(round23.ROUND26_D3, 6)  # judged by EVERY rule (the review's --h25)

    def test_every_round26_item_was_judged_and_the_tags_are_the_brief(self):
        verdicts = _verdicts26()
        self.assertEqual(sorted(verdicts), sorted(i["name"] for i in round23.ROUND26_ALL))
        self.assertEqual(len(round23.ROUND26_ALL), 14)
        names = [i["name"] for i in round23.ROUND26_ALL]
        self.assertEqual(len(names), len(set(names)))
        tags = [i["flip"] for i in round23.ROUND26_ALL if i["flip"]]
        self.assertEqual({tag: tags.count(tag) for tag in set(tags)}, {})


def _verdicts27() -> dict:
    found = {}
    for number, future in enumerate(_futures27):
        for verdict in _result(future, f"round 27 fixed sequences, chunk {number}"):
            found[verdict["name"]] = verdict
    return found


class Round27Model(unittest.TestCase):
    """FIX161 (round 27, model first), RED on 609a3fd: the round-26 review's Q1, Q3 (and Q4 at unit level), Q5 and Q6 as fixed sequences.
    The product faults FIRE and each test asserts that they fire, with the tag of the fix that flips it: ``FLIP-IN-FIX162`` (Q1: a
    reminder window left open for good), ``FLIP-IN-FIX163`` (Q3 and Q4: a date that gets no reminder).  A fix flips a test by
    changing its assertion to "does not fire"; none is edited to fit before then.  Q5 (H2 after a corrected id_request) and Q6 (I25
    reads the erasure letter as its own chain) are rules of the MODEL: their items are clean at once, and their unit tests are in the
    harness tests."""

    def _fires(self, items, flip: str, count: int, detail: str) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts27()
        self.assertEqual([i["name"] for i in items if not verdicts[i["name"]]["fires"]], [],
                         f"{flip}: a fault no longer fires (the fix landed? flip this assertion and drop its tag)")
        self.assertEqual({(verdicts[i["name"]]["got"], verdicts[i["name"]]["flip"]) for i in items},
                         {(i["invariant"], flip) for i in items})
        for item in items:
            self.assertIn(detail, verdicts[item["name"]]["detail"], item["name"])

    def _clean(self, items, count: int) -> None:
        self.assertEqual(len(items), count)
        verdicts = _verdicts27()
        for item in items:
            verdict = verdicts[item["name"]]
            self.assertEqual(item["flip"], "")
            self.assertIsNone(verdict["got"], f"{item['name']} fires: {verdict['detail'][:300]}")
            self.assertFalse(verdict["fires"], item["name"])

    def test_q1_a_second_silence_that_can_get_no_pack_escalates_and_leaves_no_reminder_window_open_since_fix162(self):
        # flipped in FIX162: the window is missed on the run it ended and the silence escalates (as at 02b6b0e)
        self._clean(round23.ROUND27_Q1, 3)

    def test_q1_controls_a_country_with_an_authority_entry_and_pt_leave_no_window_open(self):
        self._clean(round23.ROUND27_Q1_CLEAN, 3)

    def test_q3_an_erasure_letter_and_an_access_readdress_of_the_same_day_are_each_reminded_since_fix163(self):
        # flipped in FIX163: both dates are reminded at every spacing (seeded, every day, every 7 days), as in v0.3.1
        self._clean(round23.ROUND27_Q3, 3)

    def test_q3_controls_two_dates_two_days_apart_and_a_readdress_of_the_erasure_letter_are_reminded_once_each(self):
        self._clean(round23.ROUND27_Q3_CLEAN, 4)

    def test_q5_h2_accepts_the_d3_move_after_the_held_id_request_is_corrected_and_then_answered(self):
        self._clean(round23.ROUND27_Q5, 4)  # judged by EVERY rule

    def test_q6_i25_reads_the_erasure_letters_own_reminder_against_its_own_date_with_every_rule_on(self):
        self._clean(round23.ROUND27_Q6, 5)  # judged by EVERY rule, not by I26 alone

    def test_every_round27_item_was_judged_and_the_tags_are_the_brief(self):
        verdicts = _verdicts27()
        self.assertEqual(sorted(verdicts), sorted(i["name"] for i in round23.ROUND27_ALL))
        self.assertEqual(len(round23.ROUND27_ALL), 22)
        names = [i["name"] for i in round23.ROUND27_ALL]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual([i["flip"] for i in round23.ROUND27_ALL if i["flip"]], [])  # every round-27 flip is done


class MutationsKilled(unittest.TestCase):
    def test_every_product_mutation_is_killed_by_a_named_test_on_an_assertion(self):
        """FIX88, FIX97: break the product thirty ways on a temporary copy; each break must fail a named test."""
        spec = importlib.util.spec_from_file_location("mutate_check", model.ROOT / "tools" / "mutate_check.py")
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        started = time.monotonic()
        results = tool.run_all(workers=3)
        _mutation_seconds.append(time.monotonic() - started)
        self.assertEqual([item["name"] for item in results], list(tool.MUTATIONS))
        self.assertEqual([(item["name"], item["result"]) for item in results if item["result"] != "killed"], [],
                         "\n".join(item["tail"] for item in results if item["result"] != "killed"))


def tearDownModule():
    helpers.watchdog_stop()
    try:
        if _pool is not None:
            # FIX117: no wait; pending jobs cancelled, a stuck worker killed.  R42: a worker that survives the kill raises
            # helpers.PoolSurvivor here, so the tier fails (an error of tearDownModule) instead of ending quietly.
            helpers.shutdown_pool(_pool)
    finally:
        print(f"\nmodel test tier: {TOTAL_SEQUENCES} sequences (max_steps {MAX_STEPS}) plus the fixed sequences in "
              f"{max(_done_at, default=0):.0f}s wall-clock on {WORKERS} worker processes; the mutation check took "
              f"{max(_mutation_seconds, default=0):.0f}s; the whole tier {time.monotonic() - _started:.0f}s")


if __name__ == "__main__":
    unittest.main()
