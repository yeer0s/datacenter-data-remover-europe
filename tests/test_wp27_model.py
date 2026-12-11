"""FIX77: the model test is strict and part of the discovered suite.

``tests/model_invariants.py`` runs random deadline and closing sequences and checks the invariants
after every step.  Here it runs from fixed base seeds, 3000 sequences in all, split over a few test
methods so a failure names the seed range.  A violation fails the test with the seed, the invariant
and the shortest failing sequence.  Nothing is marked ``expectedFailure``.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import time
import unittest

from tests import model_invariants as model

#: ``(first seed, sequences)``; the ranges do not overlap and add up to ``TOTAL_SEQUENCES``.
SEED_RANGES = ((1, 500), (1001, 500), (2001, 500), (3001, 500), (4001, 500), (5001, 500))
TOTAL_SEQUENCES = 3000
#: Shorter than the tool's default (25): a sequence costs about 0.9 s at 25 steps.  The findings so
#: far needed at most 7 events.  Never fewer than 3000 sequences.
MAX_STEPS = 6
#: Each range runs as worker processes of this many sequences (one process cannot do 3000 in a minute).
CHUNK = 125
WORKERS = min(24, os.cpu_count() or 1)

_started = time.monotonic()
_done_at: list[float] = []
_futures: dict = {}
_pool = None


def _work(first: int, count: int, fixed: bool) -> dict:
    """One chunk of seeds, run in a worker process (own environment and temporary homes)."""
    return model.run(count, first, MAX_STEPS, fixed=fixed)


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
        found = [v for item in summaries for v in item["violations"]]
        self.assertEqual(found, [], f"seeds {first}..{first + count - 1}: {len(found)} violation(s)\n"
                         + "\n".join(_describe(v) for v in found[:3]))

    def test_seeds_0001_to_0500(self):
        self._run_range(*SEED_RANGES[0])

    def test_seeds_1001_to_1500(self):
        self._run_range(*SEED_RANGES[1])

    def test_seeds_2001_to_2500(self):
        self._run_range(*SEED_RANGES[2])

    def test_seeds_3001_to_3500(self):
        self._run_range(*SEED_RANGES[3])

    def test_seeds_4001_to_4500(self):
        self._run_range(*SEED_RANGES[4])

    def test_seeds_5001_to_5500(self):
        self._run_range(*SEED_RANGES[5])

    def test_the_ranges_cover_at_least_3000_distinct_sequences(self):
        seeds = {seed for first, count in SEED_RANGES for seed in range(first, first + count)}
        self.assertEqual(sum(count for _first, count in SEED_RANGES), len(seeds))
        self.assertGreaterEqual(len(seeds), TOTAL_SEQUENCES)
        self.assertTrue(all(count % CHUNK == 0 for _first, count in SEED_RANGES))


def tearDownModule():
    if _pool is not None:
        _pool.shutdown(wait=True, cancel_futures=True)
    if _done_at:
        print(f"\nmodel test: {TOTAL_SEQUENCES} sequences (max_steps {MAX_STEPS}) in {max(_done_at):.0f}s "
              f"on {WORKERS} worker processes")


if __name__ == "__main__":
    unittest.main()
