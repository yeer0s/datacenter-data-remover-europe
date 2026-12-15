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

from tests import model_invariants as model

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


def setUpModule():
    global _pool, _started
    _started = time.monotonic()
    _pool = concurrent.futures.ProcessPoolExecutor(max_workers=WORKERS)
    for first, count in SEED_RANGES:
        _futures[first] = [_pool.submit(_work, start, CHUNK, first == SEED_RANGES[0][0] and start == first)
                           for start in range(first, first + count, CHUNK)]


def _describe(violation: dict) -> str:
    return (f"{violation['invariant']} on {'sequence' if isinstance(violation['seed'], str) else 'seed'} "
            f"{violation['seed']} at step {violation['step']} (brokers {violation['brokers']}): "
            f"{violation['detail']}\n  shortest failing sequence: {json.dumps(violation['events'])}")


class ModelStrict(unittest.TestCase):
    def _run_range(self, first: int, count: int) -> None:
        summaries = [future.result() for future in _futures[first]]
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
            for future in _futures[first]:
                for kind, (tried, refused) in future.result()["refusals"].items():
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
            for future in _futures[first]:
                summary = future.result()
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
    if _pool is not None:
        _pool.shutdown(wait=True, cancel_futures=True)
    print(f"\nmodel test tier: {TOTAL_SEQUENCES} sequences (max_steps {MAX_STEPS}) plus the fixed sequences in "
          f"{max(_done_at, default=0):.0f}s wall-clock on {WORKERS} worker processes; the mutation check took "
          f"{max(_mutation_seconds, default=0):.0f}s; the whole tier {time.monotonic() - _started:.0f}s")


if __name__ == "__main__":
    unittest.main()
