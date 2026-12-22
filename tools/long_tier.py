"""The long tier of the model, run so that it can fail (FIX140).

The long run of 8c759de printed ``violations: I11 x1, R3 x1`` and then ``batch 0 rc=0`` for every batch, read its tests from a
temporary clone that was gone, and printed ``LONG DONE`` all the same.  This driver:

* checks that the clone and ``tests/model_invariants.py`` exist before the run and again before EACH batch;
* runs each batch as ``python tests/model_invariants.py --seeds N --base-seed S`` in the clone, with no ``--report`` (that flag
  makes the model exit 0 on a violation) and no shell pipe: the exit code is the one ``subprocess`` returns;
* fails a batch on a non-zero exit code, on a missing ``N sequences`` line or ``violations:`` line, on a count that is not the one
  asked for, and on any violation in the ``violations:`` line even when the exit code is 0 (R1 and R3, the model's own coverage
  checks, are violations too: a batch that lets a key state fall under 2% fails, and the line says it is a coverage check);
* prints ``LONG DONE`` only when every batch asked for ran and passed, and exits 1 otherwise (``LONG FAILED``).

``check_log`` reads a finished log the same way, so a log that says ``LONG DONE`` without every batch having run is a failure.
Tests: ``tests.test_wp27_model_harness.LongTierDriver`` (each failure mode with a fake batch command and temporary folders).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

MODEL = Path("tests") / "model_invariants.py"
COVERAGE = ("R1", "R3")  # the model's own checks: a batch fails on them, and the message says what they are
_SUMMARY = re.compile(r"^model_invariants: (\d+) sequences from seed (\d+)", re.M)
_VIOLATIONS = re.compile(r"^violations: (.*)$", re.M)
_BATCH_END = re.compile(r"^batch (\d+) rc=(-?\d+)$", re.M)


def check_setup(clone: Path) -> list[str]:
    """The reasons the run cannot start (or go on): the clone is not a folder, or it has no model test file."""
    if not Path(clone).is_dir():
        return [f"the clone {clone} does not exist"]
    if not (Path(clone) / MODEL).is_file():
        return [f"the test file {Path(clone) / MODEL} is missing"]
    return []


def batch_command(per_batch: int, base_seed: int) -> list[str]:
    return [sys.executable, str(MODEL), "--seeds", str(per_batch), "--base-seed", str(base_seed)]


def judge_batch(index: int, code: int, output: str, per_batch: int) -> list[str]:
    """Why batch *index* failed (empty when it passed): exit code, summary line, count, violations."""
    problems = []
    if code != 0:
        problems.append(f"batch {index}: exit code {code}")
    seen = _SUMMARY.search(output)
    if seen is None:
        problems.append(f"batch {index}: no 'N sequences from seed S' line in the output")
    elif int(seen.group(1)) != per_batch:
        problems.append(f"batch {index}: {seen.group(1)} sequences ran, {per_batch} were asked for")
    lines = _VIOLATIONS.findall(output)
    if not lines:
        problems.append(f"batch {index}: no 'violations:' line in the output")
    elif lines[-1].strip() != "none":
        kinds = [part.strip().split(" x")[0] for part in lines[-1].split(",")]
        note = " (" + ", ".join(k for k in kinds if k in COVERAGE) + " are the model's own coverage checks)" \
            if any(k in COVERAGE for k in kinds) else ""
        problems.append(f"batch {index}: violations: {lines[-1].strip()}{note}")
    return problems


BATCH_LIMIT = 3 * 3600  # seconds one batch may take (a 200-seed batch took about 25 minutes at 8c759de)


def default_run(command: list[str], cwd: Path, limit: int = BATCH_LIMIT) -> tuple[int, str]:
    """One batch as a child process: no shell, no pipe; the exit code is the child's (124 when it ran over *limit*)."""
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=limit)
    except subprocess.TimeoutExpired:
        return 124, f"the batch ran over {limit} seconds and was stopped"
    return done.returncode, done.stdout + done.stderr


