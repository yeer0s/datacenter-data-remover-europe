#!/usr/bin/env python3
"""Model test: random deadline and closing sequences, invariants after every step (FIX72).

Not named ``test_*``, so ``unittest`` discovery does not run it.  It is a measuring tool:
``python tests/model_invariants.py --seeds 200 --base-seed 1 --report`` prints a summary and
exits 0; without ``--report`` it exits 1 on any violation.  Each sequence runs in a fresh
copy of one template home, against the fake SMTP server on 127.0.0.1, with ``BR_TODAY`` moved
by the sequence itself; the real ``BR_HOME`` is never touched.

The invariants (I1 to I7) live in small pure functions over plain data so a test can hand
them a violating state and see them flag it (``tests/test_wp27_model_harness.py``).
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import csv
import datetime as _dt
import hashlib
import io
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brokerrights import (  # noqa: E402
    brokers, cli, complaints, config, db, drafting, followup, health, paths, routine, scheduler,
    subjects, tasks, util,
)
from brokerrights.errors import BrError  # noqa: E402
from tests import helpers  # noqa: E402
from tools.fakesmtp import FakeSMTP  # noqa: E402

# The classifier compiles about a thousand patterns per run; the stdlib cache keeps 512 and
# throws them away.  A bigger cache makes a sequence several times faster (a harness setting only).
for _name in ("_MAXCACHE", "_MAXCACHE2"):
    if hasattr(re, _name):
        setattr(re, _name, 100000)

FIXTURES = ROOT / "tests" / "fixtures"
REPLIES = FIXTURES / "replies"

START_DAY = _dt.date(2027, 3, 1)
GRACE_DAYS = 2  # followup._REMINDER_GRACE_DAYS: the days after the date before a reminder
DEFAULT_MAX_STEPS = 25
EXPENSIVE_EVERY = 5  # I4 (text vs CSV) and I7 (dry-run purity) run every 5 steps and at the sequence end
PROGRESS_EVERY = 20  # one progress line per 20 random sequences

#: Slug -> broker id.  ``tempfail`` is added to the template (its address is answered 451).
BROKERS = {
    "pt-people": "d-pt-people-example",
    "es-lists": "d-es-lists-example",
    "de-adr": "d-de-adr-example",
    "uk-search": "d-uk-search-example",
    "fr-mkt": "d-fr-mkt-example",
    "tempfail": "d-tempfail-example",
}
BROKER_DOMAIN = {
    "pt-people": "pt-people.example", "es-lists": "es-lists.example",
    "de-adr": "de-adr.example", "uk-search": "uk-search.example",
    "fr-mkt": "fr-mkt.example", "tempfail": "tempfail-co.example",
}

#: Reply class -> (fixture, the domain the fixture was written for).
REPLY_FIXTURE = {
    "refused": ("refused_en", "pt-people.example"),
    "id_request": ("id_request_en", "de-adr.example"),
    "data_provided": ("data_provided_en_csv", "pt-people.example"),
    "no_data": ("no_data_en", "es-lists.example"),
    "claimed_erased": ("erasure_confirmed_fr", "pt-people.example"),
    "extension": ("extension_en", "pt-people.example"),
    "use_form": ("use_form_de", "de-adr.example"),
    "other": ("auto_reply_en", "pt-people.example"),
    "bounce": ("bounce_dsn_ours", "pt-people.example"),
    "more_info": ("id_request_en", "de-adr.example"),
}
#: Reply class -> (line of the fixture to replace, the text that makes it that class).
REPLY_BODY = {
    "more_info": ("to process your request please send us a copy of your passport or national ID card.",
                  "Please provide your date of birth so we can locate your records."),
}
REVIEW_OUTCOMES = ("refused", "data_provided", "no_data", "erasure_confirmed", "acknowledged",
                   "auto_reply", "id_request", "extension", "unknown", "more_info_request")

_ENV_KEYS = helpers._ENV_KEYS + ("BR_SCHEDULER_TOKEN_FILE",)

SUBSTANTIVE = ("data_provided", "no_data", "erasure_confirmed", "refused")
CLOSED_PREFIX = "closed"
PENDING = ("planned", "drafted", "sending", "send_unknown")
RESPONSE_KINDS = ("statutory_response", "extended_response")
SILENCE_KINDS = ("reminder", "erasure_objection")

EVENT_WEIGHTS = (
    ("run_real", 6), ("run_dry", 2), ("time", 7), ("reply", 7), ("review", 3), ("close", 1),
    ("cancel_pending", 1), ("resume", 2), ("scope", 2), ("form_done", 2), ("complaint_filed", 1),
    # round 12 (FIX76): replies to the other request, task outcomes, a letter ordered by hand
    ("reply_erasure", 2), ("more_info_done", 2), ("tasks_letter", 1), ("send_unknown", 1),
    ("unknown_confirm", 1), ("mailbox_down", 1),
)

#: Event kinds that take one case index and nothing else.
_INDEX_ONLY = ("close", "cancel_pending", "resume", "complaint_filed", "tasks_letter", "send_unknown",
                "mailbox_down")


# ---------------------------------------------------------------------------
# The invariants, as pure functions over plain data
# ---------------------------------------------------------------------------


def is_closed(stage: str) -> bool:
    """Closed for sending: any ``closed_*`` stage, and ``complaint_filed``."""
    return str(stage).startswith(CLOSED_PREFIX) or str(stage) == "complaint_filed"


def check_i1(closed_refs, sent_case_refs) -> list[str]:
    """I1: case refs that got a letter (sent or dry-published) although the case was closed."""
    closed = set(closed_refs)
    return sorted({ref for ref in sent_case_refs if ref in closed})


def check_i2(letters) -> list[str]:
    """I2: silence letters sent before the valid response date plus grace.

    *letters*: dicts ``{ref, sent_on (date), valid_due (date|None), paused (bool)}`` for the
    reminders and silence erasure letters that left in one run.
    """
    bad = []
    for letter in letters:
        due = letter.get("valid_due")
        too_early = due is None or letter["sent_on"] <= due + _dt.timedelta(days=GRACE_DAYS)
        if letter.get("paused") or too_early:
            bad.append(str(letter["ref"]))
    return sorted(bad)


def check_i3(before: dict, after: dict) -> list[str]:
    """I3: closed cases whose stage changed.  Both arguments: ``case ref -> stage``."""
    return sorted(ref for ref, now in after.items()
                  if ref in before and is_closed(before[ref]) and before[ref] != now)


def check_i6(reminders) -> list[str]:
    """I6: ``(case_ref, parent_ref, state)`` triples with more than one live reminder per request."""
    seen: dict[tuple, int] = {}
    for case_ref, parent_ref, state in reminders:
        if state in ("cancelled", "failed"):
            continue
        key = (case_ref, parent_ref)
        seen[key] = seen.get(key, 0) + 1
    return sorted(f"{case}/{parent}" for (case, parent), count in seen.items() if count > 1)


def check_i5(cases, health_silent: int) -> list[str]:
    """I5: open cases with nothing following them up, and H023 must agree.

    *cases*: dicts ``{ref, stage, paused, open_deadline, pending, open_task, held}``.
    """
    silent = [str(c["ref"]) for c in cases
              if not is_closed(c["stage"]) and c["stage"] != "new" and not c["paused"]
              and not (c["open_deadline"] or c["pending"] or c["open_task"] or c["held"])]
    out = [f"silent case {ref}" for ref in silent]
    if silent and not health_silent:
        out.append("H023 silent on silent cases " + ", ".join(silent))
    if health_silent and not silent:
        out.append(f"H023 fires on {health_silent} case(s) that have follow-up")
    return sorted(out)


_STAGE_WRITE = re.compile(r"UPDATE\s+cases\s+SET\b(?:(?!\bWHERE\b).)*?\bstage\s*=", re.I | re.S)


def check_i8(root=None) -> list[str]:
    """I8: ``file:line`` of every SQL string that writes ``cases.stage`` outside ``followup._set_case``.

    A static check over the package source, run once per run.  The setter itself builds its SET
    list from pieces, so it never matches; if it cannot be found the check says so (it would
    otherwise pass on an empty package).
    """
    root = Path(root) if root else ROOT / "brokerrights"
    found, setter = [], False
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_set_case":
                setter = setter or any(isinstance(n, ast.Constant) and n.value == "stage = ?"
                                       for n in ast.walk(node))
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and _STAGE_WRITE.search(node.value)):
                found.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    if not setter:
        found.append("the setter _set_case was not found")
    return sorted(found)


def check_i9(sentences) -> list[str]:
    """I9: a response-deadline sentence names the request it answers, and only a reply to that request marks it met.

    *sentences*: dicts ``{ref, named (a sentence with the ref was found), said (outcome word),
    reply_for_request (a reviewed substantive reply linked to that request arrived in time)}``.
    """
    bad = []
    for item in sentences:
        if not item["named"]:
            bad.append(f"{item['ref']}: no sentence names the request")
        elif item["said"] == "met" and not item["reply_for_request"]:
            bad.append(f"{item['ref']}: said met, but no reply to that request arrived in time")
    return sorted(bad)


def check_i10(resumed: dict) -> list[int]:
    """I10: deadline ids resumed by a ``more_info`` task that is older than the pause it ended.

    *resumed*: ``deadline id -> {since (day the pause began), id_reply_sent (our reply to the ID
    demand went out, which is a valid reason to resume), task_days (the days the case's done
    more_info tasks were opened)}``.  A resume is the fault when no ID reply was sent, a done
    task exists, and every such task was opened before the pause began.
    """
    return sorted(i for i, item in resumed.items()
                  if not item["id_reply_sent"] and item["task_days"] and item["since"] is not None
                  and max(item["task_days"]) < item["since"])


# ---------------------------------------------------------------------------
# Fixed regression sequences (round 12): scenarios a review reproduced, run before the random ones
# ---------------------------------------------------------------------------

#: Escalation: reminder, then the erasure letter, then the complaint pack (a case ready to file).
_ESCALATE = [("run_real",), ("time", 33), ("run_real",), ("time", 33), ("run_real",),
             ("time", 40), ("run_real",)]

#: ``(name, brokers, events, event kinds that must really apply, not be skipped)``.
FIXED_SEQUENCES = [
    ("late reply to the access request while an erasure deadline exists", ["pt-people"],
     _ESCALATE + [("reply", 0, "data_provided"), ("run_real",), ("time", 35), ("run_real",)],
     ("reply",)),
    ("extension notice reviewed in time", ["pt-people"],
     [("run_real",), ("reply", 0, "extension"), ("run_real",), ("review", 0, "extension"),
      ("run_real",), ("time", 33), ("run_real",), ("time", 33), ("run_real",)],
     ("reply", "review")),
    ("extension notice reviewed late", ["pt-people"],
     [("run_real",), ("reply", 0, "extension"), ("run_real",), ("time", 33), ("run_real",),
      ("review", 0, "extension"), ("run_real",), ("time", 40), ("run_real",)],
     ("reply", "review")),
    ("form done in the grace period", ["de-adr"],
     [("run_real",), ("reply", 0, "use_form"), ("run_real",), ("time", 32), ("form_done", "submitted"),
      ("run_real",), ("time", 33), ("run_real",)],
     ("form_done",)),
    ("stale more_info task, then a new pause whose ID reply tempfails", ["pt-people"],
     [("run_real",), ("reply", 0, "more_info"), ("run_real",),
      ("more_info_done", 0, "answered_by_human"), ("run_real",), ("time", 2), ("mailbox_down", 0),
      ("reply", 0, "id_request"), ("run_real",), ("time", 1), ("run_real",), ("time", 1),
      ("run_real",)],
     ("more_info_done", "mailbox_down")),
    ("tasks letter on a closed case", ["pt-people"],
     [("run_real",), ("reply", 0, "more_info"), ("run_real",), ("close", 0), ("tasks_letter", 0),
      ("run_real",)],
     ("close",)),
    ("more_info declined on a filed case", ["pt-people"],
     _ESCALATE + [("reply", 0, "more_info"), ("run_real",), ("complaint_filed", 0),
                  ("more_info_done", 0, "declined"), ("run_real",)],
     ("complaint_filed", "more_info_done")),
    ("form submitted on a filed case", ["pt-people"],
     _ESCALATE + [("reply", 0, "use_form"), ("run_real",), ("complaint_filed", 0),
                  ("form_done", "submitted"), ("run_real",)],
     ("complaint_filed",)),  # FIX69: a form on a filed case is refused, so form_done does not apply
    ("form not possible on a filed case", ["pt-people"],
     _ESCALATE + [("reply", 0, "use_form"), ("run_real",), ("complaint_filed", 0),
                  ("form_done", "not_possible"), ("run_real",)],
     ("complaint_filed", "form_done")),
    ("hard bounce on a filed case", ["pt-people"],
     _ESCALATE + [("complaint_filed", 0), ("reply", 0, "bounce"), ("run_real",)],
     ("complaint_filed", "reply")),
    ("unknown send confirmed on a filed case", ["pt-people"],
     _ESCALATE[:-1] + [("mailbox_down", 0), ("run_real",), ("send_unknown", 0), ("complaint_filed", 0),
                       ("unknown_confirm", 0, "was_sent"), ("run_real",)],
     ("send_unknown", "complaint_filed", "unknown_confirm")),
    ("second complaint pack on a filed case after a refused reply", ["pt-people"],
     _ESCALATE + [("complaint_filed", 0), ("reply", 0, "refused"), ("run_real",), ("time", 35),
                  ("run_real",)],
     ("complaint_filed", "reply")),
    ("a refusal during an ID pause", ["pt-people"],
     [("run_real",), ("reply", 0, "id_request"), ("run_real",), ("reply", 0, "refused"),
      ("run_real",), ("time", 33), ("run_real",)],
     ("reply",)),
    ("data in answer to the erasure request", ["es-lists", "fr-mkt", "uk-search"],
     [("run_real",), ("reply", 1, "data_provided"), ("run_real",), ("reply_erasure", 1, "data_provided"),
      ("run_real",)],
     ("reply", "reply_erasure")),  # seed 5089: the case was left with no deadline and no task (I5)
]

#: Known findings (FIX78): ``(invariant, name, brokers, events)``.  Each sequence must make its invariant
#: fire against the product as it stands; the report prints which ones do.  The last step of the round
#: flips the matching tests in ``test_wp27_model_harness.py`` (they carry ``FLIP-IN-FIX77``).
KNOWN_FINDINGS = [
    ("I1", "a real send after data_provided on a filed case", ["pt-people"],
     [("run_real",), ("reply", 0, "refused"), ("run_real",), ("review", 0, "refused"), ("run_real",),
      ("complaint_filed", 0), ("reply", 0, "data_provided"), ("run_real",)]),
    ("I1", "a real send after data_provided on closed_no_data", ["pt-people"],
     [("run_real",), ("reply", 0, "no_data"), ("run_real",), ("reply", 0, "data_provided"),
      ("run_real",)]),
    ("I1", "a real send after data_provided on closed_claimed_erased", ["pt-people"],
     [("run_real",), ("reply", 0, "claimed_erased"), ("run_real",), ("review", 0, "erasure_confirmed"),
      ("run_real",), ("reply", 0, "data_provided"), ("run_real",)]),
    ("I2", "reminder sent, then the extension notice reviewed, then the silence letter", ["pt-people"],
     [("run_real",), ("reply", 0, "extension"), ("run_real",), ("time", 33), ("run_real",), ("time", 1),
      ("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 12), ("run_real",),
      ("time", 8), ("run_real",)]),
    ("I4", "refusal on 03-20, pack built on 04-20 after the review", ["pt-people"],
     [("run_real",), ("time", 19), ("reply", 0, "refused"), ("run_real",), ("time", 31),
      ("review", 0, "refused"), ("run_real",)]),
    ("I9", "a late refusal of the access request read as the answer to the erasure request",
     ["pt-people"],
     [("run_real",), ("time", 34), ("run_real",), ("time", 20), ("run_real",), ("time", 8),
      ("reply", 0, "refused"), ("run_real",), ("review", 0, "refused"), ("run_real",),
      ("time", 28), ("run_real",), ("time", 5), ("run_real",)]),
]


# ---------------------------------------------------------------------------
# Generating a sequence
# ---------------------------------------------------------------------------


def generate(seed: int, max_steps: int = DEFAULT_MAX_STEPS) -> dict:
    """One random sequence: ``{"seed", "brokers", "events"}``; every choice is stored in the event."""
    rng = random.Random(seed)
    chosen = rng.sample(sorted(BROKERS), rng.randint(1, 3))
    kinds = [name for name, weight in EVENT_WEIGHTS for _ in range(weight)]
    events: list[tuple] = [("run_real",)]
    target = rng.randint(max(2, max_steps // 2), max_steps)
    while len(events) < target:
        kind = rng.choice(kinds)
        if kind == "time":
            # the scheduler runs after a day passes: a time step is usually followed by a run
            events.append(("time", rng.choice((1, 1, 2, 3, 5, 8, 13, 21, 28, 30, 31, 33, 35, 40))))
            if rng.random() < 0.75:
                events.append(("run_real",) if rng.random() < 0.85 else ("run_dry",))
        elif kind == "reply":
            events.append(("reply", rng.randrange(3), rng.choice(sorted(REPLY_FIXTURE))))
            if rng.random() < 0.6:
                events.append(("run_real",))
        elif kind == "review":
            events.append(("review", rng.randrange(3), rng.choice(REVIEW_OUTCOMES)))
        elif kind == "scope":
            events.append(("scope", rng.randrange(3), rng.choice((0, 1))))
        elif kind == "form_done":
            events.append(("form_done", rng.choice(("submitted", "submitted", "not_possible"))))
        elif kind == "reply_erasure":
            events.append((kind, rng.randrange(3), rng.choice(sorted(REPLY_FIXTURE))))
            if rng.random() < 0.6:
                events.append(("run_real",))
        elif kind == "more_info_done":
            events.append((kind, rng.randrange(3), rng.choice(("answered_by_human", "declined"))))
        elif kind == "unknown_confirm":
            events.append((kind, rng.randrange(3), rng.choice(("was_sent", "not_sent"))))
        elif kind in _INDEX_ONLY:
            events.append((kind, rng.randrange(3)))
        else:
            events.append((kind,))
    return {"seed": seed, "brokers": chosen, "events": events}


# ---------------------------------------------------------------------------
# The template home and the per-sequence home
# ---------------------------------------------------------------------------


def _import(conn, records) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "extra.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        brokers.import_seed(conn, path=path)


def build_template(root: Path, port: int) -> Path:
    """One home with brokers, a subject, consent and a sample review; copied per sequence."""
    import tomllib

    home = root / "template"
    os.environ["BR_HOME"] = str(home)
    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main(["init", "--json"])
    if code != 0:
        raise RuntimeError(f"init exited {code}")
    helpers.enable_test_mode(home)
    conn = db.connect()
    try:
        db.migrate(conn)
        for table in ("list_health_events", "broker_sources", "broker_contacts", "brokers"):
            conn.execute(f"DELETE FROM {table}")
        brokers.import_seed(conn, path=FIXTURES / "brokers.fixture.jsonl")
        base = next(json.loads(line) for line in
                    (FIXTURES / "brokers.fixture.jsonl").read_text(encoding="utf-8").splitlines()
                    if json.loads(line)["id"] == "d-uk-search-example")
        extra = dict(base, id=BROKERS["tempfail"], domains=[BROKER_DOMAIN["tempfail"]],
                     contacts=[dict(base["contacts"][0], value="privacy-tempfail@tempfail-co.example")])
        _import(conn, [extra])
        subjects.add(conn, "me", "Pessoa Exemplo", "PT", ["person@example.org"])
        current = tomllib.loads(config.DEFAULTS_PATH.read_text(encoding="utf-8"))
        mail = dict(current["mail"])
        mail["trusted_authserv_id"] = "mx.example.org"
        routine_cfg = dict(current["routine"])
        routine_cfg["inbound"] = "maildrop"
        scope = dict(current["scope"])
        scope["international"] = True
        (home / paths.CONFIG_NAME).write_bytes(helpers._render_toml(
            {"mail": mail, "routine": routine_cfg, "scope": scope}).encode("utf-8"))
        helpers.make_send_ready(conn, home, port, lock=False)
        scheduler.install_token(conn, "model-scheduler-token")
        conn.commit()
    finally:
        conn.close()
    return home


# ---------------------------------------------------------------------------
# Running a sequence
# ---------------------------------------------------------------------------


class Violation(Exception):
    """One invariant failed: which, at which step, and what was seen."""

    def __init__(self, invariant: str, step: int, detail: str):
        super().__init__(f"{invariant} at step {step}: {detail}")
        self.invariant, self.step, self.detail = invariant, step, detail


def _line_outcome(line: str, words: dict) -> str:
    """Which deadline outcome a sentence of the complaint text states (most specific first)."""
    for key in ("answered_late", "missed", "met", "extended", "open", "cancelled"):
        if words[key].split("{")[0] in line:
            return key
    return "?"


_SUBJECT_REF = re.compile(rb"\[(BR-[A-Z2-7]{8})-[0-9]{2}\]")


def _case_ref_of(raw: bytes) -> str:
    """The case ref of a letter: its Subject carries the REQUEST ref ``[BR-XXXXXXXX-NN]``.

    Until FIX78 this looked for ``[BR-XXXXXXXX]`` and never matched, so I1 could not fire.
    """
    match = _SUBJECT_REF.search(raw)
    return match.group(1).decode() if match else ""


def _local_day(value):
    return routine._local_date(value)


class Runner:
    """Runs one sequence in a fresh copy of the template and checks the invariants."""

    def __init__(self, template: Path, server: FakeSMTP, work: Path):
        self.template, self.server, self.work = template, server, work
        self.counter = 0

    # -- environment ---------------------------------------------------------
    def _deep(self, step: int) -> bool:
        """True on the steps that run the expensive invariants (I4 text vs CSV, I7 dry-run purity)."""
        return self.every <= 1 or (step + 1) % self.every == 0 or step >= self.last

    def _enter(self, seq: dict, every: int = 1):
        self.counter += 1
        self.every, self.last = every, len(seq["events"]) - 1
        self.home = self.work / f"home{self.counter}"
        shutil.copytree(self.template, self.home)
        self.saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["BR_HOME"] = str(self.home)
        os.environ["BR_SCHEDULER_TOKEN_FILE"] = str(scheduler.token_path())
        os.environ["BR_TEST_MODE"] = "1"
        os.environ["BR_SMTP_PASSWORD"] = helpers.TEST_SMTP_PASSWORD
        self.day = START_DAY
        os.environ["BR_TODAY"] = self.day.isoformat()
        self.slugs = list(seq["brokers"])
        self.fake_mark = len(self.server.messages)
        self.mail_n = 0
        self.closed_seen: dict[str, str] = {}
        self.packs_seen: set[str] = set()
        self.skipped = 0
        self.applied: dict[str, int] = {}
        self.paused_prev: dict = {}
        self._now_kind = ""
        conn = db.connect()
        try:
            wanted = [BROKERS[s] for s in self.slugs]
            marks = ", ".join("?" for _ in wanted)
            conn.execute(f"UPDATE brokers SET enabled = 0 WHERE id NOT IN ({marks})", wanted)
            conn.commit()
        finally:
            conn.close()

    def _leave(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)

    # -- reads ---------------------------------------------------------------
    def _conn(self):
        return db.connect()

    def _cases(self, conn) -> list:
        return conn.execute("SELECT * FROM cases ORDER BY id").fetchall()

    def _case_at(self, conn, index: int):
        cases = self._cases(conn)
        return cases[index % len(cases)] if cases else None

    def _stages(self, conn) -> dict:
        return {str(c["ref"]): str(c["stage"]) for c in self._cases(conn)}

    def _sent_ids(self, conn) -> set:
        return {int(r[0]) for r in conn.execute("SELECT id FROM requests WHERE sent_at IS NOT NULL")}

    def _smtp_case_refs(self, start: int) -> list[str]:
        return [_case_ref_of(message["data_bytes"]) for message in self.server.messages[start:]]

    def _outbox(self) -> set:
        folder = self.home / "outbox"
        return {p.name for p in folder.rglob("*") if p.is_file()} if folder.is_dir() else set()

    # -- the events ----------------------------------------------------------
    def apply(self, event: tuple, step: int) -> None:
        kind = event[0]
        before = self.skipped
        self._now_kind = kind
        self._apply(event, step)
        if self.skipped == before:
            self.applied[kind] = self.applied.get(kind, 0) + 1

    def _apply(self, event: tuple, step: int) -> None:
        kind = event[0]
        if kind == "run_real":
            self._run(True, step)
        elif kind == "run_dry":
            self._run(False, step)
        elif kind == "time":
            self.day += _dt.timedelta(days=int(event[1]))
            os.environ["BR_TODAY"] = self.day.isoformat()
        elif kind == "reply":
            self._reply(event[1], event[2])
        elif kind == "reply_erasure":
            self._reply(event[1], event[2], "erasure_objection")
        elif kind == "more_info_done":
            self._task_outcome("more_info", event[1], event[2])
        elif kind == "unknown_confirm":
            self._task_outcome("unknown_outcome", event[1], event[2])
        elif kind == "tasks_letter":
            self._tasks_letter(event[1])
        elif kind == "send_unknown":
            self._send_unknown(event[1])
        elif kind == "mailbox_down":
            self._mailbox_down(event[1])
        elif kind == "review":
            self._review(event[1], event[2])
        elif kind == "scope":
            self._scope(event[1], event[2])
        elif kind == "form_done":
            self._form_done(event[1])
        else:
            self._human(kind, event[1] if len(event) > 1 else 0)

    def _refused(self, exc) -> None:
        """The product refused an event that does not fit the state; that is not a finding."""
        self.skipped += 1

    def _reply(self, index: int, cls: str, request_kind: str = "access") -> None:
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            if case is None:
                return self._refused(None)
            # Only a letter that really left can be answered.  Until FIX77 this also took the row of a
            # letter the mailbox refused (state failed, tempfail 451), so the model injected a reply to
            # a request the broker never received and then flagged the case it could not follow up (I5).
            out = conn.execute(
                "SELECT m.message_id_hdr FROM messages m JOIN requests r ON r.id = m.request_id "
                "WHERE m.direction = 'out' AND m.dry_run = 0 AND r.case_id = ? AND r.kind = ? "
                "AND r.sent_at IS NOT NULL AND r.state = 'sent' "
                "ORDER BY m.id LIMIT 1", (case["id"], request_kind)).fetchone()
            domain = json.loads(conn.execute("SELECT domains_json FROM brokers WHERE id = ?",
                                             (case["broker_id"],)).fetchone()[0])[0]
        finally:
            conn.close()
        if out is None:
            return self._refused(None)
        name, own = REPLY_FIXTURE[cls]
        raw = (REPLIES / f"{name}.eml").read_bytes().replace(own.encode(), domain.encode())
        if cls in REPLY_BODY:
            raw = raw.replace(REPLY_BODY[cls][0].encode(), REPLY_BODY[cls][1].encode())
        self.mail_n += 1
        raw = raw.replace(b"<fx-", f"<m{self.mail_n}-fx-".encode(), 1)
        raw = helpers.link_fixture(raw, out[0], str(case["ref"]))
        drop = self.home / "inbox-drop"
        drop.mkdir(parents=True, exist_ok=True)
        (drop / f"{self.mail_n:04d}-{cls}.eml").write_bytes(raw)

    def _review(self, pick: int, outcome: str) -> None:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT id FROM human_tasks WHERE kind = 'review_reply' "
                                "AND status = 'open' ORDER BY id").fetchall()
            if not rows:
                return self._refused(None)
            try:
                tasks.done(conn, int(rows[pick % len(rows)][0]), outcome=outcome)
            except BrError as exc:
                self._refused(exc)
        finally:
            conn.close()

    def _task_outcome(self, kind: str, pick: int, outcome: str) -> None:
        """``tasks done`` on an open task of *kind* (I10 watches what it resumes, in check_state)."""
        conn = self._conn()
        try:
            rows = conn.execute("SELECT * FROM human_tasks WHERE kind = ? AND status = 'open' "
                                "ORDER BY id", (kind,)).fetchall()
            if not rows:
                return self._refused(None)
            task = rows[pick % len(rows)]
            try:
                tasks.done(conn, int(task["id"]), outcome=outcome, today=self.day)
            except BrError as exc:
                self._refused(exc)
        finally:
            conn.close()

    def _paused(self, conn) -> dict:
        """Open response deadlines that are paused: ``id -> day the pause began``."""
        return {int(r["id"]): _local_day(r["paused_from"]) for r in conn.execute(
            "SELECT id, paused_from FROM deadlines WHERE status = 'open' "
            "AND paused_from IS NOT NULL AND kind IN ('statutory_response', 'extended_response')")}

    def _check_i10(self, conn, step: int) -> None:
        now = self._paused(conn)
        resumed = {}
        for did, since in self.paused_prev.items():
            row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (did,)).fetchone()
            if did in now or row is None or row["status"] != "open":
                continue
            ref = conn.execute("SELECT ref FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
            sent = ref is not None and conn.execute(
                "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND parent_ref = ? "
                "AND state = 'sent'", (row["case_id"], ref[0])).fetchone() is not None
            resumed[did] = {"since": since, "id_reply_sent": sent, "task_days": [
                _local_day(t[0]) for t in conn.execute(
                    "SELECT created_at FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
                    "AND status = 'done'", (row["case_id"],))]}
        self.paused_prev = now
        bad = check_i10(resumed)
        if bad:
            raise Violation("I10", step, f"deadline(s) {bad} resumed by a more_info task that "
                            "is older than their pause")

    def _tasks_letter(self, index: int) -> None:
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            row = None if case is None else conn.execute(
                "SELECT id FROM human_tasks WHERE case_id = ? AND status = 'open' ORDER BY id LIMIT 1",
                (case["id"],)).fetchone()
            if row is None:
                return self._refused(None)
            try:
                tasks.letter(conn, int(row[0]), "objection_dm")
            except BrError as exc:
                self._refused(exc)
        finally:
            conn.close()

    def _send_unknown(self, index: int) -> None:
        """What an interrupted run leaves: a waiting or failed letter turned send_unknown, with its task."""
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            row = None if case is None else conn.execute(
                "SELECT * FROM requests WHERE case_id = ? AND state IN ('planned', 'drafted', 'failed') "
                "ORDER BY id LIMIT 1", (case["id"],)).fetchone()
            if row is None:
                return self._refused(None)
            now = util.utcnow_iso()
            conn.execute("UPDATE requests SET state = 'send_unknown', state_reason = 'interrupted run', "
                         "updated_at = ? WHERE id = ?", (now, row["id"]))
            tasks.open_task(conn, "unknown_outcome", case_id=int(case["id"]),
                            broker_id=str(case["broker_id"]), key=str(row["ref"]),
                            payload={"request_ref": row["ref"], "claim_time": now,
                                     "reason": "interrupted run"})
            conn.commit()
        finally:
            conn.close()

    def _mailbox_down(self, index: int) -> None:
        """The broker's mailbox now answers 451 (a tempfail): what a later letter to it meets."""
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            if case is None:
                return self._refused(None)
            conn.execute("UPDATE broker_contacts SET value = ? WHERE broker_id = ? AND kind IN ('privacy_email', 'dpo_email')",
                         ("privacy-tempfail@" + BROKER_DOMAIN["tempfail"], case["broker_id"]))
            conn.commit()
        finally:
            conn.close()

    def _scope(self, index: int, on: int) -> None:
        conn = self._conn()
        try:
            slug = self.slugs[index % len(self.slugs)]
            conn.execute("UPDATE brokers SET enabled = ? WHERE id = ?", (int(on), BROKERS[slug]))
            conn.commit()
        finally:
            conn.close()

    def _form_done(self, outcome: str) -> None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT id FROM human_tasks WHERE kind = 'web_form' AND status = 'open' "
                               "ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return self._refused(None)
            try:
                tasks.done(conn, int(row[0]), outcome=outcome, today=self.day)
            except BrError as exc:
                self._refused(exc)
        finally:
            conn.close()

    def _human(self, kind: str, index: int) -> None:
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            if case is None:
                return self._refused(None)
            ref = str(case["ref"])
            args = SimpleNamespace(ref=ref, reason="model", json=True, authority_ref="MODEL-1")
            if kind == "complaint_filed":
                row = conn.execute("SELECT pack_dir FROM complaints WHERE case_id = ? AND status = 'ready' "
                                   "ORDER BY id LIMIT 1", (case["id"],)).fetchone()
                if row is None:
                    return self._refused(None)
                args.ref = Path(row[0]).name
        finally:
            conn.close()
        command = {"close": followup.cmd_cases_close, "cancel_pending": followup.cmd_cases_cancel_pending,
                   "resume": followup.cmd_cases_resume,
                   "complaint_filed": complaints.cmd_mark_filed}[kind]
        try:
            with helpers.human_gate_passes(), contextlib.redirect_stdout(io.StringIO()):
                command(args)
        except BrError as exc:
            self._refused(exc)

    # -- a run ---------------------------------------------------------------
    def _run(self, real: bool, step: int) -> None:
        conn = self._conn()
        try:
            before_stages = self._stages(conn)
            before_sent = self._sent_ids(conn)
        finally:
            conn.close()
        closed_before = {ref for ref, stage in before_stages.items() if is_closed(stage)}
        mark = len(self.server.messages)
        outbox_before = self._outbox()
        snap_before = self._snapshot() if not real and self._deep(step) else None
        routine._execute(send=real, offline=True)
        conn = self._conn()
        try:
            if real:
                refs = self._smtp_case_refs(mark)
                closed_now = {ref for ref, stage in self._stages(conn).items() if is_closed(stage)}
                bad = check_i1(closed_before | closed_now, refs)
                if bad:
                    raise Violation("I1", step, f"letter sent on closed case {bad}")
                self._check_silence_letters(conn, before_sent, step)
            else:
                refs = []
                for name in sorted(self._outbox() - outbox_before):
                    raw = next((p.read_bytes() for p in (self.home / "outbox").rglob(name)), b"")
                    refs.append(_case_ref_of(raw))
                bad = check_i1(closed_before, refs)
                if bad:
                    raise Violation("I1", step, f"dry-published on closed case {bad}")
                if snap_before is not None:
                    after = self._snapshot()
                    changed = sorted(k for k in set(snap_before) | set(after)
                                     if snap_before.get(k) != after.get(k))
                    if changed:
                        raise Violation("I7", step, "a dry run changed " + ", ".join(changed[:8]))
        finally:
            conn.close()

    def _snapshot(self) -> dict:
        """Every row of every table and every file, except the documented dry outputs (I7)."""
        out: dict[str, str] = {}
        conn = self._conn()
        try:
            names = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name")]
            for name in names:
                digest = hashlib.sha256()
                for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
                    digest.update(repr(tuple(row)).encode("utf-8"))
                out["table:" + name] = digest.hexdigest()
        finally:
            conn.close()
        for path in sorted(self.home.rglob("*")):
            rel = path.relative_to(self.home).as_posix()
            if (not path.is_file() or rel.startswith(("outbox/", "reports/"))
                    or rel.endswith((".db", "-wal", "-shm"))):
                continue
            out["file:" + rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return out

    def _check_silence_letters(self, conn, before_sent: set, step: int) -> None:
        letters = []
        for req in conn.execute("SELECT * FROM requests WHERE sent_at IS NOT NULL AND kind IN "
                                "('reminder', 'erasure_objection') ORDER BY id").fetchall():
            if int(req["id"]) in before_sent:
                continue
            parent = conn.execute("SELECT * FROM requests WHERE ref = ?", (req["parent_ref"],)).fetchone()
            if parent is None:
                continue
            if req["kind"] == "erasure_objection":
                silent = any(
                    json.loads(i["detail_json"] or "{}").get("request_ref") == req["parent_ref"]
                    for i in conn.execute("SELECT detail_json FROM incidents WHERE kind = 'silence' "
                                          "AND case_id = ?", (req["case_id"],)))
                if not silent:
                    continue
            rows = conn.execute(
                "SELECT due_date, status, paused_from FROM deadlines WHERE request_id = ? "
                "AND kind IN ('statutory_response', 'extended_response') AND status != 'cancelled'",
                (parent["id"],)).fetchall()
            dues = [d for d in (_local_day(r["due_date"]) for r in rows) if d is not None]
            letters.append({
                "ref": str(req["ref"]), "sent_on": _local_day(req["sent_at"]) or self.day,
                "valid_due": max(dues) if dues else None,
                "paused": any(r["status"] == "open" and r["paused_from"] for r in rows)})
        bad = check_i2(letters)
        if bad:
            raise Violation("I2", step, f"silence letter before the valid date plus grace: {bad}")

    # -- after every step ----------------------------------------------------
    def check_state(self, step: int) -> None:
        conn = self._conn()
        try:
            now = self._stages(conn)
            bad = check_i3(self.closed_seen, now)
            if bad:
                raise Violation("I3", step, f"closed case changed: {bad} "
                                f"{[(self.closed_seen[r], now[r]) for r in bad]}")
            for ref, value in now.items():
                if is_closed(value) and ref not in self.closed_seen:
                    self.closed_seen[ref] = value
            bad = check_i6([(r["ref"], r["parent_ref"], r["state"]) for r in conn.execute(
                "SELECT c.ref AS ref, r.parent_ref, r.state FROM requests r "
                "JOIN cases c ON c.id = r.case_id WHERE r.kind = 'reminder'")])
            if bad:
                raise Violation("I6", step, f"more than one reminder for {bad}")
            self._check_i10(conn, step)
            self._check_i5(conn, step)
            if self._deep(step):
                self._check_i4(conn, step)
        finally:
            conn.close()

    def _check_i5(self, conn, step: int) -> None:
        held = set()
        for marker in conn.execute("SELECT key FROM meta WHERE key LIKE ?",
                                   (followup._HELD_REMINDER_PREFIX + "%",)):
            tail = str(marker["key"])[len(followup._HELD_REMINDER_PREFIX):]
            row = conn.execute("SELECT case_id FROM deadlines WHERE id = ?",
                               (int(tail) if tail.isdigit() else -1,)).fetchone()
            if row is not None:
                held.add(int(row[0]))
        cases = []
        for case in self._cases(conn):
            cid = int(case["id"])
            cases.append({
                "ref": case["ref"], "stage": case["stage"], "paused": case["paused_at"] is not None,
                # an open deadline follows a case up unless its outcome says it is already answered
                # (the rule H023 applies since FIX71)
                "open_deadline": any(
                    followup.deadline_outcome(conn, d, self.day)[0] not in ("met", "answered_late")
                    for d in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND status = 'open'",
                                          (cid,)).fetchall()),
                # a tempfail awaits its retry; a classified, reviewed reply no run has applied yet is
                # applied by the next run (FIX77)
                "pending": bool(conn.execute(
                    "SELECT 1 FROM requests WHERE case_id = ? AND (state IN (?, ?, ?, ?) OR "
                    "(state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3))",
                    (cid, *PENDING)).fetchone()) or bool(conn.execute(
                    "SELECT 1 FROM messages WHERE case_id = ? AND direction = 'in' AND "
                    "classification IS NOT NULL AND needs_review = 0 AND handled_at IS NULL",
                    (cid,)).fetchone()),
                "open_task": bool(conn.execute(
                    "SELECT 1 FROM human_tasks WHERE case_id = ? AND status = 'open'", (cid,)).fetchone()),
                "held": cid in held})
        findings = health.check(conn, config.load_config())
        h023 = 0
        for finding in findings:
            if finding["code"] == "H023":
                match = re.match(r"(\d+)", str(finding["message"]))
                h023 = int(match.group(1)) if match else 1
        bad = check_i5(cases, h023)
        if bad:
            raise Violation("I5", step, "; ".join(bad))

    def _check_i4(self, conn, step: int) -> None:
        root = self.home / "complaints"
        if not root.is_dir():
            return
        for pack in sorted(p for p in root.iterdir() if p.is_dir()):
            if pack.name in self.packs_seen:
                continue
            self.packs_seen.add(pack.name)
            bad = self._pack_problems(conn, pack)
            if bad:
                raise Violation(bad[0][0], step, f"{pack.name}: {bad[0][1]}")

    def _pack_problems(self, conn, pack: Path) -> list[tuple[str, str]]:
        """``(invariant, text)`` pairs: I9 for a sentence that names no request or marks a deadline
        met without a reply to its request; I4 when text and timeline disagree or contradict a reply."""
        text = (pack / "complaint.txt").read_text(encoding="utf-8")
        rows = list(csv.reader(io.StringIO((pack / "timeline.csv").read_text(encoding="utf-8"))))[1:]
        problems: list[tuple[str, str]] = []
        sentences = []
        for date, direction, kind, ref, _cls, detail in rows:
            if direction != "deadline" or kind not in RESPONSE_KINDS:
                continue
            outcome = detail.rsplit("; ", 1)[-1]
            line = lang = None
            for lang in ("en", "pt"):
                label = complaints._DEADLINE_LABEL[lang].get(kind, kind)
                shown = drafting.format_date(_dt.date.fromisoformat(date), lang)
                line = next((ln for ln in text.splitlines()
                             if f"{ref} ({label})" in ln and shown in ln), None)
                if line is not None:
                    break
            if line is None:
                if outcome != "paused":  # a paused deadline has its own sentence
                    sentences.append({"ref": ref, "named": False, "said": None,
                                      "reply_for_request": False})
                continue
            said = _line_outcome(line, complaints._FACT[lang])
            if said != outcome:
                problems.append(("I4", f"timeline says {outcome} for {ref} due {date}, "
                                 f"the text says {said}: {line}"))
            request = conn.execute("SELECT id FROM requests WHERE ref = ?", (ref,)).fetchone()
            reply_in_time = request is not None and any(
                (_local_day(m["received_at"]) or _dt.date.max) <= _dt.date.fromisoformat(date)
                for m in conn.execute(
                    "SELECT received_at FROM messages WHERE direction = 'in' AND request_id = ? "
                    "AND needs_review = 0 AND classification IN (?, ?, ?, ?)",
                    (request["id"], *SUBSTANTIVE)))
            sentences.append({"ref": ref, "named": True, "said": said,
                              "reply_for_request": reply_in_time})
            if said in ("missed", "answered_late") and reply_in_time:
                problems.append(("I4", f"text says no substantive reply for {ref} due {date}, but a "
                                 f"reviewed substantive reply arrived in time: {line}"))
        return [("I9", text) for text in check_i9(sentences)] + problems

    # -- a whole sequence ----------------------------------------------------
    def execute(self, seq: dict, every: int = 1) -> Violation | None:
        """Run *seq*; the expensive invariants (I4, I7) run every *every* steps and at the end."""
        self._enter(seq, every)
        try:
            for step, event in enumerate(seq["events"]):
                try:
                    self.apply(event, step)
                    self.check_state(step)
                except Violation as found:
                    return found
        finally:
            self._leave()
        return None