def run_batches(clone: Path, batches: int, per_batch: int, base_seed: int, run_batch=None, log=print) -> dict:
    """Run *batches* batches of *per_batch* seeds; ``{ok, asked, ran, problems}``.  *run_batch(command, cwd)* returns
    ``(exit code, output)``; a test injects a fake one."""
    run_batch = run_batch or default_run
    problems, ran = [], 0
    for index in range(batches):
        stop = check_setup(clone)
        if stop:
            problems += [f"before batch {index}: {line}" for line in stop]
            break
        start = base_seed + index * per_batch
        log(f"=== batch {index} base-seed {start}")
        code, output = run_batch(batch_command(per_batch, start), Path(clone))
        ran += 1
        log(output.rstrip())
        log(f"batch {index} rc={code}")
        problems += judge_batch(index, code, output, per_batch)
    if ran != batches:
        problems.append(f"{ran} of {batches} batches ran")
    return {"ok": not problems, "asked": batches, "ran": ran, "problems": problems}


def verdict_line(report: dict) -> str:
    """``LONG DONE`` only for a run in which every batch asked for ran and passed."""
    if report["ok"] and report["ran"] == report["asked"]:
        return f"LONG DONE: {report['ran']} of {report['asked']} batches ran, all passed"
    return f"LONG FAILED: {report['ran']} of {report['asked']} batches ran; " + "; ".join(report["problems"])


def check_log(text: str, batches: int, per_batch: int | None = None) -> list[str]:
    """Read a finished log: the problems with it (empty when it is a clean long run of *batches* batches).  A ``LONG DONE`` line
    never counts for anything by itself."""
    problems = []
    ends = _BATCH_END.findall(text)
    if len(ends) != batches:
        problems.append(f"{len(ends)} batch result lines, {batches} batches asked for")
    problems += [f"batch {i} rc={rc}" for i, rc in ends if int(rc) != 0]
    sections = re.split(r"^=== batch \d+ base-seed \d+$", text, flags=re.M)[1:]
    if len(sections) != batches:
        problems.append(f"{len(sections)} batch sections, {batches} batches asked for")
    for index, section in enumerate(sections):
        if per_batch is not None:
            problems += [p for p in judge_batch(index, 0, section, per_batch) if "exit code" not in p]
        else:
            lines = _VIOLATIONS.findall(section)
            if not lines or lines[-1].strip() != "none":
                problems.append(f"batch {index}: violations: {lines[-1].strip() if lines else 'no line'}")
    if "LONG DONE" in text and problems:
        problems.append("LONG DONE is printed, but not every batch ran and passed")
    elif "LONG DONE" not in text and not problems:
        problems.append("every batch passed, but there is no LONG DONE line")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run the long tier of the model so that it can fail.")
    parser.add_argument("--clone", type=Path, help="the clone to test (it must hold tests/model_invariants.py)")
    parser.add_argument("--batches", type=int, default=15)
    parser.add_argument("--per-batch", type=int, default=200)
    parser.add_argument("--base-seed", type=int, default=20001)
    parser.add_argument("--log", type=Path, help="also write the log here")
    parser.add_argument("--check-log", type=Path, help="read a finished log instead of running")
    args = parser.parse_args(argv)
    if args.check_log:
        problems = check_log(args.check_log.read_text(encoding="utf-8", errors="replace"), args.batches, args.per_batch)
        for line in problems:
            print(f"LONG LOG FAILED: {line}")
        return 1 if problems else 0
    if args.clone is None:
        parser.error("--clone is required")
    lines: list[str] = []

    def log(line: str) -> None:
        lines.append(line)
        print(line, flush=True)
    report = run_batches(args.clone, args.batches, args.per_batch, args.base_seed, log=log)
    final = verdict_line(report)
    log(final)
    if args.log:
        args.log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