# ---------------------------------------------------------------------------
# Shrinking, running many seeds, the command line
# ---------------------------------------------------------------------------


def shrink(runner: Runner, seq: dict, invariant: str, step: int) -> dict:
    """Shorten *seq* while the same invariant still fails: cut the tail after the failing
    step, then drop halves, quarters, ... down to single events (one at a time at the end)."""
    best = dict(seq, events=list(seq["events"][:step + 1]))
    size = max(1, len(best["events"]) // 2)
    while True:
        index, removed = 0, False
        while index < len(best["events"]):
            trial = dict(best, events=best["events"][:index] + best["events"][index + size:])
            found = runner.execute(trial, EXPENSIVE_EVERY) if trial["events"] else None
            if found is not None and found.invariant == invariant:
                best, removed = trial, True
            else:
                index += size
        if size == 1 and not removed:
            return best
        if size > 1:
            size //= 2


def _cached_template_pairs():
    """``drafting._template_pairs`` read once: the template files never change during a run, and
    hashing them on every send gate and health check was a third of the time (FIX78 profile)."""
    original, cache = drafting._template_pairs, []

    def cached():
        if not cache:
            cache.append(original())
        return [list(pair) for pair in cache[0]]
    return cached


def _unsynced_connect():
    """``db.connect`` with ``synchronous=OFF``: the model test throws every home away, so waiting for
    the disk on each commit (the main cost on Windows) buys nothing."""
    original = db.connect

    def connect(path=None):
        conn = original(path)
        conn.execute("PRAGMA synchronous=OFF")
        return conn
    return original, connect


def run(seeds: int, base_seed: int = 1, max_steps: int = DEFAULT_MAX_STEPS, *, shrink_found=True,
        fixed=True, known=False, progress=None) -> dict:
    """Run the fixed sequences, then *seeds* random ones from *base_seed*; return the summary.

    ``unreached`` lists the fixed sequences whose key events the product refused (did not fit the
    state), so a scenario that no longer reproduces shows up instead of passing silently.
    With *known*, ``known_findings`` lists the sequences of ``KNOWN_FINDINGS`` and whether their
    invariant fired.
    *progress*, if given, is called with one line per ``PROGRESS_EVERY`` random sequences.
    """
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    violations: list[dict] = []
    counts: dict[str, int] = {}
    unreached: list[str] = []
    found_known: list[dict] = []
    steps = skipped = 0
    fixed_run = 0
    started = time.monotonic()
    original_pairs = drafting._template_pairs
    drafting._template_pairs = _cached_template_pairs()
    original_connect, db.connect = _unsynced_connect()
    static = check_i8() if fixed else []
    if static:
        counts["I8"] = len(static)
        violations.append({"seed": None, "invariant": "I8", "step": 0, "brokers": [], "events": [],
                           "detail": "cases.stage written outside followup._set_case at "
                                     + ", ".join(static)})
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, FakeSMTP() as server:
            template = build_template(Path(tmp), server.port)
            runner = Runner(template, server, Path(tmp))
            for name, slugs, events, must in (FIXED_SEQUENCES if fixed else ()):
                seq = {"seed": name, "brokers": slugs, "events": list(events)}
                found = runner.execute(seq)
                fixed_run += 1
                steps += len(events)
                if [kind for kind in must if not runner.applied.get(kind)]:
                    unreached.append(name)
                if found is not None:
                    counts[found.invariant] = counts.get(found.invariant, 0) + 1
                    violations.append({"seed": name, "invariant": found.invariant, "step": found.step,
                                       "detail": found.detail, "brokers": slugs, "events": list(events)})
            for invariant, name, slugs, events in (KNOWN_FINDINGS if known else ()):
                found = runner.execute({"seed": name, "brokers": slugs, "events": list(events)})
                found_known.append({"invariant": invariant, "name": name, "step": None if found is None else found.step,
                              "fires": found is not None and found.invariant == invariant,
                              "detail": "" if found is None else f"{found.invariant}: {found.detail}"})
            for done, seed in enumerate(range(base_seed, base_seed + seeds), 1):
                seq = generate(seed, max_steps)
                found = runner.execute(seq, EXPENSIVE_EVERY)
                steps += len(seq["events"])
                skipped += runner.skipped
                if progress and (done % PROGRESS_EVERY == 0 or done == seeds):
                    progress(f"  {done}/{seeds} sequences, {steps} steps, "
                             f"{sum(counts.values())} violations, {time.monotonic() - started:.0f}s")
                if found is None:
                    continue
                counts[found.invariant] = counts.get(found.invariant, 0) + 1
                first = counts[found.invariant] == 1  # shrink the first of each invariant only
                small = shrink(runner, seq, found.invariant, found.step) if shrink_found and first else seq
                again = (runner.execute(small, EXPENSIVE_EVERY) if small is not seq else None) or found
                violations.append({"seed": seed, "invariant": found.invariant, "step": again.step,
                                   "detail": again.detail, "brokers": small["brokers"],
                                   "events": small["events"]})
    finally:
        drafting._template_pairs = original_pairs
        db.connect = original_connect
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return {"sequences": seeds, "base_seed": base_seed, "steps": steps, "skipped_events": skipped,
            "fixed_sequences": fixed_run, "unreached": unreached, "known_findings": found_known,
            "violations": violations, "by_invariant": counts}


def known_findings_line(known) -> str:
    """``known findings: I1 fires, I2 fires, I4 does not fire, I9 fires`` (an invariant fires when any of its sequences does)."""
    order = sorted({item["invariant"] for item in known}, key=lambda inv: int(inv[1:]))
    parts = []
    for inv in order:
        mine = [item for item in known if item["invariant"] == inv]
        fired = sum(1 for item in mine if item["fires"])
        parts.append(f"{inv} fires" if fired == len(mine) else
                     f"{inv} fires in {fired} of {len(mine)} sequences" if fired else f"{inv} does not fire")
    return "known findings: " + ", ".join(parts)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Model test: random deadline and closing sequences.")
    parser.add_argument("--seeds", type=int, default=200)
    parser.add_argument("--base-seed", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument("--report", action="store_true",
                        help="print the summary and always exit 0 (a measuring tool for now)")
    parser.add_argument("--profile", action="store_true",
                        help="also print where the time goes (cProfile, top 20 by own time)")
    args = parser.parse_args(argv)

    def progress(line: str) -> None:
        print(line, flush=True)

    if args.profile:
        import cProfile
        import pstats
        profiler = cProfile.Profile()
        summary = profiler.runcall(run, args.seeds, args.base_seed, args.max_steps, known=True,
                                   progress=progress)
        pstats.Stats(profiler, stream=sys.stdout).sort_stats("tottime").print_stats(20)
    else:
        summary = run(args.seeds, args.base_seed, args.max_steps, known=True, progress=progress)
    print(f"model_invariants: {summary['sequences']} sequences from seed {summary['base_seed']}, "
          f"{summary['steps']} steps, {summary['skipped_events']} events skipped (did not fit the state)")
    unreached = summary.get("unreached", [])
    print(f"fixed regression sequences: {summary.get('fixed_sequences', 0)} run, "
          f"{len(unreached)} whose key events did not apply")
    for name in unreached:
        print(f"  not reached: {name}")
    known = summary.get("known_findings", [])
    if known:
        print(known_findings_line(known))
        for item in known:
            print(f"  {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
                  f"(step {item['step']}): {item['name']}")
    print("violations: " + (", ".join(f"{k} x{v}" for k, v in sorted(summary["by_invariant"].items()))
                            or "none"))
    shown: set[str] = set()
    for item in summary["violations"]:
        if item["invariant"] in shown:
            continue
        shown.add(item["invariant"])
        print(f"- first {item['invariant']}: {'sequence' if isinstance(item['seed'], str) else 'seed'} "
              f"{item['seed']}, step {item['step']}, "
              f"brokers {item['brokers']}")
        print(f"  {item['detail']}")
        print("  shortest sequence: " + json.dumps(item["events"]))
    if summary["violations"] and not args.report:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
