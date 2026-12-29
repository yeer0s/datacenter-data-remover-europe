#!/usr/bin/env python3
"""Model test: random deadline and closing sequences, invariants after every step (FIX72).

Not named ``test_*``, so ``unittest`` discovery does not run it.  It is a measuring tool:
``python tests/model_invariants.py --seeds 200 --base-seed 1 --report`` prints a summary and
exits 0; without ``--report`` it exits 1 on any violation.  Each sequence runs in a fresh
copy of one template home, against the fake SMTP server on 127.0.0.1, with ``BR_TODAY`` moved
by the sequence itself; the real ``BR_HOME`` is never touched.

The invariants (I1 to I11) live in small pure functions over plain data so a test can hand
them a violating state and see them flag it (``tests/test_wp27_model_harness.py``).

Two tiers (round 13).  The suite tier is ``tests/test_wp27_model.py`` (depth 12, fewer sequences, a
few minutes inside ``unittest discover``).  The long tier is this command, with progress output::

    python tests/model_invariants.py --seeds 3000 --base-seed N

Every sequence ends with a time drain (``DRAIN``) and then I11: each open case must have an outcome.
A run also fails (``R1``) when an event kind is refused every time it is tried.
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
    brokers, classify, cli, complaints, config, db, drafting, followup, heal, health, paths, routine, safety, scheduler,
    subjects, tasks, util,
)
from brokerrights.errors import PAUSED, BrError  # noqa: E402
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
#: Round 16b (FIX107b): a reply class that only a ``generate(round16=True)`` sequence draws (so every older sequence is the
#: same as before): the broker moved and names an address of its own domain, which the effect turns into a readdress
#: letter.  ``REPLY_EDITS`` are the byte edits that make the fixture name an address other than the one it wrote from.
REPLY_EXTRA = {"moved": ("moved_same_domain_en", "pt-people.example")}
REPLY_EDITS = {"moved": ((b"From: Privacy Team <privacy@", b"From: Privacy Team <noreply@"), (b"dpo@", b"privacy@"))}
REVIEW_OUTCOMES = ("refused", "data_provided", "no_data", "erasure_confirmed", "acknowledged",
                   "auto_reply", "id_request", "extension", "unknown", "more_info_request")

_ENV_KEYS = helpers._ENV_KEYS + ("BR_SCHEDULER_TOKEN_FILE",)

SUBSTANTIVE = ("data_provided", "no_data", "erasure_confirmed", "refused")
CLOSED_PREFIX = "closed"
PENDING = ("planned", "drafted", "sending", "send_unknown")
RESPONSE_KINDS = ("statutory_response", "extended_response")
SILENCE_KINDS = ("reminder", "erasure_objection")

#: How a generated reply is tied to its request: by In-Reply-To (``linked``), by the case ref in the
#: Subject plus the broker domain (``ref``, matched ``ref_and_domain``), or by the broker domain alone
#: (``domain``, matched ``domain_only`` and sent to review).  Round 13: three in five replies were
#: linked and the rest were not, where the model used to link every one.
LINK_MODES = ("linked", "linked", "linked", "ref", "domain")
REFUSAL_MIN_TRIES = 10  # an event kind tried fewer times says nothing about being refused every time

#: I11: the time drain after every sequence: all brokers back in scope, then 6 rounds of 35 days with a
#: real run each (210 days: past every valid date, grace and window, with room for the three stages).  R29: between the
#: time and the run, the person closes every open dead_address task of a refused letter (``dead_done``); a refusal of
#: that act is legal (the letter is stuck, T3), so the case must still have an outcome at the end (I11).
#: R44: after dead_done the person also confirms every date a pause or a web form changed (``confirm_all``: the date shown,
#: through ``tasks.done``), so a drained case waits for nobody; a date paused at that moment is asked on a later round.
DRAIN = [("enable_all",)] + [step for _ in range(6)
                             for step in (("time", 35), ("dead_done",), ("confirm_all",), ("run_real",))]

EVENT_WEIGHTS = (
    ("run_real", 6), ("run_dry", 2), ("time", 7), ("reply", 7), ("review", 3), ("close", 1),
    ("cancel_pending", 1), ("resume", 2), ("scope", 2), ("form_done", 2), ("complaint_filed", 1),
    # round 12 (FIX76): replies to the other request, task outcomes, a letter ordered by hand
    ("reply_erasure", 2), ("more_info_done", 2), ("tasks_letter", 1), ("send_unknown", 1),
    ("unknown_confirm", 1), ("mailbox_down", 1),
    # round 13 (FIX88): a reply threaded to the REMINDER, and the person releasing a held erasure letter
    ("reply_reminder", 2), ("release_erasure", 2),
)

#: Event kinds that take one case index and nothing else.
_INDEX_ONLY = ("close", "cancel_pending", "resume", "complaint_filed", "tasks_letter", "send_unknown",
                "mailbox_down", "release_erasure")

#: Human commands the model runs.  ``HUMAN_ACTS`` maps an event kind to the command it runs.
HUMAN_KINDS = ("close", "cancel_pending", "resume", "complaint_filed", "release_erasure")

#: Reach statistics (FIX88): the states a sequence can be in at the end of its events (before the time
#: drain), each tested for the share of sequences that get there.  A key state reached in under
#: ``MIN_REACH`` of the sequences is a blind spot of the generator and fails the suite tier (R3).
KEY_STATES = ("reminder_sent", "escalated", "pack_ready", "complaint_filed", "extension",
              "gate_cancellation", "erasure_held")
MIN_REACH = 0.02
REACH_MIN_SEQUENCES = 50  # a run of fewer random sequences says nothing about shares
#: Round 14 part 2 (FIX91b): the code paths of rounds 13 and 14, each tested for the share of the random
#: sequences of a round-14 run that pass through it (at any step, the time drain included).  Under
#: ``MIN_REACH`` is R3 as for ``KEY_STATES``.
KEY_PATHS = ("fix80_redate", "fix84_filed_after_close", "fix85_close_filed", "fix86_reminder_data",
             "fix87_supersede", "readdress", "extension_after_escalation")
#: How each path shows in the database after the sequence (the SQL of the reviewer's reach probe).
PATH_SQL = {
    "fix80_redate":
        "SELECT 1 FROM deadlines d JOIN requests r ON r.id = d.request_id WHERE d.kind = 'reminder_window' "
        "AND r.state = 'sent' AND julianday(d.due_date) - julianday(d.start_date) != 14",
    "fix84_filed_after_close":
        "SELECT 1 FROM receipts WHERE kind = 'human_decision' AND meta_json LIKE '%complaint_mark_filed%' "
        "AND EXISTS (SELECT 1 FROM receipts x WHERE x.kind = 'human_decision' AND x.meta_json LIKE "
        "'%cases_close%' AND x.seq < receipts.seq)",
    "fix85_close_filed":
        "SELECT 1 FROM receipts WHERE kind = 'human_decision' AND meta_json LIKE '%cases_close%' "
        "AND meta_json LIKE '%complaint_filed%'",
    "fix86_reminder_data":
        "SELECT 1 FROM messages m JOIN requests r ON r.id = m.request_id WHERE m.direction = 'in' "
        "AND r.kind = 'reminder' AND m.classification = 'data_provided' AND m.handled_at IS NOT NULL",
    "fix87_supersede":
        "SELECT 1 FROM human_tasks WHERE kind = 'complaint_filing' AND status = 'dismissed' "
        "AND task_key LIKE 'silence%'",
    "readdress": "SELECT 1 FROM requests WHERE kind = 'readdress'",
    "extension_after_escalation":
        "SELECT 1 FROM deadlines d JOIN requests r ON r.case_id = d.case_id AND r.kind = 'erasure_objection' "
        "WHERE d.kind = 'extended_response' AND d.created_at > r.created_at",
}
#: Round 16 (FIX107): the paths the round-16 findings need, judged only in a run made with ``round16=True`` (the suite
#: tier does not make the round-16 starts, so ``KEY_PATHS`` and ``PATH_SQL`` above stay as they were).
KEY_PATHS16 = ("readdress_extension", "late_substantive_reply", "readdress_after_extension")
PATH_SQL16 = {
    # FIX107b (16b-1): a readdress letter whose row is made AFTER an extension on the access request
    "readdress_after_extension":
        "SELECT 1 FROM deadlines d JOIN requests r ON r.case_id = d.case_id AND r.kind = 'readdress' "
        "WHERE d.kind = 'extended_response' AND r.created_at > d.created_at",
    "readdress_extension":
        "SELECT 1 FROM deadlines d JOIN requests r ON r.id = d.request_id WHERE d.kind = 'extended_response' "
        "AND r.kind = 'readdress'",
    "late_substantive_reply":
        "SELECT 1 FROM messages m WHERE m.direction = 'in' "
        "AND m.classification IN ('refused', 'no_data') AND EXISTS (SELECT 1 FROM requests r WHERE "
        "r.case_id = m.case_id AND r.kind = 'reminder' AND r.sent_at IS NOT NULL AND r.sent_at < m.received_at)",
}
#: Round 17 (FIX112): the paths the round-17 findings need, judged only in a run made with ``round17=True`` (so the tables
#: above, and the test that pins the keys of a round-16 run, stay as they were).
KEY_PATHS17 = ("moved_reply_early", "erasure_substantive_reply", "reply_after_window")
PATH_SQL17 = {
    # R17-1: a "moved" reply read within a week of the access letter: the readdress letter is made while the access
    # letter's own response date is still the nearer one and both are missed within the same few days
    "moved_reply_early":
        "SELECT 1 FROM requests r JOIN requests a ON a.ref = r.parent_ref AND a.case_id = r.case_id "
        "WHERE r.kind = 'readdress' AND a.kind = 'access' AND julianday(r.sent_at) - julianday(a.sent_at) <= 7",
    # R17-2: a substantive reply that answers the ERASURE letter
    "erasure_substantive_reply":
        "SELECT 1 FROM messages m WHERE m.direction = 'in' AND m.classification IN ('refused', 'no_data', "
        "'claimed_erased', 'erasure_confirmed') AND EXISTS (SELECT 1 FROM requests r WHERE r.case_id = m.case_id "
        "AND r.kind = 'erasure_objection' AND r.sent_at IS NOT NULL AND r.sent_at < m.received_at)",
    # minor 3: a substantive reply dated after the last day of a reminder window
    "reply_after_window":
        "SELECT 1 FROM messages m JOIN deadlines d ON d.case_id = m.case_id AND d.kind = 'reminder_window' "
        "WHERE m.direction = 'in' AND m.classification IN ('data_provided', 'refused', 'no_data', 'claimed_erased', "
        "'erasure_confirmed') AND date(m.received_at) > d.due_date",
}
#: Round 18 (FIX118): the paths the round-18 findings need, judged only in a run made with ``round18=True`` (the tables above
#: stay as they were).
KEY_PATHS18 = ("resubmit_after_reminder", "access_reply_in_erasure_window", "answer_read_after_window")
PATH_SQL18 = {
    # A: a form resubmission of the access request, made after its reminder had gone out
    "resubmit_after_reminder":
        "SELECT 1 FROM requests a JOIN requests r ON r.parent_ref = a.ref AND r.case_id = a.case_id "
        "WHERE a.kind = 'access' AND r.kind = 'reminder' AND r.sent_at IS NOT NULL "
        "AND a.state_reason LIKE '%resubmitted by form%'",
    # B: a reply threaded on the ACCESS letter that arrives after the ERASURE letter's reminder went out
    "access_reply_in_erasure_window":
        "SELECT 1 FROM messages m JOIN requests a ON a.id = m.request_id AND a.kind = 'access' "
        "JOIN requests e ON e.case_id = m.case_id AND e.kind = 'erasure_objection' "
        "JOIN requests r ON r.case_id = m.case_id AND r.kind = 'reminder' AND r.parent_ref = e.ref "
        "WHERE m.direction = 'in' AND m.classification IN ('data_provided', 'refused', 'no_data', 'claimed_erased', "
        "'erasure_confirmed') AND r.sent_at IS NOT NULL AND r.sent_at < m.received_at",
    # C: an answer that closes the case is read only after the reminder window's last day
    "answer_read_after_window":
        "SELECT 1 FROM messages m JOIN deadlines d ON d.case_id = m.case_id AND d.kind = 'reminder_window' "
        "WHERE m.direction = 'in' AND m.classification IN ('no_data', 'erasure_confirmed') "
        "AND m.handled_at IS NOT NULL AND date(m.handled_at) > d.due_date",
}
#: Exit codes of a routine that are not an error: 0 clean, 10 a human task is open, 50 a letter failed or is unknown.
EXPECTED_EXIT_CODES = (0, 10, 50)
#: Task kinds whose open task stays an obligation only while the thing it asks for is still open (``task_is_live``).
STALE_PRONE_TASKS = ("complaint_filing", "erasure_draft")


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


def check_i5(cases, health_silent: int, person_silenced=()) -> list[str]:
    """I5: open cases with nothing following them up, and H023 must agree.

    *cases*: dicts ``{ref, stage, paused, open_deadline, pending, open_task, held}``.
    *person_silenced*: case refs whose pending letters the person cancelled (``cases cancel-pending``).
    That silence is the person's choice, not a product fault (FIX88): the case is not reported, and
    the H023 findings it causes are not counted against the model.  R42: a case in stage ``new`` is judged too, as H023
    now judges it (its first letter lost after a redraft was silent and unnamed); the caller counts a first letter the
    scope check cancelled as ``pending`` (``routine`` plans it again once the broker is back in scope).
    """
    raw = [str(c["ref"]) for c in cases
           if not is_closed(c["stage"]) and not c["paused"]
           and not (c["open_deadline"] or c["pending"] or c["open_task"] or c["held"])]
    excused = {str(ref) for ref in person_silenced}
    silent = [ref for ref in raw if ref not in excused]
    counted = max(0, health_silent - (len(raw) - len(silent)))
    out = [f"silent case {ref}" for ref in silent]
    if silent and not counted:
        out.append("H023 silent on silent cases " + ", ".join(silent))
    if counted and not silent:
        out.append(f"H023 fires on {counted} case(s) that have follow-up")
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


def check_i11(cases, health_silent: int = 0, person_silenced=()) -> list[str]:
    """I11 (liveness): after the sequence and the time drain, every open case has an outcome.

    An outcome is a closed stage, a letter pending, an open human task, or ``escalation_ready``
    with a complaint pack.  A paused case waits for the person.  A case that only health H023
    flags is a violation: H023 is a safety net, not an outcome.

    *cases*: dicts ``{ref, stage, paused, pending, open_task, has_pack}``.  *person_silenced*: case
    refs whose letters the person cancelled (``cases cancel-pending``) or whose broker the person
    took out of scope (FIX89): that silence is their choice, as in I5, and the case is not reported.
    """
    out = []
    excused = {str(ref) for ref in person_silenced}
    for case in cases:
        if is_closed(case["stage"]) or case["paused"] or str(case["ref"]) in excused:
            continue
        # R44: a case whose changed date waits for the person may wait only while that is shown: an open confirm_date task,
        # a health finding H025 for it, or a pause of the date (whose own task or H024 shows it); a letter the gate holds
        # is not an outcome then (it never goes without the person)
        if case.get("awaits_confirmation") and not case.get("confirmation_shown"):
            out.append(f"case {case['ref']} waits for the person's confirmation of a date, but no confirm_date task "
                       "is open and health does not name it (H025)")
            continue
        if case["pending"] or case["open_task"] or (case["stage"] == "escalation_ready" and case["has_pack"]):
            continue
        out.append(f"case {case['ref']} stuck in {case['stage']}: no letter pending, no open task, "
                   "no complaint pack" + (" (H023 flags it, which is a safety net, not an outcome)"
                                          if health_silent else ""))
    return sorted(out)


def check_i12(cases, person_silenced=()) -> list[str]:
    """I12 (liveness of an erasure a reply justifies, FIX88): after the drain, a case whose access request
    was answered with data owes the broker an erasure letter, and that letter must have left.

    *cases*: dicts ``{ref, stage, paused, erasure_owed (a data reply to the access request was
    recorded), erasure_state (state of the erasure letter, or None), open_task}``.  A held draft is an
    open task (the person decides); a closed or paused case owes nothing, and neither does a case in
    *person_silenced* (the person cancelled its letters or took its broker out of scope, FIX89).
    """
    out = []
    excused = {str(ref) for ref in person_silenced}
    for case in cases:
        if (is_closed(case["stage"]) or case["paused"] or not case["erasure_owed"] or case["open_task"]
                or str(case["ref"]) in excused):
            continue
        if case["erasure_state"] != "sent":
            out.append(f"case {case['ref']}: data came in answer to the access request, the erasure "
                       f"letter is {case['erasure_state'] or 'missing'} and no task is open")
    return sorted(out)


# Round 14 (FIX91).  The brief numbers its new invariants I12 to I16; I12 was already taken (liveness of an
# erasure a reply justifies, FIX88), so they are I13 to I17 here.  They run only in a sequence that carries
# ``"round14": True`` (``run(round14=True)``, the report command): on the product as it stands they fire, and the
# suite tier (``test_wp27_model.py``) must stay green until FIX97 fixes the product and turns them on everywhere.

#: Letters that continue a parent request: each parent owes at most one of each (see ``check_i14``).
FOLLOW_UP_KINDS = ("reminder", "readdress", "id_wall_reply")
#: Request states of a letter that exists and has not failed: waiting to go, going, or gone.
LIVE_LETTER_STATES = ("planned", "drafted", "sending", "send_unknown", "sent")
#: Case stages in the order a case moves through them (I17).  Other stages (closed_*, escalation_ready,
#: needs_address, awaiting_human, complaint_filed) are side exits and are not ranked.
STAGE_RANK = {"new": 0, "access_sent": 1, "erasure_queued": 2, "erasure_sent": 3}


def chain_root(parents: dict, ref: str) -> str:
    """The first letter of the chain *ref* belongs to: follow ``parent_ref`` up, whatever each letter's kind.

    *parents*: ``ref -> parent_ref`` of every letter of the case (``""`` for a first letter).  A parent that
    is not in the table (or a loop) ends the walk, so a damaged chain never hangs the check.
    """
    seen = set()
    while ref not in seen:
        seen.add(ref)
        parent = parents.get(ref) or ""
        if not parent or parent not in parents:
            break
        ref = parent
    return ref


def check_i13(letters) -> list[str]:
    """I13: more than one erasure letter SENT in one case chain, ever, whatever the parent ref of each.

    *letters*: dicts ``{ref, kind, root (chain root ref), parent, sent (bool)}``, one per request of the case.
    """
    sent: dict[str, list[str]] = {}
    for item in letters:
        if item["sent"] and item["kind"] == "erasure_objection":
            sent.setdefault(str(item["root"]), []).append(str(item["ref"]))
    return sorted(f"chain {root}: {len(refs)} erasure letters sent ({', '.join(sorted(refs))})"
                  for root, refs in sent.items() if len(refs) > 1)


def check_i14(letters) -> list[str]:
    """I14: more than one sent letter of one kind in one chain.

    The rule for the letters that continue a parent (``FOLLOW_UP_KINDS``: reminder, readdress, id_wall_reply):
    each PARENT request owes at most one of each kind, so a readdress letter (a new request with its own
    deadline) may be reminded once even though the first request was too, and a second readdress after a
    second bounce has another parent.  Every other kind (access, erasure_objection, objection_dm, ...) is
    sent once per chain.  Same item format as ``check_i13``.
    """
    sent: dict[tuple, list[str]] = {}
    for item in letters:
        if not item["sent"]:
            continue
        kind = str(item["kind"])
        key = (kind, str(item["parent"] or "")) if kind in FOLLOW_UP_KINDS else (kind, str(item["root"]))
        sent.setdefault(key, []).append(str(item["ref"]))
    return sorted(f"{kind} sent more than once ({', '.join(sorted(refs))}) for {who}"
                  for (kind, who), refs in sent.items() if len(refs) > 1)


def check_i15(filed: dict, sent_now: dict) -> list[str]:
    """I15: an automatic letter sent after a real filing.

    *filed*: ``case ref -> ids of the requests that had left when the person recorded the filing``
    (``complaint mark-filed``).  *sent_now*: ``case ref -> ids of the requests that have left now``.
    """
    return sorted(f"case {ref}: letter(s) {sorted(set(sent_now.get(ref, ())) - set(before))} sent after the complaint was filed"
                  for ref, before in filed.items() if set(sent_now.get(ref, ())) - set(before))


def check_i16(cases, person_silenced=()) -> list[str]:
    """I16: a case whose stage says ``erasure_queued`` with no erasure letter planned or sent behind it.

    *cases*: dicts ``{ref, stage, erasure_states (states of its erasure_objection requests), open_draft (an
    open erasure-draft task, the held letter of draft mode)}``.  *person_silenced*: case refs whose pending
    letters the person cancelled (``cases cancel-pending``): the letter is gone by their act, as in I11 and I12.
    """
    excused = {str(ref) for ref in person_silenced}
    return sorted(f"case {c['ref']}: stage erasure_queued, but no erasure letter is planned or sent"
                  for c in cases
                  if c["stage"] == "erasure_queued" and not c["open_draft"] and c["ref"] not in excused
                  and not any(state in LIVE_LETTER_STATES for state in c["erasure_states"]))


def check_i17(before: dict, after: dict) -> list[str]:
    """I17: a stage that moved backwards from ``erasure_sent``.  Both arguments: ``case ref -> stage``."""
    return sorted(f"case {ref}: {before[ref]} -> {now}" for ref, now in after.items()
                  if before.get(ref) == "erasure_sent" and now in STAGE_RANK
                  and STAGE_RANK[now] < STAGE_RANK["erasure_sent"])


def check_i18(replies) -> list[str]:
    """I18 (FIX91b, the review's E2): a reply the reply effect took for the answer to the access request (it
    recorded ``data_held`` for it and planned the erasure) must also count as that answer where the deadline is read
    (``followup._substantive_replies``), or the complaint text says "no substantive reply" for a request that was
    answered.

    *replies*: dicts ``{case, at (received_at), counted (the access request's own count includes it)}``.
    """
    return sorted(f"case {item['case']}: the reply received {item['at']} is the answer to the access request for the "
                  "reply effect and for nobody where the deadline is read" for item in replies if not item["counted"])


def check_i19(before: dict, after: dict) -> list[str]:
    """I19 (FIX91b, the review's B3/F4): closing a case must not change what a deadline says about the past.  A
    deadline read as ``missed`` before the person closed the case must still be ``missed`` after it, not
    ``cancelled``.  Both arguments: ``deadline id -> outcome``."""
    return sorted(f"deadline {key}: {was} before the case was closed, {after.get(key)} after"
                  for key, was in before.items() if was == "missed" and after.get(key) != "missed")


def check_i20(windows) -> list[str]:
    """I20 (FIX102, the round-15 finding A): the window after a reminder does not read unanswered when a reviewed
    substantive reply to the request it follows arrived on or before its date.

    A reply is read the same way whenever it is reviewed (FIX98): reviewed late, it meets the reminder window as it
    would have on arrival.  *windows*: dicts ``{case, due (date), outcome (``followup.deadline_outcome``), days (the
    dates of the reviewed substantive replies to the request the reminder follows)}``.
    """
    return sorted(f"case {item['case']}: the window after the reminder (due {item['due']}) reads {item['outcome']}, "
                  f"but a reviewed substantive reply to the request arrived on {min(day for day in item['days'])}"
                  for item in windows
                  if item["outcome"] in ("missed", "answered_late") and item["due"] is not None
                  and any(day <= item["due"] for day in item["days"]))


def check_i21(letter_states) -> list[str]:
    """I21 (FIX102, the round-15 finding B): after ``cases release-erasure`` took the held draft, an erasure letter is
    waiting to go out or has gone out.  *letter_states*: the states of the case's erasure letters.  A cancelled one
    is no letter: a release that leaves only that has queued nothing, whatever it printed."""
    live = set(PENDING) | {"sent"}
    return [] if any(state in live for state in letter_states) else [
        "the draft was released and no erasure letter is waiting or sent (states: "
        + (", ".join(sorted(letter_states)) or "none") + ")"]


def check_i23(cases) -> list[str]:
    """I23 (FIX102, replay rule d of FIX98): a case whose erasure letter has gone out is at ``erasure_sent`` or past it
    (an escalation, a filing, a closing, a missing address), never back at ``access_sent`` or ``erasure_queued``: what
    was sent stays, whatever a late review replays.  *cases*: dicts ``{ref, stage, erasure_sent}``."""
    return sorted(f"case {item['ref']}: the erasure letter was sent and the stage says {item['stage']}"
                  for item in cases
                  if item["erasure_sent"] and item["stage"] in STAGE_RANK
                  and STAGE_RANK[item["stage"]] < STAGE_RANK["erasure_sent"])


def check_i22(new_letters: dict) -> list[str]:
    """I22 (FIX102, the planning guard of FIX83): no letter row is made for a case after it was closed.  A letter planned
    on a closed case is cancelled by the send gate before it leaves, so nothing is sent, but the row is the product
    having planned a letter on a case that is over.  *new_letters*: ``case ref -> ids of the letters made since the
    case was first seen closed``."""
    return sorted(f"case {ref}: a letter row was made after the case was closed (ids {sorted(ids)})"
                  for ref, ids in new_letters.items() if ids)


def check_i24(letters) -> list[str]:
    """I24 (FIX107, the round-16 finding R16-1): a silence erasure letter is cancelled by the send gate only when no
    ground for it remains.  The ground is read from the CURRENT response date of the chain (the newest live row across
    the access request and its readdress letters), never from "an extension is on record somewhere in the chain".

    *letters*: dicts ``{case, reason (the gate's reason), ground (the chain has no substantive reply, is not paused and
    its current response date plus the grace has passed), replaced (an erasure letter of the case is waiting or sent)}``.
    A cancelled letter whose ground remains and that nothing replaced is a silence that nobody follows up.
    """
    return sorted(f"case {item['case']}: the erasure letter was cancelled ({item['reason']}) although the chain's current "
                  "response date has passed unanswered, and no erasure letter replaced it"
                  for item in letters if item["ground"] and not item["replaced"])


def check_i26(reminders) -> list[str]:
    """I26 (FIX112, the round-17 finding R17-1): at most ONE reminder per chain per missed response date.

    *reminders*: dicts ``{chain, date, ref}``, one per reminder that went out: the chain it follows up (the first letter
    of the access request and its readdress letters, or of an erasure request), and the chain's current response date
    when it was read (the newest live statutory or extended row of the whole chain).  Two letters that chase one missed
    date are the same request chased twice, whichever letter of the chain each one hangs on.
    """
    seen: dict[tuple, list] = {}
    for item in reminders:
        seen.setdefault((str(item["chain"]), str(item["date"])), []).append(str(item["ref"]))
    return sorted(f"chain {chain}: {len(refs)} reminders ({', '.join(sorted(refs))}) for the one missed response date {date}"
                  for (chain, date), refs in seen.items() if len(refs) > 1)


def check_i27(windows) -> list[str]:
    """I27 (FIX112, minor 3 of round 17): a window whose last day has passed with no reply on or before it reads missed.

    *windows*: dicts ``{case, due (date), status, days (the dates of the reviewed substantive replies to the request the
    reminder follows)}`` for the reminder windows that have ended.  A reply after the last day is a late reply: it does not
    make the window met, and it must not make it cancelled (cancelled windows are skipped by every later check, so the
    silence they stand for is lost).  Missed stays missed.
    """
    return sorted(f"case {item['case']}: the window after the reminder (due {item['due']}) reads {item['status']}, but no "
                  f"reply came on or before its last day (the first one is dated {min(item['days'])}): it must read missed"
                  for item in windows
                  if item["status"] != "missed" and item["days"] and all(day > item["due"] for day in item["days"]))


def check_i28(chains) -> list[str]:
    """I28 (FIX118, the round-18 finding A): no open chain sits with every response date missed, no live window, no pack.

    *chains*: dicts ``{case, chain, dates (the statuses of the chain's statutory and extended response rows that are not
    cancelled), windows (the statuses of the reminder windows of the chain), reminded (a reminder of the chain went out on
    or after the newest of those dates), packs (complaint packs of the case that are not withdrawn)}`` for each chain of
    an open case that nothing else covers (not paused, no letter waiting, no open task, no held reminder, not the
    person's silence).  A missed date nobody chased is a case that waits for nothing: it must end in a reminder, a window
    that is still running or met, or a pack.
    """
    return sorted(f"case {item['case']}: every response date of chain {item['chain']} is missed, and there is no window "
                  "running, no reminder sent for the newest date and no pack"
                  for item in chains
                  if item["dates"] and all(status == "missed" for status in item["dates"])
                  and not any(status in ("open", "met") for status in item["windows"])
                  and not item["reminded"] and not item["packs"])


def i29_before(at, left) -> bool:
    """FIX126 (round 19, minor 4a): the one boundary.  A reply is BEFORE a letter that left at *left* when it was recorded
    at or before that second (*left* None: the letter has not left, every reply so far counts).  A reply stamped the
    very second the letter left was in hand when it went, and the product's own reading of a reply to a request is
    ``received_at > sent_at`` of that request, so the tie belongs to the earlier request."""
    return left is None or str(at) <= str(left)


def check_i29b(letters) -> list[str]:
    """I29 (FIX126, round 19, item 2): a letter that may have left is never cancelled, and a reply threaded on it proves it left.

    *letters*: dicts ``{ref, state, sent (the letter has a ``sent_at``), open_unknown (an open ``unknown_outcome`` task of
    this letter), proved (a reply threaded on this letter itself was recorded, so it left)}``.  Two faults: a letter that
    may have left (send_unknown) is cancelled, so ``was_sent`` and ``not_sent`` are refused; and a letter a reply was
    threaded on still has no ``sent_at``."""
    bad = []
    for item in letters:
        ref = str(item["ref"])
        if item["state"] == "cancelled" and item["open_unknown"]:
            bad.append(f"{ref}: the letter may have left (an unknown_outcome task is open), yet it is cancelled, so "
                       "was_sent and not_sent are refused")
        if item["proved"] and not item["sent"]:
            bad.append(f"{ref}: a reply threaded on this letter proves it left, yet it is {item['state']} with no sent_at")
    return sorted(bad)


#: FIX126: the reply classes that settle a whole case (the model's own list, not the product's ``_CASE_WIDE``).
CASE_WIDE = ("refused", "no_data", "erasure_confirmed")


def check_i30(packs) -> list[str]:
    """I30 (FIX126, round 19 finding 3; flipped in FIX129): a silence pack of the erasure chain that was withdrawn (status
    ``closed``, the case still open) was withdrawn by a reply that came AFTER the erasure letter left.

    *packs*: dicts ``{case, reason, first_sent (the sent_at of the first erasure letter), replies (received_at of every
    reviewed reply of a case-wide class)}`` for each closed ``silence_erasure`` pack of an open case.  A reply received
    before the erasure letter left (the tie belongs to the earlier request, ``i29_before``) answers the access request,
    never the erasure one, so it cannot make the erasure silence untrue: the pack a review on arrival leaves stays."""
    return sorted(f"case {p['case']}: the {p['reason']} pack was withdrawn, but no reply of a class that settles the case came "
                  "after the erasure letter left" for p in packs
                  if not any(not i29_before(at, p["first_sent"]) for at in p["replies"]))


def check_i31(rows) -> list[str]:
    """I31 (FIX131, round 20 finding B-1): a response row's stored status follows the CURRENT classes of the replies.

    *rows*: dicts ``{case, row, due, stored (met, open or missed), outcome (the product's one outcome function,
    ``followup.deadline_outcome``), was_missed (the row was read ``missed`` at an earlier step)}`` for the response rows of
    the open cases, read after a real run.  A row stored ``met`` that the replies on file no longer meet is never revisited
    (the reminder reads ``open`` rows, the chase reads ``missed`` ones): the case goes silent.  The other way, a row stored
    ``open`` that the replies meet is still due to be chased.  A late reply never makes a missed row ``met`` (missed stays
    missed), and a ``missed`` row whose replies read ``answered_late`` is no fault."""
    bad = []
    for item in rows:
        where = f"case {item['case']}: the response date {item['due']} (row {item['row']})"
        if item["stored"] == "met" and item["outcome"] not in ("met", "extended", "cancelled"):
            bad.append(f"{where} is stored met, but the replies on file read {item['outcome']}")
        elif item["stored"] == "open" and item["outcome"] == "met":
            bad.append(f"{where} is stored open, but the replies on file meet it")
        if item["stored"] == "met" and item["was_missed"]:
            bad.append(f"{where} was missed and now reads met: a missed row stays missed")
    return sorted(bad)


def check_i32(watch) -> list[str]:
    """I32 (R42, finding A): while a ``more_info`` task of a request's pause is open, nothing chases that request's silence:
    no reminder of it, no erasure letter sent on its silence, no silence pack.

    *watch*: one dict per open ``more_info`` task with a pause stamp (``paused_from``) read BEFORE a real run, and per such
    task the run itself opened (R42d, ``i32_judged_tasks``): ``{case, task (id), request (the ref of the request whose
    demand opened the task), still_open (the task is still open after the run), reminders (refs of reminders of that
    request first sent in the run, and of readdress letters of such a reminder, ``i32_letters``), erasure (refs of erasure
    letters first sent in the run on a silence of that request), packs (reasons of silence packs first made in the run that
    rest on that request's silence, ``i32_rests_on``)}``.  A
    task the run closed is no fault; a person answers a task between runs, never in one.  Before R42 the sent ID answer of
    an EARLIER pause restarted the date at once, and the run chased the request while the broker's question was open."""
    bad = []
    for item in watch:
        if not item["still_open"]:
            continue
        where = f"case {item['case']}: more_info task {item['task']} of the pause of {item['request']} is open"
        bad += [f"{where}, but reminder {ref} was sent" for ref in item["reminders"]]
        bad += [f"{where}, but erasure letter {ref} was sent on its silence" for ref in item["erasure"]]
        bad += [f"{where}, but a {reason} pack was made" for reason in item["packs"]]
    return sorted(bad)


def i32_rests_on(request: str, details: list, parents: dict, packs: list) -> tuple:
    """I32 (R42c): which silences of a case rest on *request*, the letter whose pause the open ``more_info`` task answers.

    *details*: the detail of each ``silence`` incident of the case, oldest first (``followup._escalate`` writes the only
    ones: ``request_ref``, the chain root, ``reminder_ref``, the reminder whose window ended, and ``reason``); *parents*:
    the ``parent_ref`` of each reminder of the case; *packs*: the reasons of the packs first made in the run.  A silence
    rests on the letter its reminder reminded, not on the chain root: a readdressed letter has its own date and its own
    reminder, and a task of the first letter's pause does not answer it (R23, I2: a paused date holds its own letter's
    silence letters; seeds 21218, 21241, 22609, 22635 and 40069 made a pack on the readdressed letter's silence).  A
    detail without ``reminder_ref`` is read on its ``request_ref``, as before.  Returns ``(on_silence, packs)``: whether a
    silence of *request* escalated, and the silence packs of *packs* that rest on it: a pack when an incident of its
    reason rests on *request*, and a ``silence_erasure`` pack also when *request*'s own silence escalated (the erasure
    letter sent on that silence is what went unanswered)."""
    rested = [(str(d.get("reason") or ""), parents.get(str(d.get("reminder_ref") or ""), str(d.get("request_ref") or "")))
              for d in details]
    on_silence = any(letter == request for _reason, letter in rested)
    mine = [reason for reason in packs if reason in ("silence_access", "silence_erasure")
            and ((reason, request) in rested or (reason == "silence_erasure" and on_silence))]
    return on_silence, mine


def i32_judged_tasks(before: list, after: list) -> list:
    """I32 (R42d, review F7 a): the tasks a real run is judged for.  *before*: the open ``more_info`` tasks with a pause
    stamp read before the run; *after*: the same, read after it.  A task the run itself opened (it read the broker's
    demand in its ``classify`` step) is judged too: every reminder, erasure letter and silence pack of a run comes later,
    in ``followup`` and ``send``, so the old rule could read the demand, restart the date and send the reminder in one run,
    and the tasks read before the run did not hold that task."""
    seen = {item["task"] for item in before}
    return list(before) + [item for item in after if item["task"] not in seen]


def i32_letters(request: str, new_sent: list, parents: dict, on_silence: bool) -> tuple:
    """I32 (R42d, review F7 b): the letters first sent in a run that chase *request*'s silence.  *new_sent*: ``(ref, kind,
    parent_ref)`` of each letter of the case first sent in the run; *parents*: the ``parent_ref`` of each reminder of the
    case.  Returns ``(reminders, erasure)``: the reminders of *request*, and each readdress letter whose parent is such a
    reminder (it inherits the reminder's gate, ``mailer.silence_gate``); and every erasure letter when *request*'s own
    silence escalated (``i32_rests_on``).  A reminder of a readdressed letter reminds that letter, which has its own date,
    so neither it nor its readdress letter is *request*'s."""
    reminders = [ref for ref, kind, parent in new_sent if kind == "reminder" and parent == request]
    reminders += [ref for ref, kind, parent in new_sent if kind == "readdress" and parents.get(parent) == request]
    erasure = [ref for ref, kind, _parent in new_sent if kind == "erasure_objection" and on_silence]
    return reminders, erasure


def i33_history_changed(rows, demands, forms) -> bool:
    """I33 (R44, the owner's ruling): did a pause or a web form change the access chain's date?  The model's own reading
    of its rows: *rows* ``(id, kind, request_id, start, due, paused_from, paused_days)`` of every response row of the
    chain (cancelled and missed included), *demands* the ids of the demands that paused it (ID answer letters, tasks
    with a pause stamp), *forms* True when a request of the chain says it was resubmitted by form."""
    if forms or demands:
        return True
    if any(row[5] or int(row[6] or 0) > 0 for row in rows):
        return True
    statutory = [row[2] for row in rows if row[1] == "statutory_response"]
    return len(statutory) != len(set(statutory))


def check_i33(items) -> list[str]:
    """I33 (R44, the owner's ruling): no silence letter or silence pack is made or sent while the date it rests on waits
    for a person.  *items*: one dict per access-chain reminder (or its readdress), erasure letter on silence and
    ``silence_access`` pack the run made or sent: ``{ref, what, changed (i33_history_changed), confirmed (the history
    equals the one the model recorded when the person confirmed)}``.  Each item whose date changed and was not
    confirmed is a violation."""
    return sorted(f"{item['what']} {item['ref']} went while the changed date waits for the person's confirmation"
                  for item in items if item["changed"] and not item["confirmed"])


def check_i34(items) -> list[str]:
    """I34 (R45, rule 1): the program never re-sends a reminder or an erasure letter planned on silence to a new address
    by itself, and the case stays visible.  *items*: one dict per such letter that the run touched:
    ``{ref, what: "readdress" | "moved", made, sent, task (state of the new_address task keyed on the letter, or None),
    named (H026 names the case)}``.  A readdress row the run made and left uncancelled, or sent, is a violation; a letter
    whose address moved needs a by-hand new_address task, open or done, or a dismissed one that H026 names."""
    bad = []
    for item in items:
        if item["what"] == "readdress":
            if item["sent"]:
                bad.append(f"readdress {item['ref']} of a letter that exists because of silence was sent by the program")
            elif item["made"]:
                bad.append(f"readdress {item['ref']} of a letter that exists because of silence was planned or drafted "
                           "and left for sending")
        elif item["task"] is None:
            bad.append(f"letter {item['ref']} exists because of silence and its address moved, but no new_address task "
                       "names it")
        elif item["task"] == "dismissed" and not item["named"]:
            bad.append(f"letter {item['ref']}: its new_address task was dismissed and health does not name the case")
    return sorted(bad)


def end_signature(conn) -> dict:
    """FIX126: what a case ends in, for a twin comparison: the letters by (kind, state), the packs by reason, the stage."""
    cases = {}
    for case in conn.execute("SELECT * FROM cases ORDER BY id").fetchall():
        letters = sorted(f"{r['kind']}:{r['state']}" for r in conn.execute(
            "SELECT kind, state FROM requests WHERE case_id = ?", (case["id"],)))
        packs = sorted(f"{p['reason']}:{p['status']}" for p in conn.execute(
            "SELECT reason, status FROM complaints WHERE case_id = ?", (case["id"],)))
        cases[str(case["ref"])] = {"stage": str(case["stage"]), "letters": letters, "packs": packs}
    return cases


def human_act_legal(kind: str, facts: dict) -> bool:
    """Is a human command legal in this state?  The table of FIX88; a refusal of a legal act is R2.

    *facts*: ``{stage, paused, ready_pack (a complaint pack with status ready), open_draft (an open
    erasure-draft task)}``.  The person may: record a filed complaint whenever a pack waits (any stage);
    close any case that is not already closed (``complaint_filed`` included, FIX85); release a held erasure on
    an open case; resume a paused open case; cancel the pending letters of any case.
    """
    stage = str(facts["stage"])
    if kind == "close":
        return not stage.startswith(CLOSED_PREFIX)
    if kind == "complaint_filed":
        return bool(facts["ready_pack"])
    if kind == "release_erasure":
        return bool(facts["open_draft"]) and not is_closed(stage)
    if kind == "resume":
        return bool(facts["paused"]) and not is_closed(stage)
    if kind == "cancel_pending":
        return True
    raise ValueError(f"no legality rule for the human act {kind!r}")


def reach_failures(counts: dict, total: int, minimum: float = MIN_REACH, keys=KEY_STATES) -> list[str]:
    """Key states that fewer than *minimum* of the *total* sequences reached (R3).

    *counts*: ``state -> sequences that were in it at the end of their events``.
    """
    if total <= 0:
        return []
    return [f"{key} ({counts.get(key, 0)} of {total})" for key in keys
            if counts.get(key, 0) < minimum * total]


def task_is_live(kind: str, stage: str) -> bool:
    """Is an open task still an obligation of its case (FIX91b, I5 and I11 in a round-14 run)?

    A task counts as the follow-up of a silence only while the silence it belongs to is still the case's state.
    A ``complaint_filing`` task asks the person to file a pack, which makes sense only while the case waits in
    ``escalation_ready``; an ``erasure_draft`` task asks the person to release a held letter, which makes sense
    in ``escalation_ready`` (the silence) and ``erasure_queued`` (the held letter of a data reply).  After an
    accepted extension the case is back in ``access_sent`` or later and both tasks are stale: they hide the
    stall instead of following the case up.  Every other open task is live.
    """
    if kind == "complaint_filing":
        return str(stage) == "escalation_ready"
    if kind == "erasure_draft":
        return str(stage) in ("escalation_ready", "erasure_queued")
    return True


#: R32 (F4): the items of ``run_failures`` a paused run gives and nothing else: preflight refuses on the stop file
#: (``routine.preflight`` raises ``Paused``, exit code ``errors.PAUSED``) and runs no step.  Only these are excused by a right
#: bounce-rate stop (``Runner._bounce_stop``); any other item of the same run stays R5.
PAUSED_EXIT = (f"exit code {PAUSED}", "step preflight: kill switch is active")


def run_failures(code, data) -> list[str]:
    """What an unexpected error of one routine run looks like (R5): a bad exit code, a step that recorded an
    error, or an error of the run itself.  *code*, *data*: the first two items ``routine._execute`` returns."""
    out = []
    if code not in EXPECTED_EXIT_CODES:
        out.append(f"exit code {code}")
    if isinstance(data, dict):
        if data.get("error"):
            out.append(f"run error: {data['error']}")
        steps = data.get("steps")
        for name, result in sorted((steps or {}).items()) if isinstance(steps, dict) else ():
            if isinstance(result, dict) and result.get("error"):
                out.append(f"step {name}: {result['error']}")
    return out


def check_c1(late: frozenset, early: frozenset) -> list[str]:
    """C1 (commutation): reviewing a reply late and reviewing it on arrival leave the same open obligations.

    *late*, *early*: sets of ``(kind of obligation, case index, what, detail)`` (``Runner._obligations``): a letter
    that is planned and has not left, an open response window, a ready complaint pack.  Sent letters and tasks the
    person has done are not in the sets.  The two sets are read at the same step of the two runs.
    """
    return ([f"only with the late review: {item}" for item in sorted(late - early)]
            + [f"only with the review on arrival: {item}" for item in sorted(early - late)])


def keep_unexplained_by_letters(items, every_silence: bool = False) -> frozenset:
    """The obligations of ``Runner._obligations`` that a different set of SENT letters cannot explain (FIX102): the
    ready pack of the access silence.  Letters waiting, windows and the pack of an erasure silence follow from the
    letters that went out, so two runs that sent different letters may differ in them without either being wrong.

    With *every_silence* (FIX112, R17-2, a round-17 sequence) every ready silence pack is kept, the erasure one too: a
    reply that answers the erasure letter disproves the erasure silence however late it was reviewed, so the late run
    may not keep the pack the run on arrival never made.  Every round-17 sequence compares this way (FIX116)."""
    return frozenset(item for item in items if item[0] == "pack"
                     and (str(item[2]).startswith("silence") if every_silence else item[2] == "silence_access"))


def commutation_twin(events):
    """The same events with the one ``review`` moved to just after the run that read the reply it reviews.

    Returns ``(events, step)``: the twin's events and the step to compare the two runs at (the first real run
    after the late review, which has the same index in both), or None when the sequence has no such pair: it
    needs exactly one review, a reply and a real run before it, a ``time`` event between that run and the
    review (so the review really was late), and a real run after it.
    """
    reviews = [i for i, event in enumerate(events) if event[0] == "review"]
    if len(reviews) != 1:
        return None
    at = reviews[0]
    replies = [i for i, event in enumerate(events[:at]) if event[0].startswith("reply")]
    if not replies:
        return None
    first_run = next((i for i in range(replies[0] + 1, at) if events[i][0] == "run_real"), None)
    if first_run is None or not any(event[0] == "time" for event in events[first_run + 1:at]):
        return None
    compare = next((i for i in range(at + 1, len(events)) if events[i][0] == "run_real"), None)
    if compare is None:
        return None
    twin = [event for i, event in enumerate(events) if i != at]
    twin.insert(first_run + 1, events[at])
    return twin, compare


def check_i4_ended(rows) -> list[str]:
    """I4 (dates): no sentence says "ended on" a date after the text's own date.

    *rows*: ``(ref, due (date), text_day (date), line)`` for each deadline sentence of a complaint text.
    """
    return sorted(f"{ref}: says ended on {due.isoformat()}, after the text's own date {day.isoformat()}: {line}"
                  for ref, due, day, line in rows
                  if ("ended on" in line or "terminou em" in line) and due > day)


def check_i4_met(items) -> list[str]:
    """I4 (met): "a reply was recorded in time" only when ``followup._substantive_replies`` finds one
    for THAT request on or before its due date.

    *items*: ``(ref, due (date), said (outcome word), reply_days (dates of its substantive replies))``.
    """
    return sorted(f"{ref}: says a reply was recorded in time, but no substantive reply to that request "
                  f"is dated on or before {due.isoformat()}"
                  for ref, due, said, days in items
                  if said == "met" and not any(day <= due for day in days))


def refusal_failures(table: dict, min_tries: int = 10) -> list[str]:
    """Event kinds that the product refused every time they were tried (at least *min_tries* times).

    *table*: ``kind -> [tried, refused]``.  A kind that never applies tests nothing.
    """
    return sorted(kind for kind, (tried, refused) in table.items() if tried >= min_tries and refused >= tried)


def unlink_fixture(raw: bytes, ref: str | None = None) -> bytes:
    """A reply the mail threading does not tie to a request: no In-Reply-To, no References.

    With *ref* the Subject names the case (the product matches it by ``ref_and_domain``); without it
    the Subject names nothing (``domain_only``, so the reply needs review).
    """
    out = re.sub(rb"(?im)^(In-Reply-To|References):[^\r\n]*\r?\n", b"", raw)
    out = out.replace(helpers.FIXTURE_PLACEHOLDER_ID.encode("ascii"), b"<unlinked@example.org>")
    tag = b"[" + ref.encode("ascii") + b"]" if ref else b""
    return re.sub(rb"(?im)^(Subject:[^\r\n]*?)\[BR-[A-Z2-7]{8}\]", lambda m: m.group(1) + tag, out)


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
    # FIX88: es-lists has ONE active address, so the hard bounce leaves the case without a contact and the
    # product tries to move it to needs_address; with pt-people (two addresses) it never tried, and the
    # sequence passed with the stage guard removed (mutation M1)
    ("hard bounce on a filed case", ["es-lists"],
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
    # round 13: an extension notice that arrives in time, is only reviewed after the reminder went out
    # (the Codex experiment stalled the case; the model does not reproduce it, so it runs as a regression)
    ("reminder sent, then the extension notice received in time but reviewed late", ["pt-people"],
     [("run_real",), ("time", 25), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 10),
      ("run_real",), ("time", 4), ("review", 0, "extension"), ("run_real",), ("time", 40), ("run_real",)],
     ("reply", "review")),
    ("data in answer to the erasure request", ["es-lists", "fr-mkt", "uk-search"],
     [("run_real",), ("reply", 1, "data_provided"), ("run_real",), ("reply_erasure", 1, "data_provided"),
      ("run_real",)],
     ("reply", "reply_erasure")),  # seed 5089: the case was left with no deadline and no task (I5)
]

#: R42 (finding A): the orders of an ID demand and an information demand, added to the fixed sequences of the model tier
#: (clean on R42; on b51199f each fires I32: a reminder, then the erasure letter and the silence packs, while the
#: more_info task of the request's pause is open).  ``(name, events, event kinds that must really apply)``.
R42_SEQUENCES = [
    ("ID answered, then more information asked and never answered",  # the codex report's order
     [("run_real",), ("reply", 0, "id_request", "linked"), ("run_real",), ("time", 3), ("run_real",), ("time", 10),
      ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 34), ("run_real",), ("time", 34), ("run_real",),
      ("time", 34), ("run_real",)],
     ("reply",)),
    ("more information asked, then an ID demand, the task answered after the ID letter",
     [("run_real",), ("time", 5), ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 2),
      ("reply", 0, "id_request", "linked"), ("run_real",), ("time", 3), ("run_real",), ("time", 34), ("run_real",),
      ("more_info_done", 0, "answered_by_human"), ("run_real",), ("time", 40), ("run_real",)],
     ("reply", "more_info_done")),
    ("an ID demand and an information demand unread until one run",
     [("run_real",), ("time", 5), ("reply", 0, "id_request", "linked"), ("reply", 0, "more_info", "linked"),
      ("run_real",), ("time", 34), ("run_real",), ("time", 34), ("run_real",)],
     ("reply",)),
    # R42e (G1, the outside check): a web form resubmitted while the more_info task is open opened a running date, so on
    # v0.3.1 to R42d the reminder went out while the task was open (I32), in both orders of the two replies
    ("more information asked, then the web form asked for and submitted while the task is open",
     [("run_real",), ("time", 3), ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 2),
      ("reply", 0, "use_form", "linked"), ("run_real",), ("time", 2), ("form_done", "submitted"), ("run_real",),
      ("time", 34), ("run_real",)],
     ("reply", "form_done")),
    ("the web form asked for, then more information asked, the form submitted while the task is open",
     [("run_real",), ("time", 3), ("reply", 0, "use_form", "linked"), ("run_real",), ("time", 2),
      ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 2), ("form_done", "submitted"), ("run_real",),
      ("time", 34), ("run_real",)],
     ("reply", "form_done")),
]
FIXED_SEQUENCES += [(name, ["pt-people"], events, must) for name, events, must in R42_SEQUENCES]

#: R44 (the owner's ruling): a date that a pause or a web form changed waits for the person; I33 judges every real run and
#: I11 allows the wait only while a confirm_date task (or H025) shows it.  ``(name, events, event kinds that must apply)``.
#: The first never confirms inside the sequence (the drain's ``confirm_all`` does, so the end state is live); the others
#: confirm, or correct, the date shown and the reminder goes after it.
R44_SEQUENCES = [
    ("ID answered, the changed date never confirmed in the sequence: no reminder, no erasure letter, no pack",
     [("run_real",), ("reply", 0, "id_request", "linked"), ("run_real",), ("time", 3), ("run_real",), ("time", 2),
      ("run_real",), ("time", 40), ("run_real",), ("time", 40), ("run_real",)],
     ("reply",)),
    ("ID answered, the person confirms the date shown, the reminder goes after it",
     [("run_real",), ("reply", 0, "id_request", "linked"), ("run_real",), ("time", 3), ("run_real",), ("time", 2),
      ("run_real",), ("confirm_date", 0, "shown"), ("time", 40), ("run_real",), ("time", 20), ("run_real",)],
     ("reply", "confirm_date")),
    ("more information asked and answered, the person corrects the date",
     [("run_real",), ("time", 5), ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 4),
      ("more_info_done", 0, "answered_by_human"), ("run_real",), ("confirm_date", 0, "corrected"), ("time", 40),
      ("run_real",), ("time", 20), ("run_real",)],
     ("reply", "more_info_done", "confirm_date")),
]
FIXED_SEQUENCES += [(name, ["pt-people"], events, must) for name, events, must in R44_SEQUENCES]

#: FIX88 findings, run by ``run(fix88=True)``: ``(invariant, name, brokers, events)``.  Each fired against the
#: product before FIX80 to FIX87; ``test_wp27_model_harness.Fix88Findings`` asserts that none fires now.
#: The two human acts are legal in their state (``human_act_legal``); the product used to refuse them.
#: The third is the third Codex scenario: the reminder is SENT, then the extension notice is reviewed
#: late.  I2 cannot see it (no letter leaves early); I5 does: the sent reminder's window is cancelled,
#: so the case has no deadline, no letter and no task (followup.py ``_fx_extension``,
#: ``_cancel_reminders``).  It is the events of the I2 sequence of ``KNOWN_FINDINGS``, read for I5.
FIX88_FINDINGS = [
    ("R2", "record the complaint as filed after the case was closed by hand", ["pt-people"],
     _ESCALATE + [("close", 0), ("complaint_filed", 0)]),
    ("R2", "close a case whose complaint was filed", ["pt-people"],
     _ESCALATE + [("complaint_filed", 0), ("close", 0)]),
    ("I5", "reminder sent, then the extension notice reviewed late: the sent reminder's window is "
           "cancelled and nothing follows the case up", ["pt-people"],
     [("run_real",), ("reply", 0, "extension"), ("run_real",), ("time", 33), ("run_real",), ("time", 1),
      ("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 12), ("run_real",),
      ("time", 8), ("run_real",)]),
]

#: Mid-life starts (FIX88): ``name -> (events that build the state, the sequence is in draft mode)``.  A
#: share of the random sequences starts here, so the states a long chain of events rarely reaches get
#: tested.  ``erasure_held`` runs with ``draft_erasure_on_silence`` on: the erasure letter is written
#: as a draft and waits for ``cases release-erasure``.
#: The request is received on 1 March, its response date is 1 April and the grace ends on 3 April, so
#: the reminder goes on the first run after ``("time", 34)`` and the erasure letter on the first run
#: 14 days after that (the reminder window), ``("time", 15)``.
SEEDED_STATES = {
    "reminder_sent": ([("run_real",), ("time", 34), ("run_real",)], False),
    "escalated": ([("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",)], False),
    "pack_ready": (_ESCALATE, False),
    "filed": (_ESCALATE + [("complaint_filed", 0)], False),
    "extension_pending": ([("run_real",), ("reply", 0, "extension", "domain"), ("run_real",)], False),
    "extension_accepted": ([("run_real",), ("reply", 0, "extension", "linked"), ("run_real",),
                            ("review", 0, "extension"), ("run_real",)], False),
    "gate_cancelled": ([("run_real",), ("time", 34), ("mailbox_down", 0), ("run_real",),
                        ("reply", 0, "data_provided", "linked"), ("run_real",)], False),
    "erasure_held": ([("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",)], True),
}
SEEDED_SHARE = 0.5  # at least 40% of the random sequences start from one of them
SEEDED_EXTRA = ["gate_cancelled", "erasure_held", "filed"]  # drawn twice as often: the rarest to reach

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

#: Round 13 findings (the Codex review's experiments), run by ``run(round13=True)``: ``(invariant,
#: name, brokers, events)``.  Each fired against the product before FIX80 to FIX89;
#: ``test_wp27_model_harness.Round13Findings`` asserts that none fires now.
ROUND13_FINDINGS = [
    ("I9", "unlinked data_provided received before the erasure request was sent", ["pt-people"],
     [("run_real",), ("time", 9), ("reply", 0, "data_provided", "domain"), ("run_real",),
      ("review", 0, "data_provided"), ("run_real",), ("time", 33), ("run_real",), ("time", 33),
      ("run_real",), ("time", 40), ("run_real",)]),
    ("I5", "erasure planned on silence, then a late data_provided to the access request", ["pt-people"],
     [("run_real",), ("time", 33), ("run_real",), ("time", 17), ("mailbox_down", 0), ("run_real",),
      ("reply", 0, "data_provided"), ("run_real",), ("time", 35), ("run_real",), ("time", 35),
      ("run_real",)]),
]

#: Round 14 findings (FIX91, model first), run by ``run(round14=True)``: ``(invariant, name, brokers, events)``.
#: Each fired against the product before the round-14 fixes (FIX92 to FIX98); ``test_wp27_model_harness.Round14Findings``
#: asserts that none fires now, and since FIX97 the suite tier runs every random sequence with these invariants on.
#: The brief's I12 to I16 are I13 to I17 here (``check_i13``); the sequences use the model's own events, so the
#: dates differ from the brief's (the first letter goes out on 1 March, not 6 March) and the shape is the same.
ROUND14_FINDINGS = [
    # B1: the access request bounces, the person gives a new address, and the readdress letter -02 (parent -01)
    # is reminded; on silence the run plans an erasure letter for -01 AND one for -02: two erasures in one chain
    ("I13", "B1: a readdress letter and its parent both get an erasure letter on silence", ["es-lists"],
     [("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0), ("run_real",), ("time", 34),
      ("run_real",), ("time", 15), ("run_real",), ("reply_readdress", 0, "data_provided"), ("run_real",)]),
    # M2: the extension notice (received in time) waits for review; the reminder goes, the silence erasure is
    # planned and not sent (the mailbox is down), then the notice is reviewed and accepted: the case goes back
    # to access_sent, the pack closes, the erasure is cancelled, and after the extended date nothing follows
    ("I5", "M2: an extension accepted after the escalation leaves a case that nothing follows up", ["pt-people"],
     [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
      ("run_real",), ("time", 15), ("mailbox_down", 0), ("run_real",), ("review", 0, "extension"),
      ("run_real",), ("time", 35), ("run_real",), ("time", 35), ("run_real",)]),
    # M3: the erasure letter on silence never leaves (the mailbox is down, then the data reply), and the stage
    # says erasure_queued with no erasure letter planned or sent
    ("I16", "M3: stage erasure_queued with no erasure letter behind it", ["pt-people"],
     [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("mailbox_down", 0), ("run_real",),
      ("reply", 0, "data_provided"), ("run_real",), ("run_real",), ("time", 35), ("run_real",)]),
    # M4: the person files the ready pack with the authority; the extension notice is then reviewed and the
    # product closes the pack, so recording the filing (``complaint mark-filed``) is refused
    ("R2", "M4: the pack closes after the person filed it, and mark-filed is refused", ["pt-people"],
     [("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 6),
      ("run_real",), ("time", 15), ("run_real",), ("file_outside", 0), ("review", 0, "extension"),
      ("run_real",), ("complaint_filed", 0), ("time", 35), ("run_real",)]),
]

#: Round 15 findings (FIX102, model first), run by ``run(round15=True)`` and read back in ``round15_findings``: dicts with
#: ``invariant``, ``name``, ``brokers``, ``events``, ``draft`` (draft mode on from the start), ``twin`` (also run the
#: twin with the review on arrival, for C1) and ``same_second`` (the clock does not tick within an event).  Each fired
#: against the product at dd2cd85 (the review of round 15); since FIX103 to FIX105 none does, and
#: ``test_wp27_model_harness.Round15Findings`` asserts that (flipped in FIX106).  They stay as fixed sequences, and the
#: strict random tier judges I20 to I23 as well.  The dates are the model's: the first
#: letter goes out on 1 March, its response date is 1 April, the reminder goes on 4 April and its window ends on 18 April.
ROUND15_FINDINGS = [
    # A: a data reply that arrives inside the reminder window (7 April) and is reviewed after the escalation (22 April).
    # Reviewed on arrival the window is met and nothing escalates; reviewed late the window still reads "missed", the
    # silence pack stays ready and the case facts say that no reply was recorded.
    {"invariant": "I20", "name": "R15-A: a data reply inside the reminder window, reviewed after the escalation, leaves "
     "the window missed", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "data_provided", "domain"),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",),
                ("time", 3), ("run_real",)]},
    {"invariant": "C1", "name": "R15-A: the same reply reviewed late and on arrival leave different packs",
     "brokers": ["pt-people"], "draft": False, "twin": True, "same_second": False,
     "events": [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "data_provided", "domain"),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",),
                ("time", 3), ("run_real",)]},
    # A, before the reminder: the reply (3 April, after the statutory date, inside the grace) is reviewed after the
    # escalation.  The two runs also differ in the letters they sent (the reminder never goes out on arrival), which the
    # twin comparison used to skip.
    {"invariant": "I20", "name": "R15-A: a data reply before the reminder left, reviewed after the escalation, leaves "
     "the window missed", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [("run_real",), ("time", 33), ("reply", 0, "data_provided", "domain"), ("run_real",), ("time", 1),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",),
                ("time", 3), ("run_real",)]},
    {"invariant": "C1", "name": "R15-A: a reply before the reminder, reviewed late and on arrival, leave different "
     "packs although the two runs sent different letters", "brokers": ["pt-people"], "draft": False, "twin": True,
     "same_second": False,
     "events": [("run_real",), ("time", 33), ("reply", 0, "data_provided", "domain"), ("run_real",), ("time", 1),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",),
                ("time", 3), ("run_real",)]},
    # A, in time: the reply (21 March) is before the statutory date; FIX97 withdraws the pack, but the window the
    # reminder opened still reads "missed", and so does every later pack's facts.
    {"invariant": "I20", "name": "R15-A: a data reply in time, reviewed after the escalation, leaves the window missed "
     "in the facts", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [("run_real",), ("time", 20), ("reply", 0, "data_provided", "domain"), ("run_real",), ("time", 14),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "data_provided"), ("run_real",),
                ("time", 3), ("run_real",)]},
    # B: a late-reviewed extension cancels the unsent erasure letter ("send gate: ..."), the person turns draft mode on,
    # the silence escalates again, a draft is written, and ``cases release-erasure`` exits 0 with the only erasure row
    # still cancelled: nothing is ever sent.
    {"invariant": "I21", "name": "R15-B: release-erasure after a gate-cancelled erasure letter and a switch to draft "
     "mode queues nothing", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [("run_real",), ("time", 2), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 32),
                ("run_real",), ("time", 15), ("mailbox_down", 0), ("run_real",), ("review", 0, "extension"),
                ("run_real",), ("draft_on",), ("time", 52), ("run_real",), ("release_erasure", 0),
                ("run_real",)]},
    # m1: a reply stamped in the very second the next letter leaves.  The reply effect credits the access request (the
    # reminder had not left when it was read); the deadline then finds a letter sent at that instant and credits nobody.
    {"invariant": "I18", "name": "m1: a data reply stamped in the second the reminder left answers nobody in the "
     "deadline", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": True,
     "events": [("run_real",), ("time", 34), ("reply", 0, "data_provided", "ref"), ("run_real",)]},
]

#: Round 14 part 2 (FIX91b): the scenarios the second review reproduced, each a fixed sequence that fired
#: against the product before FIX98, run by ``run(round14=True)`` and read back in ``round14_part2``; the
#: ``test_wp27_model_harness.Round14Part2Findings`` tests assert that none fires now.  The dates differ from the review's
#: (the first letter goes out on 1 March) and the shape is the same.  ``draft`` is draft mode.
_EXT = ("reply", 0, "extension", "domain")  # an extension notice, tied to its request by the broker domain only
#: The reply arrives in time and waits for review; the reminder goes out (4 April), the escalation follows (19 April).
_EXT_THEN_ESCALATION = [("run_real",), ("time", 2), _EXT, ("run_real",), ("time", 32), ("run_real",), ("time", 15)]
ROUND14_PART2 = [
    # F1 (B1 of the review): the extension notice is reviewed after the silence escalation, while the silence
    # erasure letter has not left.  The review supersedes the silence, the pack closes and the erasure letter is
    # cancelled; after the extended date (1 June) nothing follows the case up.  Three ways the letter has not left:
    {"invariant": "I5", "name": "F1 tempfail: the extension notice is reviewed after the silence escalation, the "
     "erasure letter tempfailed, and after the extended date nothing follows the case up", "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION + [("mailbox_down", 0), ("run_real",), ("review", 0, "extension"),
                                       ("run_real",), ("time", 3), ("run_real",)], "draft": False},
    {"invariant": "I5", "name": "F1 capped: the same, after three tempfails of the erasure letter",
     "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION + [("mailbox_down", 0), ("run_real",), ("time", 1), ("run_real",), ("time", 1),
                                       ("run_real",), ("time", 1), ("run_real",), ("review", 0, "extension"),
                                       ("run_real",), ("time", 3), ("run_real",)], "draft": False},
    {"invariant": "I5", "name": "F1 held: the same, with the erasure letter held as a draft that nobody releases",
     "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION + [("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 3),
                                       ("run_real",)], "draft": True},
    # F2: the same in draft mode, but the person releases the stale draft after the extension: the silence erasure
    # letter goes out before the extended date, a letter of silence that is not due
    {"invariant": "I2", "name": "F2: a stale erasure draft released after the accepted extension is sent before "
     "the extended date", "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION + [("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 1),
                                       ("release_erasure", 0), ("run_real",)], "draft": True},
    # F5: FIX80 re-dates the window, then an ID-detail pause moves the extended date later; the re-dated window
    # is cancelled as obsolete and after the extended date nothing follows the case up
    {"invariant": "I5", "name": "F5: a re-dated window and an ID-detail pause: the extended date moves and nothing "
     "follows the case up", "brokers": ["pt-people"],
     "events": [("run_real",), ("time", 2), _EXT, ("run_real",), ("time", 32), ("run_real",), ("time", 1),
                ("review", 0, "extension"), ("run_real",), ("time", 5), ("reply", 0, "more_info"), ("run_real",),
                ("time", 30), ("more_info_done", 0, "answered_by_human"), ("run_real",)], "draft": False},
    # F6 (FIX87 over-reach): an ACCESS extension reviewed after the ERASURE silence escalation closes the pack of
    # the erasure silence, which is real, and leaves the stale pack of the access silence as the "open task" that
    # I5 and I11 took for an outcome
    {"invariant": "I5", "name": "F6: an access extension reviewed after the erasure silence closes the erasure "
     "silence pack and leaves a stale access pack as the only open task", "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION[:-1] + [("time", 15), ("run_real",), ("time", 33), ("run_real",), ("time", 15),
                                           ("run_real",), ("review", 0, "extension"), ("run_real",)],
     "draft": False},
    # C1 (commutation): the extension notice reviewed on arrival and reviewed after the access silence escalated leave
    # the same open obligations (FIX98): no ready pack, no letter waiting.  With the erasure letter already SENT (the
    # events of F6) the late review keeps that letter and its own silence, which a review on arrival would never have
    # sent: sent letters stay, so those events are not a commutation case
    {"invariant": "C1", "name": "C1: reviewing the extension notice late and on arrival leave different open "
     "obligations", "brokers": ["pt-people"],
     "events": _EXT_THEN_ESCALATION + [("run_real",), ("review", 0, "extension"), ("run_real",), ("time", 3),
                                       ("run_real",)],
     "draft": True},
    # E2 (FIX81 neighbour): a letter by hand (objection_dm) goes out between the access request and its reminder; a
    # data reply tied to the case by its Subject arrives after the reminder.  The reply effect takes it for the
    # answer to the access request, and the deadline reads it as the answer to nobody
    {"invariant": "I18", "name": "E2: a data reply the effect reads as the answer to the access request counts "
     "for nobody in the deadline", "brokers": ["pt-people"],
     "events": [("run_real",), ("reply", 0, "use_form"), ("run_real",), ("tasks_letter", 0), ("run_real",),
                ("time", 34), ("run_real",), ("reply", 0, "data_provided", "ref"), ("run_real",)],
     "draft": False},
    # B3/F4 (FIX85): the person files the pack, the erasure deadline passes unanswered (read as missed), and the person
    # then closes the filed case; the close cancels the deadline row and the same deadline now reads "cancelled"
    {"invariant": "I19", "name": "B3: closing a filed case after a deadline passed turns the missed deadline into "
     "a cancelled one", "brokers": ["pt-people"],
     "events": _ESCALATE + [("complaint_filed", 0), ("time", 40), ("run_real",), ("close", 0), ("run_real",)],
     "draft": False},
]

#: Mid-life starts of the round-14 random sequences (``generate(round14=True)``): ``name -> (events, draft,
#: lead broker)``.  The lead is es-lists, which has ONE address, so a hard bounce really leaves the case without one.
ROUND14_STATES = {
    "readdressed": ([("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0), ("run_real",)],
                    False, "es-lists"),
    "extension_after_escalation": ([("run_real",), ("time", 28), ("reply", 0, "extension", "domain"),
                                    ("run_real",), ("time", 6), ("run_real",), ("time", 15), ("run_real",)],
                                   False, "pt-people"),
    "filed_before_extension": ([("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",),
                                ("time", 6), ("run_real",), ("time", 15), ("run_real",), ("file_outside", 0)],
                               False, "pt-people"),
    # FIX91b: the code paths of rounds 13 and 14 that the plain generator reaches in under 2% of the sequences
    # (``KEY_PATHS``): a window re-dated by a late extension (FIX80), a pack filed after the case was closed
    # (FIX84), a filed case closed (FIX85), a data reply to the reminder (FIX86), a silence superseded by an
    # extension (FIX87)
    "redated": ([("run_real",), ("time", 25), ("reply", 0, "extension", "domain"), ("run_real",), ("time", 10),
                 ("run_real",), ("time", 4), ("review", 0, "extension"), ("run_real",)], False, "pt-people"),
    "closed_then_filed": (_ESCALATE + [("close", 0), ("complaint_filed", 0)], False, "pt-people"),
    "filed_then_closed": (_ESCALATE + [("complaint_filed", 0), ("close", 0)], False, "pt-people"),
    "reminder_data": ([("run_real",), ("time", 34), ("run_real",), ("reply_reminder", 0, "data_provided", "linked"),
                       ("run_real",)], False, "pt-people"),
    "gate_cancelled": (SEEDED_STATES["gate_cancelled"][0], False, "pt-people"),
    "extension_reviewed": ([("run_real",), ("time", 28), ("reply", 0, "extension", "domain"), ("run_real",),
                            ("time", 6), ("run_real",), ("time", 15), ("run_real",), ("review", 0, "extension"),
                            ("run_real",)], False, "pt-people"),
    "superseded": (_EXT_THEN_ESCALATION[:-1] + [("time", 15), ("run_real",), ("time", 33), ("run_real",),
                                                ("time", 15), ("run_real",), ("review", 0, "extension"),
                                                ("run_real",)], False, "pt-people"),
}
ROUND14_DOUBLED = ("readdressed",)  # a start that stops at its first finding is drawn twice, to keep its path above 2%
ROUND14_SHARE = 0.6  # of the random sequences of a round-14 run start from one of them (0.25 before FIX91b)
#: Event kinds a round-14 run adds to the random tail (a name and a weight, as ``EVENT_WEIGHTS``).
ROUND14_WEIGHTS = (("hard_bounce", 1), ("new_address", 2), ("reply_readdress", 2), ("file_outside", 1))

#: Round 16 (FIX107, model first): mid-life starts a ``generate(round16=True)`` sequence may begin from, in the shape of
#: ``ROUND14_STATES``.  Without them a readdress letter with an extension on it, and a refused or no_data reply inside
#: the reminder window, are reached by well under 2% of the sequences.  Each is drawn twice in the pool.
ROUND16_STATES = {
    "readdress_extension": ([("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0), ("run_real",),
                             ("reply_readdress", 0, "extension", "linked"), ("run_real",), ("review", 0, "extension"),
                             ("run_real",)], False, "es-lists"),
    "refused_in_window": ([("run_real",), ("time", 34), ("run_real",), ("time", 3),
                           ("reply", 0, "refused", "domain"), ("run_real",)], False, "pt-people"),
    "no_data_in_window": ([("run_real",), ("time", 34), ("run_real",), ("time", 3),
                           ("reply", 0, "no_data", "domain"), ("run_real",)], False, "pt-people"),
    # FIX107b: a timely extension (20 March), then a "moved" reply (22 March): the readdress letter is made after it
    "moved_after_extension": ([("run_real",), ("time", 19), ("reply", 0, "extension", "linked"), ("run_real",),
                               ("review", 0, "extension"), ("run_real",), ("time", 2), ("reply", 0, "moved", "linked"),
                               ("run_real",)], False, "pt-people"),
}

#: Round 16 findings (FIX107, model first), run by ``run(round16=True)`` and read back in ``round16_findings``: dicts as
#: ``ROUND15_FINDINGS`` (``invariant``, ``name``, ``brokers``, ``events``, ``draft``, ``twin``, ``same_second``).  Each
#: fired against the product at 3a2ab90 (the review of round 16) and none does since FIX111;
#: ``test_wp27_model_harness.Round16Findings`` asserts that and they stay as fixed regression sequences.  Since FIX111
#: the checks I24, I25 and the widened twin also run in the random sequences of a round-16 run.  The dates are the model's: A goes out on 1 March, the
#: readdress letter R the same day, an accepted extension on R makes the current date 1 June, the reminder goes on 4 June
#: and its window ends on 18 June.
_READDRESS = [("run_real",), ("hard_bounce", 0), ("run_real",), ("new_address", 0), ("run_real",)]
#: Share of the random sequences of a round-16 run that start from a mid-life state: the pool is wider by the three
#: round-16 starts (twice each), so the older starts need a larger share to stay above 2% (``KEY_PATHS``).
ROUND16_SHARE = 0.8
ROUND16_FINDINGS = [
    # R16-1: the extension notice answers R, not A.  R's reminder window runs out; the silence erasure letter is planned
    # with parent A and the gate reads A's own row as "extended" (the chain has an extension) and cancels it, with the
    # false reason that the date moved to A's ORIGINAL date.  The chain's current date has passed: silence is a ground.
    {"invariant": "I24", "name": "R16-1: an extension on a readdress letter makes the gate cancel a valid silence "
     "erasure letter", "brokers": ["es-lists"], "draft": False, "twin": False, "same_second": False,
     "events": _READDRESS + [("reply_readdress", 0, "extension", "linked"), ("run_real",), ("review", 0, "extension"),
                             ("run_real",), ("time", 95), ("run_real",), ("time", 15), ("run_real",),
                             ("time", 1), ("run_real",)]},
    # R16-2: a refused reply that arrives inside the reminder window (7 April) and is reviewed after the escalation
    # (22 April): the silence pack of the access request stays ready, reviewed on arrival it never exists.
    {"invariant": "C1", "name": "R16-2: a refused reply inside the reminder window, reviewed late and on arrival, leave "
     "different packs", "brokers": ["pt-people"], "draft": False, "twin": True, "same_second": False,
     "events": [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "refused", "domain"),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "refused"), ("run_real",),
                ("time", 3), ("run_real",)]},
    {"invariant": "C1", "name": "R16-2: a no_data reply inside the reminder window, reviewed late and on arrival, leave "
     "different packs", "brokers": ["pt-people"], "draft": False, "twin": True, "same_second": False,
     "events": [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "no_data", "domain"),
                ("run_real",), ("time", 15), ("run_real",), ("review", 0, "no_data"), ("run_real",),
                ("time", 3), ("run_real",)]},
    # 16b-1: a timely extension on the access request (20 March), then a "moved" reply (22 March) whose readdress letter
    # is made AFTER the extension.  The chain's current response date is the extended one (1 June), but the reminder is
    # planned against the readdress letter and goes out on 25 April, saying that the time limit has ended.
    {"invariant": "I25", "name": "16b-1: a readdress letter made after an extension gets a reminder before the extended "
     "date", "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [("run_real",), ("time", 19), ("reply", 0, "extension", "linked"), ("run_real",),
                ("review", 0, "extension"), ("run_real",), ("time", 2), ("reply", 0, "moved", "linked"),
                ("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 31),
                ("run_real",)]},
    # 16b-2: the draft of R15-B is released once and the send run must send it (the release, the run that follows it and
    # the letter on the wire; ``check_i21`` alone counted the row as live once it was planned).
    {"invariant": "I21", "name": "16b-2: one release of a draft after a gate-cancelled erasure letter sends nothing",
     "brokers": ["pt-people"], "draft": False, "twin": False, "same_second": False,
     "events": [event for item in ROUND15_FINDINGS if item["name"].startswith("R15-B") for event in item["events"]]},
]
#: 16b-3 (R16-2 for EVERY substantive class, three moments): a reply to the access request reviewed after the escalation.
#: Reviewed on arrival it leaves no silence pack; reviewed late the access silence pack stays ready.  The first two are
#: the ones above; the others complete the matrix of the review's ``probe15b`` (refused, no_data, erasure_confirmed at three
#: moments each: nine pairs; the three data_provided ones pass since FIX103).
_TWIN_START = {
    "inside the reminder window": [("run_real",), ("time", 34), ("run_real",), ("time", 3)],
    "before the reminder left": [("run_real",), ("time", 33)],
    "in time": [("run_real",), ("time", 20)],
}
_TWIN_MIDDLE = {
    "inside the reminder window": [],
    "before the reminder left": [("time", 1), ("run_real",)],
    "in time": [("time", 14), ("run_real",)],
}
for _where in _TWIN_START:
    for _reply_class, _outcome in (("refused", "refused"), ("no_data", "no_data"),
                                   ("claimed_erased", "erasure_confirmed")):
        if _where == "inside the reminder window" and _reply_class != "claimed_erased":
            continue  # the first two are listed above
        ROUND16_FINDINGS.append({
            "invariant": "C1", "brokers": ["pt-people"], "draft": False, "twin": True, "same_second": False,
            "name": f"R16-2b: a {_outcome} reply {_where}, reviewed late and on arrival, leave different packs",
            "events": (_TWIN_START[_where] + [("reply", 0, _reply_class, "domain"), ("run_real",)] + _TWIN_MIDDLE[_where]
                       + [("time", 15), ("run_real",), ("review", 0, _outcome), ("run_real",), ("time", 3),
                          ("run_real",)])})

#: Round 17 (FIX112, model first): mid-life starts a ``generate(round17=True)`` sequence may begin from, in the shape of
#: ``ROUND16_STATES``; each builds the path of ``PATH_SQL17`` it is named for.  Drawn once each (the pool is wide already).
ROUND17_STATES = {
    "moved_reply_early": ([("run_real",), ("time", 5), ("reply", 0, "moved", "linked"), ("run_real",)], False, "pt-people"),
    "erasure_substantive_reply": ([("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 33),
                                   ("run_real",), ("time", 3), ("reply_erasure", 0, "claimed_erased", "domain"),
                                   ("run_real",)], False, "pt-people"),
    "reply_after_window": ([("run_real",), ("time", 34), ("run_real",), ("time", 15),
                            ("reply", 0, "data_provided", "linked"), ("run_real",)], False, "pt-people"),
}

#: Round 17 findings (FIX112, model first), run by ``run(round17=True)`` and read back in ``round17_findings``: dicts as
#: ``ROUND16_FINDINGS``.  Each FIRED against the product at d387319 (the review of round 17); the fixes (FIX113 to FIX115)
#: flipped them and FIX116 made the checks I26 and I27 and the all-silence-packs twin judged in every random
#: sequence; these stay as fixed regression sequences.
#: The dates are the model's: the access letter goes out on 1 March (response date 1 April, grace to 4 April).
_R17 = {"brokers": ["pt-people"], "draft": False, "same_second": False}
ROUND17_FINDINGS = [
    # R17-1: a "moved" auto-reply 4, 5 or 6 days after the access letter makes a readdress letter whose own date (5, 6 or 7
    # April) is later than the access letter's; the run that follows both dates sends a reminder for the access letter AND
    # one for the readdress letter: two reminders for one request on one day.
    dict(_R17, invariant="I26", twin=False, name=f"R17-1: a moved reply on {day} March gives two reminders to one chain",
         events=[("run_real",), ("time", gap), ("reply", 0, "moved", "linked"), ("run_real",), ("time", 34),
                 ("run_real",)])
    for day, gap in (("5", 4), ("6", 5), ("7", 6))
] + [
    # R17-1, with an extension: the timely extension (20 March) moves the access letter's date to 1 June, then a moved reply
    # on 7 May makes a readdress letter due 6 June; both letters get a reminder after the chain's date.
    dict(_R17, invariant="I26", twin=False, name="R17-1: a moved reply on 7 May after an extension gives two reminders",
         events=[("run_real",), ("time", 19), ("reply", 0, "extension", "linked"), ("run_real",),
                 ("review", 0, "extension"), ("run_real",), ("time", 48), ("reply", 0, "moved", "linked"),
                 ("run_real",), ("time", 34), ("run_real",), ("time", 5), ("run_real",)]),
]
#: R17-2: a substantive reply to the ERASURE letter, reviewed after the escalation, in every class and at two moments
#: (inside the erasure letter's reminder window, and before its date).
#: Reviewed on arrival the erasure window is met and no pack exists; reviewed late the pack of the erasure silence stays
#: ready next to the closed case ("refused": next to a second ready pack that contradicts it).
_R17_ERASURE_START = {
    "inside the reminder window": [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 33),
                                   ("run_real",), ("time", 3)],
    # before the erasure date: reviewed on arrival the reply meets it and no erasure reminder goes (the late run sends one)
    "in time": [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 21)],
}
_R17_ERASURE_MIDDLE = {"inside the reminder window": [], "in time": [("time", 14), ("run_real",)]}
for _where in _R17_ERASURE_START:
    for _reply_class, _outcome in (("claimed_erased", "erasure_confirmed"), ("no_data", "no_data"), ("refused", "refused")):
        ROUND17_FINDINGS.append(dict(
            _R17, invariant="C1", twin=True,
            name=f"R17-2: a {_outcome} reply to the erasure letter {_where}, reviewed late and on arrival, leave different packs",
            events=(_R17_ERASURE_START[_where] + [("reply_erasure", 0, _reply_class, "domain"), ("run_real",)]
                    + _R17_ERASURE_MIDDLE[_where] + [("time", 15), ("run_real",), ("review", 0, _outcome), ("run_real",),
                                                    ("time", 3), ("run_real",)])))
ROUND17_FINDINGS += [
    # minor 3: the reply (19 April) comes the day after the window's last day (18 April) and before the next daily run; the
    # run reads it first, takes the silence for answered late and cancels the window, which no later check reads
    dict(_R17, invariant="I27", twin=False, name="R17-3: a reply the day after the window's last day leaves the window missed",
         events=[("run_real",), ("time", 34), ("run_real",), ("time", 15), ("reply", 0, "data_provided", "linked"),
                 ("run_real",), ("time", 3), ("run_real",)]),
]

#: Round 18 (FIX118, model first): mid-life starts a ``generate(round18=True)`` sequence may begin from, in the shape of
#: ``ROUND17_STATES``; each builds the path of ``PATH_SQL18`` it is named for.  Drawn once each.
_R18_START = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 33), ("run_real",),
              ("time", 3)]  # the erasure letter's reminder has gone (25 May), its window runs to 5 June
_R18_FORM = [("run_real",), ("time", 34), ("run_real",), ("time", 3), ("reply", 0, "use_form", "linked"),
             ("run_real",), ("form_done", "submitted")]  # the reminder went on 4 April; the form is sent on 7 April
ROUND18_STATES = {
    "resubmit_after_reminder": (_R18_FORM, False, "pt-people"),
    "access_reply_in_erasure_window": (_R18_START + [("reply", 0, "claimed_erased", "linked"), ("run_real",)], False,
                                       "pt-people"),
    "answer_read_after_window": (_R18_START + [("reply_erasure", 0, "no_data", "ref"), ("time", 12), ("run_real",)],
                                 False, "pt-people"),
}

#: Round 18 findings (FIX118, model first), run by ``run(round18=True)`` and read back in ``round18_findings``: dicts as
#: ``ROUND17_FINDINGS``.  Each FIRES against the product at 19aa8f0 (the review of round 18) except the one named in
#: ``ROUND18_QUIET``.  FIX119 to FIX122 flipped them; the I9 case of G is read with the chain of the request (see ``_reply_days``).  Since FIX122 the check I28 is in the random tier.
#: Dates are the model's: the access letter goes out on 1 March; its reminder on 4 April (window to 18 April).
_R18 = {"brokers": ["pt-people"], "draft": False, "same_second": False}
ROUND18_FINDINGS = [
    # A: a form resubmitted after the reminder went out opens a new response date; the window ended before it, and the one
    # reminder per chain per missed date (R17-1) was already used up for the first date: the new date goes missed unchased
    dict(_R18, invariant="I28", twin=False, name=f"R18-A: a form resubmitted {gap} days after the reminder leaves the new "
         f"date missed with nothing sent",
         events=[("run_real",), ("time", 34), ("run_real",), ("time", gap), ("reply", 0, "use_form", "linked"),
                 ("run_real",), ("form_done", "submitted"), ("time", 15 - gap), ("run_real",)])
    for gap in (3, 10)
] + [
    # B: a reply threaded on the ACCESS letter that arrives inside the ERASURE letter's reminder window, reviewed after the
    # escalation; reviewed on arrival the erasure silence never gets a pack
    dict(_R18, invariant="C1", twin=True,
         name=f"R18-B: a reply of class {out} threaded on the access letter in the erasure window, reviewed late and on arrival, "
              f"leave different packs",
         events=_R18_START + [("reply", 0, cls, "linked"), ("run_real",), ("time", 15), ("run_real",),
                              ("review", 0, out), ("run_real",), ("time", 3), ("run_real",)])
    for cls, out in (("claimed_erased", "erasure_confirmed"), ("refused", "refused"), ("no_data", "no_data"))
] + [
    dict(_R18, invariant="C1", twin=True,
         name=f"R18-B: an erasure_confirmed reply threaded on the access letter before the erasure date, reviewed late "
              f"and on arrival, leave different obligations",
         events=[("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",), ("time", 3),
                 ("reply", 0, "claimed_erased", "linked"), ("run_real",), ("time", 30), ("run_real",), ("time", 15),
                 ("run_real",), ("review", 0, "erasure_confirmed"), ("run_real",), ("time", 3), ("run_real",)]),
    # C: the closed-case branch of the escalation run: a no_data answer read on the day the window has ended closes the case,
    # and the window must read missed (I27), not cancelled (seed 917185 of the long tier)
    dict(_R18, brokers=["uk-search", "pt-people", "de-adr"], invariant="I27", twin=False,
         name=f"R18-C: a no_data reply read after the window's last day closes the case and cancels the window",
         events=[("run_real",), ("time", 31), ("time", 21), ("run_real",), ("reply", 0, "no_data", "ref")]),
    dict(_R18, invariant="I27", twin=False,
         name=f"R18-C: a no_data reply to the erasure letter read after the window's last day cancels the window",
         events=_R18_START + [("reply_erasure", 0, "no_data", "ref"), ("time", 12), ("run_real",)]),
    # G (found by the round-17 review, there before): a stage that says erasure_queued with no erasure letter behind it (I16),
    # and a silence_erasure pack that says BR-02 was met when a reply to another request arrived (I9; the sentence is read with the chain of the request)
    dict(_R18, brokers=["pt-people", "uk-search"], invariant="I16", twin=False,
         name="R18-G: erasure_queued with no erasure letter after a mailbox failure and two linked replies",  # fixed in FIX122
         events=[("run_real",), ("mailbox_down", 0), ("reply", 0, "data_provided", "linked"), ("run_real",),
                 ("reply", 0, "moved", "linked"), ("run_real",)]),
    dict(_R18, brokers=["pt-people", "tempfail"], invariant="I9", twin=False,
         name=f"R18-G: a silence_erasure pack says the response date was met after a reply to another request",
         events=[("run_real",), ("reply", 0, "moved", "linked"), ("reply", 2, "data_provided", "ref")]),
]
#: Names of the round-18 sequences that do NOT fire at 19aa8f0, by their starting words: the model reads a linked no_data reply
#: as answered on arrival (it needs no review), so there is no late review to compare with its twin.  That is a weak
#: sequence, not a correct product (FIX120): forced to need review, a no_data reply threaded on the access letter left the
#: erasure silence pack too; the cell is covered by ``TestSilencePackByItsGround`` (``test_wp13_followup``), which makes the
#: reply wait for review itself, for every reply class and every letter kind.
ROUND18_QUIET = ("R18-B: a reply of class no_data",)

#: FIX125: seeds of the long tier that found a round-18 finding, each run as a one-sequence range (``--seeds 1 --base-seed N``,
#: the ``f122_*`` logs): 79 (base 1, depth 25: I9), 917103 (I26, fixed in FIX122) and 917185 (I27, FIX120).
#: ``python tests/model_invariants.py --long-seeds`` runs them and exits 1 on any violation.
LONG_TIER_SEEDS = (79, 917103, 917185)

#: The reply classes the model can make arrive, by the class the classifier gives them, with no review (``round19_cells``);
#: the review outcomes of ``REVIEW_OUTCOMES`` (a ``claimed_erased`` reply waits for review and is reviewed as that class);
#: and the classes with no way to reach the table (a second ``moved`` reply plans another readdress letter, and no
#: fixture reads as ``verify_link``).
REPLY_DIRECT = {"auto_reply": "other", "bounce": "bounce", "data_provided": "data_provided", "id_request": "id_request",
                "more_info_request": "more_info", "no_data": "no_data", "use_form": "use_form"}
REPLY_NO_PATH = ("moved", "verify_link")

#: FIX126 (round 19, flipped in FIX129; findings 1 to 3 and minors 4a, 4b).  The sequences each fired on the product at
#: 13e2f7a, judged by ``invariant`` alone; a ``twin`` is the same case with nothing wrong in it, and the end states
#: (``end_signature``) of the two must be equal.  Since FIX129 each reads clean on the product.
_ERASURE19 = [("run_real",), ("time", 34), ("run_real",), ("time", 15), ("run_real",)]
_R19 = {"brokers": ["pt-people"], "draft": False, "same_second": False, "twin_events": None}
ROUND19_FINDINGS = [
    # 2: a readdress letter that may have left (send_unknown) is left alone by a later reply; was_sent and not_sent stay legal
    dict(_R19, invariant="I29", name="R19-2: a send_unknown readdress letter is left alone by a later reply, was_sent is refused",
         events=[("run_real",), ("reply", 0, "moved", "linked"), ("run_real",), ("interrupt", 0, "readdress"),
                 ("reply", 0, "data_provided", "linked"), ("run_real",), ("unknown_confirm", 0, "was_sent")]),
    # 2: a reply In-Reply-To the readdress letter proves it left; the letter stays without a sent_at
    dict(_R19, invariant="I29", name="R19-2: a reply to a send_unknown readdress letter does not prove it left",
         events=[("run_real",), ("reply", 0, "moved", "linked"), ("run_real",), ("interrupt", 0, "readdress"),
                 ("reply_readdress", 0, "data_provided", "linked"), ("run_real",), ("unknown_confirm", 0, "was_sent")]),
    # 2: the same for the reminder that follows a readdress letter (a review class that does not close the case)
    dict(_R19, invariant="I29", name="R19-2: a send_unknown reminder is left alone by a later review, was_sent is refused",
         events=[("run_real",), ("mailbox_down", 0), ("reply", 0, "moved", "linked"), ("reply", 0, "claimed_erased", "linked"),
                 ("run_real",), ("time", 35), ("run_real",), ("send_unknown", 0), ("review", 0, "data_provided"),
                 ("run_real",), ("unknown_confirm", 0, "was_sent")]),
    # 3: a refused reply on the access letter waits for review; the erasure letter goes; the person reviews it after the
    # erasure silence escalated; the erasure silence pack is withdrawn (a reply before the letter cannot answer it)
    dict(_R19, invariant="I30", name="R19-3: a refused reply from before the erasure letter, reviewed late, withdraws "
         "the erasure silence pack",
         events=[("run_real",), ("reply", 0, "claimed_erased", "linked"), ("run_real",), ("time", 34), ("run_real",),
                 ("time", 15), ("run_real",), ("time", 35), ("run_real",), ("time", 35), ("run_real",),
                 ("review", 0, "refused"), ("run_real",), ("time", 3), ("run_real",)],
         twin_events=[("run_real",), ("reply", 0, "claimed_erased", "linked"), ("run_real",), ("time", 34), ("run_real",),
                      ("time", 15), ("run_real",), ("review", 0, "refused"), ("run_real",), ("time", 35), ("run_real",),
                      ("time", 35), ("run_real",), ("time", 3), ("run_real",)]),
]

#: The letters of the widened table (4b): the kind of the letter a ``moved`` reply is threaded on (the readdress letter
#: repeats that letter), and the events that make one SENT letter of the kind.
_IDWALL19 = [("run_real",), ("reply", 0, "id_request", "linked"), ("run_real",), ("more_info_done", 0, "answered_by_human"),
             ("run_real",)]
_DM19 = [("run_real",), ("reply", 0, "use_form", "linked"), ("run_real",)]
ROUND19_LETTERS = {
    "access": [("run_real",)],
    "reminder": [("run_real",), ("time", 34), ("run_real",)],
    "erasure_objection": _ERASURE19,
    "readdress": [("run_real",), ("reply", 0, "moved", "linked"), ("run_real",)],
    "id_wall_reply": _IDWALL19,
    "objection_dm": _DM19 + [("tasks_letter", 0), ("run_real",)],
    "withdraw_consent": _DM19 + [("tasks_letter", 0, "withdraw_consent"), ("run_real",)],
}
ROUND19_TIMINGS = ("before_root", "before_letter", "after_letter")
ROUND19_VARIANTS = ("arrival", "late", "reclass", "twice", "send_unknown")


def round19_kinds() -> list[str]:
    """The letter kinds of the code: the two requests, every follow-up kind and the kinds ``tasks letter`` makes."""
    return sorted({"access", "erasure_objection"} | set(FOLLOW_UP_KINDS) | set(tasks.LETTER_KINDS))


def _letter_event(letter: str, cls: str) -> tuple:
    """A reply of the fixture class *cls* threaded on the first sent letter of kind *letter*."""
    return ("reply", 0, cls, "linked") if letter == "access" else ("reply_letter", 0, cls, "linked", letter)


def round19_cells(classes, substantive, kinds) -> list[dict]:
    """The widened table of FIX126 (round 19, minor 4b): reply class x letter kind x reply day relative to each letter x
    variant, as ``{name, cls, kind, timing, variant, events}``, generated from the classifier's class list *classes* and the
    code's letter kinds *kinds*.  A class or kind with no path here fails until the table handles it.

    Timing ``before_root``: the reply is threaded on the access letter and recorded before the letter of *kind* left
    (it waits for review, so that letter goes); ``before_letter``: it is recorded with the ``moved`` reply, before the
    readdress letter leaves; ``after_letter``: after that letter left.  Variants: ``arrival`` (a class the classifier gives
    at once, or a review done at once), ``late`` (a ``claimed_erased`` reply reviewed as the class three days later),
    ``reclass`` (counted on arrival, then corrected to ``acknowledged``), ``twice`` (the reply comes on two days) and
    ``send_unknown`` (the readdress letter was interrupted before the reply).  ``substantive`` is the answering classes; a
    cell judges the same thing whatever the class: what the product decides follows from the replies it holds now."""
    bad_classes = sorted(set(classes) - set(REPLY_DIRECT) - set(REVIEW_OUTCOMES) - set(REPLY_NO_PATH))
    bad_kinds = sorted(set(kinds) - set(ROUND19_LETTERS))
    if bad_classes or bad_kinds:
        raise ValueError(f"the round-19 table has no path for the reply class(es) {bad_classes} and letter kind(s) {bad_kinds}")
    cells = []
    for letter in sorted(kinds):
        base = ROUND19_LETTERS[letter]
        moved = _letter_event(letter, "moved")
        interrupt = ("interrupt", 0, "readdress") if letter in ("access", "reminder", "erasure_objection", "readdress") \
            else ("send_unknown", 0)  # these letters are drafted, not sent: the interruption hits the draft
        for cls in sorted(classes):
            if cls in REPLY_NO_PATH:
                continue
            direct, reviewed = cls in REPLY_DIRECT, cls in REVIEW_OUTCOMES
            arrive = _letter_event(letter, REPLY_DIRECT[cls]) if direct else _letter_event(letter, "claimed_erased")
            reviews = [] if direct else [("review", 0, cls)]
            for timing in ROUND19_TIMINGS:
                if timing == "before_root" and letter == "access":
                    continue  # nothing comes before the access letter
                if timing == "before_root":
                    head = [base[0], ("reply", 0, "claimed_erased", "linked")] + base[1:] + [moved, ("run_real",)]
                    tails = {"late": [("time", 3), ("run_real",), ("review", 0, cls), ("run_real",)]} if reviewed else {}
                elif timing == "before_letter":
                    head = base + [moved, arrive, ("run_real",)]
                    tails = {"arrival": [("time", 3), ("run_real",)] if direct else reviews + [("time", 3), ("run_real",)]}
                    if reviewed:
                        tails["late"] = [("time", 3), ("run_real",)] + reviews + [("run_real",)]
                    if direct and cls in substantive:
                        tails["reclass"] = [("reclassify", 0, "acknowledged"), ("time", 3), ("run_real",)]
                    if direct:
                        tails["twice"] = [("time", 1), ("reply", 0, REPLY_DIRECT[cls], "linked") if letter == "access"
                                          else _letter_event(letter, REPLY_DIRECT[cls]), ("run_real",)]
                else:
                    head = base + [moved, ("run_real",)]
                    tails = {"arrival": [arrive, ("run_real",)] + reviews + ([("run_real",)] if reviews else [])}
                    if reviewed:
                        tails["late"] = [arrive, ("run_real",), ("time", 3), ("run_real",)] + reviews + [("run_real",)]
                    if direct and cls in substantive:
                        tails["reclass"] = [arrive, ("run_real",), ("reclassify", 0, "acknowledged"), ("run_real",)]
                    if direct:
                        tails["twice"] = [arrive, ("run_real",), ("time", 1), arrive, ("run_real",)]
                    tails["send_unknown"] = [interrupt, arrive, ("run_real",)] + reviews + [("unknown_confirm", 0, "was_sent")]
                for variant, tail in tails.items():
                    cells.append(dict(name=f"{cls} on {letter}, {timing}, {variant}", cls=cls, kind=letter, timing=timing,
                                      variant=variant, events=head + tail))
    return cells


#: The paths the round-19 findings need, judged only in a run made with ``round19=True``; each has a mid-life start the
#: random sequences may begin from (``ROUND19_STATES``), as the earlier rounds do.
KEY_PATHS19 = ("send_unknown_letter_left", "reply_before_erasure_letter", "readdress_on_erasure_chain")
PATH_SQL19 = {
    # item 2: a readdress letter or reminder that was handed to the mailbox and has no sent_at
    "send_unknown_letter_left":
        "SELECT 1 FROM requests r JOIN messages o ON o.request_id = r.id AND o.direction = 'out' AND o.dry_run = 0 "
        "WHERE r.kind IN ('readdress', 'reminder') AND r.sent_at IS NULL AND r.state IN ('send_unknown', 'cancelled')",
    # item 3: a reply to the case that is on file from before the erasure letter left
    "reply_before_erasure_letter":
        "SELECT 1 FROM messages m JOIN requests e ON e.case_id = m.case_id AND e.kind = 'erasure_objection' "
        "AND e.sent_at IS NOT NULL WHERE m.direction = 'in' AND m.classification IN ('refused', 'no_data', "
        "'claimed_erased', 'erasure_confirmed', 'data_provided') AND m.received_at < e.sent_at",
    # item 1: a readdress letter that repeats the ERASURE letter
    "readdress_on_erasure_chain":
        "SELECT 1 FROM requests r JOIN requests e ON e.ref = r.parent_ref AND e.case_id = r.case_id "
        "WHERE r.kind = 'readdress' AND e.kind = 'erasure_objection'",
}
#: A class corrected by ``classify set`` is not drawn here: the model's own I18 fires on the product at 13e2f7a the moment
#: the person corrects a counted reply (the same defect as finding 1), and the random tier must stay clean.
ROUND19_STATES = {
    "send_unknown_letter_left": ([("run_real",), ("reply", 0, "moved", "linked"), ("run_real",),
                                  ("interrupt", 0, "readdress")], False, "pt-people"),
    "reply_before_erasure_letter": ([("run_real",), ("reply", 0, "claimed_erased", "linked"), ("run_real",), ("time", 34),
                                     ("run_real",), ("time", 15), ("run_real",)], False, "pt-people"),
    # R45 (rule 1): the erasure letter of this start is planned on a DATA reply, not on silence, so its readdress still
    # goes; the program no longer re-sends an erasure letter planned on silence to a new address by itself (I34)
    "readdress_on_erasure_chain": ([("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",),
                                    ("reply_erasure", 0, "moved", "linked"), ("run_real",)], False, "pt-people"),
}

#: FIX131 (round 20, model first; flipped in FIX132).  Finding B-1: a corrected reply class left a response row
#: stored ``met`` (or ``open``) for ever.  Each sequence fired on the product of a62aaf9, judged by ``invariant`` alone
#: (``judge_round19`` with ``round20``); a ``twin`` is the same case with the corrected class from the start, and the end
#: states of the two must be equal.  Dates are the model's: the access letter goes out on 1 March (due 1 April), the
#: erasure letter on 19 April.  FIX132 derives the row's state from the current classes: none fires now.
_SIX20 = [("run_real",), ("time", 6)]
ROUND20_FINDINGS = [
    dict(_R19, invariant="I31", name="R20-B: a data reply on the access letter corrected to acknowledged by classify set "
         "leaves the response row met",
         events=_SIX20 + [("reply", 0, "data_provided", "linked"), ("run_real",), ("reclassify", 0, "acknowledged"),
                          ("run_real",)],
         twin_events=[]),  # no twin: the data reply planned the erasure letter, which a later class cannot undo
    dict(_R19, invariant="I31", name="R20-B: the erasure_data review task of the erasure letter answered acknowledged "
         "leaves the response row met",
         events=_ERASURE19 + [("reply_erasure", 0, "data_provided", "linked"), ("run_real",),
                              ("review", 0, "acknowledged"), ("run_real",)],
         twin_events=_ERASURE19 + [("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",)]),
    dict(_R19, invariant="I31", name="R20-B: an erasure_data review answered data_provided, then corrected to "
         "acknowledged by classify set, leaves the response row met",
         events=_ERASURE19 + [("reply_erasure", 0, "data_provided", "linked"), ("run_real",),
                              ("review", 0, "data_provided"), ("run_real",), ("reclassify", 0, "acknowledged"),
                              ("run_real",)],
         twin_events=_ERASURE19 + [("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",)]),
    # the whole case: data on the access letter (the reminder never goes), data on the erasure letter, both corrected
    dict(_R19, invariant="I5", name="R20-B: data on the access and the erasure letter, the erasure_data review answered "
         "acknowledged: the case is silent",
         events=_SIX20 + [("reply", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                          ("reply_erasure", 0, "data_provided", "linked"), ("run_real",),
                          ("review", 0, "acknowledged"), ("run_real",)],
         twin_events=_SIX20 + [("reply", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                               ("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",)]),
    dict(_R19, invariant="I31", name="R20-B: the same case: the response row of the erasure letter stays met",
         events=_SIX20 + [("reply", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                          ("reply_erasure", 0, "data_provided", "linked"), ("run_real",),
                          ("review", 0, "acknowledged"), ("run_real",)],
         twin_events=_SIX20 + [("reply", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                               ("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",)]),
]

#: The other direction and the missed row, which the product at a62aaf9 already gets right as far as the ROW goes (the
#: row follows the current class after the next run): they stay clean, and FIX132 must not break them.  No twin: a class
#: set by hand after arrival plans none of the letters the same class plans on arrival, which is no part of B-1.
ROUND20_QUIET = [
    dict(_R19, invariant="I31", name="R20-B: an auto reply on the access letter corrected to data_provided by classify "
         "set: the response row reads met",
         events=_SIX20 + [("reply", 0, "other", "linked"), ("run_real",), ("reclassify", 0, "data_provided", "auto_reply"),
                          ("run_real",)]),
    dict(_R19, invariant="I31", name="R20-B: an auto reply on the erasure letter corrected to data_provided by classify "
         "set: the response row reads met",
         events=_ERASURE19 + [("reply_erasure", 0, "other", "linked"), ("run_real",),
                              ("reclassify", 0, "data_provided", "auto_reply"), ("run_real",)]),
    # a missed row stays missed: the reply comes after the last day, and the person then corrects its class
    dict(_R19, invariant="I31", name="R20-B: a data reply after the response date, corrected to acknowledged: the "
         "missed row stays missed",
         events=[("run_real",), ("time", 34), ("run_real",), ("reply", 0, "data_provided", "linked"), ("run_real",),
                 ("reclassify", 0, "acknowledged"), ("run_real",)]),
]

#: The path the round-20 finding needs, read in a run made with ``round19=True``: a reply whose class the PERSON set (the
#: ``human`` rule id, by a review or by ``classify set``) to a class that does not answer, in a case that has a response
#: row.  The random tier starts from the benign sibling of the finding (a reply waiting for review, answered
#: ``acknowledged``: nothing was counted first) because a counted reply that is then corrected is the fault itself (I31, I5,
#: I18 fire on it until FIX132) and the random tier must stay clean.
KEY_PATHS20 = ("human_class_on_response_row",)
PATH_SQL20 = {
    "human_class_on_response_row":
        "SELECT 1 FROM messages m JOIN deadlines d ON d.case_id = m.case_id AND d.kind IN ('statutory_response', "
        "'extended_response') WHERE m.direction = 'in' AND m.rule_ids_json LIKE '%human%' AND m.classification NOT IN "
        "('data_provided', 'no_data', 'erasure_confirmed', 'refused')",
}
ROUND20_STATES = {
    "human_class_on_response_row": ([("run_real",), ("time", 6), ("reply", 0, "data_provided", "domain"), ("run_real",),
                                     ("review", 0, "acknowledged"), ("run_real",)], False, "pt-people"),
}

#: FIX134 (round 21, model first).  Finding B-1 again: a class the person changes after a reply was
#: counted leaves a case with nothing pending and no pack.  Each sequence fired on the product of 1a6a35b (I5, or the end
#: state against the twin's); the twin is the same case with the class from the start, and FIX135 made the two end alike.
#: Dates are the model's: the access letter goes out on 1 March, the erasure letter on 7 March (data on the access letter)
#: or on 19 April (silence).
_FULL21 = [("run_real",), ("time", 6), ("reply", 0, "data_provided", "linked"), ("run_real",)]
_REM21 = _FULL21 + [("time", 43), ("run_real",), ("time", 3)]
_TIMELY21 = [("run_real",), ("time", 3), ("run_real",), ("run_real",)]


def _item21(name: str, events: list, twin_events: list) -> dict:
    return dict(_R19, invariant="I5", name="R21-B1: " + name, events=events, twin_events=twin_events)


ROUND21_FINDINGS = [
    # 1: the erasure letter's date went by, the data reply came late, the review answers acknowledged: the missed row has no reminder
    _item21("a data reply to the erasure letter after its date, answered acknowledged by the review: the case is silent "
            "(full_late_reclass)",
            _FULL21 + [("time", 32), ("reply_erasure", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                       ("run_real",), ("review", 0, "acknowledged"), ("run_real",)],
            _FULL21 + [("time", 32), ("reply_erasure", 0, "other", "linked")] + _TIMELY21),
    _item21("the same, the erasure letter sent after a silence (late_data_reclass)",
            _ERASURE19 + [("time", 31), ("reply_erasure", 0, "data_provided", "linked"), ("run_real",), ("time", 3),
                          ("run_real",), ("review", 0, "acknowledged"), ("run_real",)],
            _ERASURE19 + [("time", 31), ("reply_erasure", 0, "other", "linked")] + _TIMELY21),
    # 2: a handled reply corrected to refused never has the refusal applied
    _item21("a data reply to the erasure letter answered refused by the review: the refusal is applied (refuse_reclass)",
            _FULL21 + [("time", 3), ("reply_erasure", 0, "data_provided", "linked"), ("run_real",), ("review", 0, "refused"),
                       ("run_real",)],
            _FULL21 + [("time", 3), ("reply_erasure", 0, "refused", "linked"), ("run_real",), ("run_real",)]),
    # 3: the reply to the erasure reminder inside its window, answered acknowledged: the window stays met
    _item21("a data reply to the erasure reminder inside its window, answered acknowledged by the review: the window "
            "reads open again (window_reclass)",
            _REM21 + [("reply_reminder", 0, "data_provided", "linked"), ("run_real",), ("review", 0, "acknowledged"),
                      ("run_real",)],
            _REM21 + [("reply_reminder", 0, "other", "linked"), ("run_real",), ("run_real",)]),
]

#: FIX135 (round 21, Opus addendum, model first): the reply INSIDE the reminder window, then the class corrected.  A
#: reminder window stored ``met`` stayed met (I31 now reads window rows too) and the erasure silence never got its pack.
#: Each fired at 1a6a35b; the twin is the same case with the class from the start.  ``b1b_access`` has no twin: its reply
#: threads on the access letter after its date, which the model's I18 reads on its own.
_WIN21 = [("run_real",), ("time", 6), ("reply", 0, "data_provided", "linked"), ("run_real",), ("time", 34), ("run_real",),
          ("time", 5)]
ROUND21_WINDOW = [
    dict(_R19, invariant="I31", name="R21-B1b: a data reply to the erasure letter inside the reminder window, answered "
         "acknowledged by the review: the window row reads open again (b1b_full)",
         events=_WIN21 + [("reply_erasure", 0, "data_provided", "linked"), ("run_real",), ("review", 0, "acknowledged"),
                          ("run_real",), ("time", 40), ("run_real",)],
         twin_events=_WIN21 + [("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",), ("time", 40),
                               ("run_real",)]),
    dict(_R19, invariant="I31", name="R21-B1b: the same case, the class set by classify set (b1b_full_cs)",
         events=_WIN21 + [("reply_erasure", 0, "data_provided", "linked"), ("run_real",), ("reclassify", 0, "acknowledged"),
                          ("run_real",), ("time", 40), ("run_real",)],
         twin_events=_WIN21 + [("reply_erasure", 0, "other", "linked"), ("run_real",), ("run_real",), ("time", 40),
                               ("run_real",)]),
    dict(_R19, invariant="I31", name="R21-B1b: the erasure chain without data on the access letter (b1b_erasure)",
         events=_ERASURE19 + [("time", 34), ("run_real",), ("time", 5), ("reply_erasure", 0, "data_provided", "linked"),
                              ("run_real",), ("review", 0, "acknowledged"), ("run_real",), ("time", 40), ("run_real",)],
         twin_events=_ERASURE19 + [("time", 34), ("run_real",), ("time", 5), ("reply_erasure", 0, "other", "linked"),
                                   ("run_real",), ("run_real",), ("time", 40), ("run_real",)]),
]

#: The generated class-change table (FIX134): reply class x class it is changed to x letter kind it is threaded on x
#: timing x how the person changes it.  Timings: ``in_time`` (three days after the letter), ``after_date`` (forty days
#: after it, past its response date) and ``in_window`` (three days after the run that sends the reminder, forty-three days
#: after the letter).  Ways: ``classify_set`` (the ``classify set`` command) and ``review_task`` (``tasks done`` on the open
#: review task, a refused event when the reply opened none).  Judged by ``ROUND21_INVARIANTS`` (``only``).
ROUND21_TIMINGS = ("in_time", "after_date", "in_window")
ROUND21_WAYS = ("classify_set", "review_task")
#: No silent case (I5); no second reminder, erasure letter or letter of a kind (I6, I13, I14); no second live pack (the
#: unique index ``one_live_complaint`` refuses it, so the run stops: R5).
ROUND21_INVARIANTS = ("I5", "I6", "I13", "I14", "R5")


def round21_cells(classes, kinds) -> list[dict]:
    """The class-change table of FIX134 (round 21), as ``{name, cls, to, kind, timing, way, events}``, from the classifier's
    class list *classes* and the code's letter kinds *kinds*; every class other than the one it was changed from is a
    target.  A class or kind with no path here fails until the table handles it."""
    bad_classes = sorted(set(classes) - set(REPLY_DIRECT) - set(REVIEW_OUTCOMES) - set(REPLY_NO_PATH))
    bad_kinds = sorted(set(kinds) - set(ROUND19_LETTERS))
    if bad_classes or bad_kinds:
        raise ValueError(f"the round-21 table has no path for the reply class(es) {bad_classes} and letter kind(s) {bad_kinds}")
    cells = []
    for letter in sorted(kinds):
        base = ROUND19_LETTERS[letter]
        for cls in sorted(set(classes) - set(REPLY_NO_PATH)):
            direct = cls in REPLY_DIRECT
            arrive = _letter_event(letter, REPLY_DIRECT[cls]) if direct else _letter_event(letter, "claimed_erased")
            counted = [arrive, ("run_real",)] + ([] if direct else [("review", 0, cls), ("run_real",)])
            heads = {"in_time": base + [("time", 3)] + counted, "after_date": base + [("time", 40)] + counted,
                     "in_window": base + ([] if letter == "reminder" else [("time", 43), ("run_real",)]) + [("time", 3)]
                     + counted}
            for timing, head in heads.items():
                for to in sorted(classes):
                    if to == cls:
                        continue
                    for way in ROUND21_WAYS:
                        change = [("reclassify", 0, to, cls)] if way == "classify_set" else [("review", 0, to)]
                        cells.append(dict(name=f"{cls} on {letter} changed to {to}, {timing}, {way}", cls=cls, to=to,
                                          kind=letter, timing=timing, way=way, events=head + change + [("run_real",)]))
    return cells


#: FIX137 (round 22, model first; flipped in FIX139).  A class correction on a handled reply re-applies the effects, and
#: they are not safe to apply twice.  Each sequence differs from its twin on e84b0fa in dates, incident counts, packs or
#: letters (``signature22``), or a run cancels a reminder it already cancelled (F3).  The twin is the same case with the
#: class it ends in from the start (or one correction where the finding says so); the end states must be equal.
#: ``O2`` (a refusal corrected to acknowledged keeps its pack), ``O3`` (a closed case never moves) and the stale
#: ``erasure_data`` task after ``classify set`` are known issues and carry no sequence.
_MI22 = [("run_real",), ("time", 3), ("reply", 0, "more_info", "linked"), ("run_real",), ("time", 6),
         ("more_info_done", 0, "answered_by_human"), ("run_real",)]
_EXT22 = [("run_real",), ("time", 6), ("reply", 0, "extension", "linked"), ("run_real",), ("review", 0, "extension"),
          ("run_real",)]
_REF22 = [("run_real",), ("time", 6), ("reply", 0, "refused", "linked"), ("run_real",), ("review", 0, "refused"),
          ("run_real",)]
_ID22 = [("run_real",), ("time", 3), ("reply", 0, "id_request", "linked"), ("run_real",)]
_DM22 = [("run_real",), ("reply", 0, "use_form", "linked"), ("run_real",), ("tasks_letter", 0), ("run_real",), ("time", 5),
         ("reply_letter", 0, "refused", "linked", "objection_dm"), ("run_real",), ("review", 0, "refused"), ("run_real",)]


def _item22(tag: str, name: str, events: list, twin_events, repeat: bool = False) -> dict:
    return dict(_R19, invariant="I5", name=f"R22-{tag}: {name}", events=events, twin_events=twin_events, repeat=repeat)


ROUND22_FINDINGS = [
    _item22("F1", "an id_request corrected away and back gives a second id_wall pack and a second id_demand incident (idflip)",
            _ID22 + [("reclassify", 0, "acknowledged", "id_request"), ("run_real",),
                     ("reclassify", 0, "id_request", "acknowledged"), ("run_real",)],
            _ID22 + [("run_real",), ("run_real",)]),
    _item22("F2", "a more_info_request answered, then corrected to id_request, moves the statutory date (mi_to_id)",
            _MI22 + [("reclassify", 0, "id_request", "more_info_request"), ("run_real",)],
            [("run_real",), ("time", 3), ("reply", 0, "id_request", "linked"), ("run_real",), ("time", 6), ("run_real",),
             ("run_real",)]),
    _item22("F2", "a more_info_request answered, then corrected away and back, takes the pause a second time (miflip)",
            _MI22 + [("reclassify", 0, "acknowledged", "more_info_request"), ("run_real",),
                     ("reclassify", 0, "more_info_request", "acknowledged"), ("run_real",), ("time", 4),
                     ("more_info_done", 0, "answered_by_human"), ("run_real",)],
            _MI22 + [("run_real",), ("run_real",), ("time", 4), ("run_real",)]),
    _item22("F3", "a refusal on a letter of another chain, the access date missed: a run revives and cancels the same "
            "reminder every time (dmref)",
            _DM22 + [("time", 30), ("run_real",), ("time", 1), ("run_real",), ("time", 1), ("run_real",), ("time", 1),
                     ("run_real",)],
            None, repeat=True),
    _item22("F4", "a refusal corrected away and back records the refusal incident twice (refflip)",
            _REF22 + [("reclassify", 0, "acknowledged", "refused"), ("run_real",),
                      ("reclassify", 0, "refused", "acknowledged"), ("run_real",)],
            _REF22 + [("run_real",), ("run_real",)]),
    _item22("F4", "an extension reviewed late and corrected away and back writes a second extended_response row "
            "(extflip_late)",
            [("run_real",), ("time", 6), ("reply", 0, "other", "linked"), ("run_real",), ("time", 30), ("run_real",),
             ("reclassify", 0, "extension", "auto_reply"), ("run_real",), ("reclassify", 0, "acknowledged", "extension"),
             ("run_real",), ("reclassify", 0, "extension", "acknowledged"), ("run_real",)],
            [("run_real",), ("time", 6), ("reply", 0, "other", "linked"), ("run_real",), ("time", 30), ("run_real",),
             ("reclassify", 0, "extension", "auto_reply"), ("run_real",), ("run_real",), ("run_real",)]),
    _item22("O1", "an extension corrected to acknowledged keeps the extended row, so the reminder goes out late "
            "(extone)",
            _EXT22 + [("reclassify", 0, "acknowledged", "extension"), ("run_real",)],
            [("run_real",), ("time", 6), ("reply", 0, "other", "linked"), ("run_real",), ("run_real",), ("run_real",)]),
]

#: The class-change sweep of round 22 (FIX137): the table of ``round21_cells``, widened.  A cell holds one change or two
#: (``ROUND22_MAX_CHANGES``), from every class including ``moved`` and ``verify_link``; the first change is made by the
#: ``classify set`` command or by answering the review task, every later one by ``classify set`` (the review task is done
#: by then).  It is judged against its on-arrival twin (the class it ends in, from the start) for the due dates, the
#: incident counts and the packs (``ROUND22_SWEEP_KEYS``), and by the invariants of ``ROUND21_INVARIANTS``.
ROUND22_MAX_CHANGES = 2
ROUND22_SWEEP_KEYS = ("dl", "inc", "packs", "stage")
#: FIX138: a sweep cell runs on after the change, as the person's days go by (the case ends where its twin ends).
ROUND22_FORWARD = [("time", 60), ("run_real",), ("time", 60), ("run_real",)]
ROUND22_ALL_KEYS = ("dl", "inc", "packs", "letters")
REPLY_DIRECT22 = dict(REPLY_DIRECT, moved="moved")  # a ``moved`` reply arrives as it is; ``verify_link`` is set by review


def _cell_head22(letter: str, cls: str, timing: str) -> list:
    """The events up to and including the run that counts a reply of class *cls* on a letter of kind *letter*."""
    base = ROUND19_LETTERS[letter]
    direct = cls in REPLY_DIRECT22
    arrive = _letter_event(letter, REPLY_DIRECT22[cls]) if direct else _letter_event(letter, "claimed_erased")
    counted = [arrive, ("run_real",)] + ([] if direct else [("review", 0, cls), ("run_real",)])
    pause = {"in_time": [("time", 3)], "after_date": [("time", 40)],
             "in_window": ([] if letter == "reminder" else [("time", 43), ("run_real",)]) + [("time", 3)]}[timing]
    return base + pause + counted


def round22_cells(classes, kinds, max_changes: int = ROUND22_MAX_CHANGES):
    """The sweep of FIX137 (round 22), a generator of ``{name, cls, to, chain, kind, timing, ways, events, twin_events}``
    from the classifier's class list *classes* and the code's letter kinds *kinds*.  *chain* is the classes the reply goes
    through after the first (the last is *to*; it may equal *cls*).  A class or letter kind with no path here fails, when
    the function is called, until the table handles it."""
    bad_classes = sorted(set(classes) - set(REPLY_DIRECT22) - set(REVIEW_OUTCOMES) - {"verify_link"})
    bad_kinds = sorted(set(kinds) - set(ROUND19_LETTERS))
    if bad_classes or bad_kinds:
        raise ValueError(f"the round-22 sweep has no path for the reply class(es) {bad_classes} and letter kind(s) {bad_kinds}")
    return _cells22(sorted(classes), sorted(kinds), max_changes)


def _cells22(classes: list, kinds: list, max_changes: int):
    def chains(now: str, left: int):
        for to in classes:
            if to != now:
                yield [to]
                if left > 1:
                    for rest in chains(to, left - 1):
                        yield [to] + rest
    for letter in kinds:
        for cls in classes:
            for timing in ROUND21_TIMINGS:
                head = _cell_head22(letter, cls, timing)
                for chain in chains(cls, max_changes):
                    for first in ROUND21_WAYS:
                        change, now = [], cls
                        for index, to in enumerate(chain):
                            if index == 0 and first == "review_task":
                                change += [("review", 0, to), ("run_real",)]
                            else:
                                change += [("reclassify", 0, to, now), ("run_real",)]
                            now = to
                        twin = _cell_head22(letter, chain[-1], timing) + [("run_real",)] * len(chain)
                        yield dict(name=f"{cls} on {letter} changed to {' then '.join(chain)}, {timing}, {first}",
                                   cls=cls, to=chain[-1], chain=chain, kind=letter, timing=timing, ways=first,
                                   events=head + change, twin_events=twin)


# ---------------------------------------------------------------------------
# Generating a sequence
# ---------------------------------------------------------------------------


def _set_mailboxes(conn, broker_id, local: str, domain: str) -> None:
    """R31 (part 3.1): give every privacy_email and dpo_email row of *broker_id* a local part holding *local* at *domain*.

    FakeSMTP reads only whether the local part holds "tempfail" or "bounce", so every row of a kind gets its own value: the
    first row of a kind (lowest id) gets ``local@domain``, a later row of the same kind ``local-<id>@domain``.  One UPDATE of
    every row to one value broke UNIQUE(broker_id, kind, value) when a broker has two contact rows of one kind (seeds 20179,
    21867), and the event was lost, so a later letter never met the 451/550."""
    seen = set()
    for row in conn.execute("SELECT id, kind FROM broker_contacts WHERE broker_id = ? AND kind IN ('privacy_email', 'dpo_email') "
                            "ORDER BY id", (broker_id,)).fetchall():
        value = f"{local}@{domain}" if row[1] not in seen else f"{local}-{int(row[0])}@{domain}"
        seen.add(row[1])
        conn.execute("UPDATE broker_contacts SET value = ? WHERE id = ?", (value, int(row[0])))


#: FIX175 (U1, U2): two events the weighted draw never makes: a mid-sequence ``dead_done`` (R29) and a mailbox that answers
#: 550.  They are added after the draw from a separate stream, so the drawn events of every seed do not change; the played
#: sequence does change for the seeds that get one (about 44 %, 1 - 0.75 ** 2).  R32 (F5): the seeds of ``LONG_TIER_SEEDS``
#: get none, so that they replay the path they were kept for.  R42 adds a third late kind, ``info_after_id`` (see
#: ``_late_events``), so a few more seeds play a changed sequence.
LATE_KINDS = ("dead_done", "mailbox_reject", "info_after_id")
LATE_SHARE = 0.25
#: R42 (finding A): the share of the sequences with an answered ID demand that get an information demand on the same case
#: afterwards (``info_after_id``, a ``more_info`` reply, linked).  The weighted draw almost never made that order.
INFO_AFTER_ID_SHARE = 0.5


def _late_events(seed: int, events: list) -> list:
    """FIX175: returns *events* with two possible insertions, each in about one sequence in four: a ``("dead_done",)``
    right after a random run_real, and a ``("mailbox_reject", index)`` right before a random run_real.  R42: and a third,
    in about one sequence in two of those whose draw holds an ``id_request`` reply with two real runs after it: an
    ``("info_after_id", index)`` on the same case, right after a random real run from the second one after that reply on
    (the first sends our ID answer, the second restarts the date; a late ``dead_done`` right after that run stays right
    after it), so that "ID answered, then more information asked" is reached; the next real run (of the sequence or of
    the drain) reads it.  R42c: until then it went right BEFORE that run, so the date could still be paused (seed 76: one
    real run between); the seeds that get it and every draw are the same, only the place moved past the chosen run.  It
    draws only from ``random.Random(seed * 7919 + 30)``, never from the main stream, and the R42 draw comes after the two
    older ones, so they are unchanged.  It inserts and replaces nothing, so removing the LATE_KINDS gives
    the old events back.  The result may be 3 events longer than ``max_steps + 2``."""
    rng2 = random.Random(seed * 7919 + 30)
    events = list(events)
    runs = [i for i, event in enumerate(events) if event[0] == "run_real"]
    if runs and rng2.random() < LATE_SHARE:
        events.insert(rng2.choice(runs) + 1, ("dead_done",))
    runs = [i for i, event in enumerate(events) if event[0] == "run_real"]
    if runs and rng2.random() < LATE_SHARE:
        indexes = [event[1] for event in events if event[0] in _INDEX_ONLY]
        index = rng2.choice(indexes) if indexes else rng2.randrange(3)
        events.insert(rng2.choice(runs), ("mailbox_reject", index))
    demand = next((i for i, event in enumerate(events) if event[0] == "reply" and event[2] == "id_request"), None)
    if demand is not None:
        later = [i for i, event in enumerate(events) if i > demand and event[0] == "run_real"][1:]
        if later and rng2.random() < INFO_AFTER_ID_SHARE:
            at = rng2.choice(later) + 1  # R42c: AFTER the run (before it, seed 76 had one run between: no restart yet)
            at += 1 if at < len(events) and events[at][0] == "dead_done" else 0  # a late dead_done stays after its run
            events.insert(at, ("info_after_id", events[demand][1]))
    return events


def generate(seed: int, max_steps: int = DEFAULT_MAX_STEPS, round14: bool = False, round16: bool = False,
             round17: bool = False, round18: bool = False, round19: bool = False) -> dict:
    """One random sequence: ``{"seed", "brokers", "events"}``; every choice is stored in the event.

    With *round14* (FIX91) a share of the sequences starts from ``ROUND14_STATES``, the tail may hold the
    round-14 events, and the sequence carries ``"round14": True`` (its runner checks I13 to I17).  Without it
    the stream of choices, and so every sequence, is the same as before.  With *round16* (FIX107, and *round14*) the
    start pool also holds ``ROUND16_STATES`` (twice each) and the sequence carries ``"round16_paths": True`` and
    ``"check16": True``, so that its runner reads the round-16 paths and judges I24 and the widened twin (FIX111); the
    chain check I25 stays with ``ROUND16_FINDINGS`` (``"round16"``).  With *round17* (FIX112, and *round16*) the start
    pool also holds ``ROUND17_STATES`` (once each) and the sequence carries ``"round17_paths": True`` (its runner reads the
    paths of ``KEY_PATHS17``) and ``"round17": True`` (FIX116: its runner judges I26, I27 and the twin over every silence pack).
    With *round18* (FIX118, and *round17*) the start pool also holds ``ROUND18_STATES`` (once each) and the sequence carries
    ``"round18_paths": True`` (its runner reads the paths of ``KEY_PATHS18``) and ``"round18": True`` (FIX122: its runner
    judges I28 too).  With *round19* (FIX126, and *round18*) the start pool also holds ``ROUND19_STATES`` (once each) and the
    sequence carries ``"round19_paths": True`` (its runner reads the paths of ``KEY_PATHS19``); without it nothing changes.
    """
    rng = random.Random(seed)
    extra = ROUND14_WEIGHTS if round14 else ()
    kinds = [name for name, weight in EVENT_WEIGHTS + extra for _ in range(weight)]
    started14 = round14 and rng.random() < (ROUND16_SHARE if round16 else ROUND14_SHARE)
    seeded = False if started14 else rng.random() < SEEDED_SHARE
    if started14:
        states = dict(ROUND14_STATES, **ROUND16_STATES) if round16 else ROUND14_STATES
        if round16 and round17:
            states = dict(states, **ROUND17_STATES)
        if round16 and round17 and round18:
            states = dict(states, **ROUND18_STATES)
        if round19:
            states = dict(states, **ROUND19_STATES, **ROUND20_STATES)
        pool = (sorted(ROUND14_STATES) + sorted(ROUND14_DOUBLED)
                + (sorted(ROUND16_STATES) * 2 if round16 else [])
                # FIX112: the three round-17 starts dilute the pool; ``gate_cancellation`` (the state fewest
                # starts reach, 2% at best) is drawn once more so that it stays above ``MIN_REACH``
                + (sorted(ROUND17_STATES) + ["gate_cancelled"] * 2 if round16 and round17 else [])
                + (sorted(ROUND18_STATES) if round16 and round17 and round18 else [])
                + (sorted(ROUND19_STATES) if round19 else []))  # FIX126: once each
        if round19:  # FIX131: the pool keeps its length, so no other draw moves: the round-20 start takes the place of the
            # last ``gate_cancelled`` draw
            pool[len(pool) - 1 - pool[::-1].index("gate_cancelled")] = sorted(ROUND20_STATES)[0]
        name = rng.choice(pool)
        prefix, draft, lead = states[name]
        later = [slug for slug in sorted(BROKERS) if BROKERS[slug] > BROKERS[lead]]
        chosen = [lead] + rng.sample(later, min(len(later), rng.randint(0, 1)))
        events = list(prefix)
        target = min(max_steps + 2, len(events) + rng.randint(3, 6))
    elif seeded:
        # FIX88: start from a mid-life state (reminder sent, escalated, pack ready, filed, an extension
        # notice, a cancelled reminder, a held erasure draft).  The state is built for the FIRST case, so
        # the first broker is one with an email address and the others sort after it (cases are made in
        # broker id order).
        name = rng.choice(sorted(SEEDED_STATES) + SEEDED_EXTRA)
        prefix, draft = SEEDED_STATES[name]
        lead = rng.choice(("pt-people", "es-lists", "de-adr", "uk-search"))
        later = [slug for slug in sorted(BROKERS) if BROKERS[slug] > BROKERS[lead]]
        chosen = [lead] + rng.sample(later, min(len(later), rng.randint(0, 2)))
        events: list[tuple] = list(prefix)
        if name == "erasure_held" and rng.random() < 0.6:
            events += [("release_erasure", 0), ("run_real",)]  # the person releases the held letter
        target = min(max_steps + 2, len(events) + rng.randint(3, 6))
    else:
        chosen = rng.sample(sorted(BROKERS), rng.randint(1, 3))
        draft = rng.random() < 0.15
        events = [("run_real",)]
        target = rng.randint(max(2, max_steps // 2), max_steps)
        if rng.random() < 0.35:
            # a reply that arrives before any later request (reminder, erasure) has been sent
            events += [("reply", rng.randrange(3), rng.choice(sorted(REPLY_FIXTURE)), rng.choice(LINK_MODES)),
                       ("run_real",)]
        if rng.random() < 0.12:
            # a case that reaches a complaint pack, so complaint_filed and reply_erasure can apply
            events += _ESCALATE[1:]
            if rng.random() < 0.5:
                events += [("reply_erasure", rng.randrange(3), rng.choice(sorted(REPLY_FIXTURE)),
                            rng.choice(LINK_MODES)), ("run_real",)]
            if rng.random() < 0.6:
                events.append(("complaint_filed", rng.randrange(3)))
    while len(events) < target:
        kind = rng.choice(kinds)
        if kind == "time":
            # the scheduler runs after a day passes: a time step is usually followed by a run
            events.append(("time", rng.choice((1, 1, 2, 3, 5, 8, 13, 21, 28, 30, 31, 33, 35, 40))))
            if rng.random() < 0.75:
                events.append(("run_real",) if rng.random() < 0.85 else ("run_dry",))
        elif kind == "reply":
            link, cls = rng.choice(LINK_MODES), rng.choice(sorted(REPLY_FIXTURE) + (["moved"] if round14 and round16 else []))
            events.append(("reply", rng.randrange(3), cls, link))
            # an ID demand or a form turns into a task only when a run reads the reply
            if rng.random() < 0.6 or cls in ("more_info", "use_form"):
                events.append(("run_real",))
            if cls == "more_info" and rng.random() < 0.6:
                events.append(("more_info_done", rng.randrange(3), rng.choice(("answered_by_human", "declined"))))
            if cls == "use_form" and rng.random() < 0.6:
                events.append(("form_done", rng.choice(("submitted", "submitted", "not_possible"))))
            if link == "domain" and rng.random() < 0.5:  # a reply reviewed late
                events += [("time", rng.choice((8, 13, 21, 33, 40))),
                           ("review", rng.randrange(3), rng.choice(REVIEW_OUTCOMES)), ("run_real",)]
        elif kind == "review":
            events.append(("review", rng.randrange(3), rng.choice(REVIEW_OUTCOMES)))
        elif kind == "scope":
            index, on = rng.randrange(3), rng.choice((0, 1))
            events.append(("scope", index, on))
            if not on and rng.random() < 0.6:  # a run pauses the case; only then can a person resume it
                events += [("run_real",), ("resume", index)]
        elif kind == "send_unknown":
            index = rng.randrange(3)
            if round14:  # a letter has to be waiting (planned, drafted or failed) for an interruption to hit it
                events += [("mailbox_down", index), ("time", 34), ("run_real",)]  # the reminder meets a 451
            events.append((kind, index))
            if rng.random() < 0.6:
                events.append(("unknown_confirm", rng.randrange(3), rng.choice(("was_sent", "not_sent"))))
        elif kind == "form_done":
            events.append(("form_done", rng.choice(("submitted", "submitted", "not_possible"))))
        elif kind in ("hard_bounce", "new_address", "file_outside"):  # round 14 only
            events.append((kind, rng.randrange(3)))
            if kind != "file_outside":
                events.append(("run_real",))  # a bounce is read, a new address is used, by the next real run
        elif kind in ("reply_erasure", "reply_reminder", "reply_readdress"):
            events.append((kind, rng.randrange(3), rng.choice(
                sorted(REPLY_FIXTURE) + (["moved"] if kind == "reply_readdress" and round14 and round16 else [])),
                rng.choice(LINK_MODES)))
            if rng.random() < 0.6:
                events.append(("run_real",))
        elif kind == "release_erasure":
            events += [(kind, rng.randrange(3)), ("run_real",)]  # the next real run sends the letter
        elif kind == "more_info_done":
            events.append((kind, rng.randrange(3), rng.choice(("answered_by_human", "declined"))))
        elif kind == "unknown_confirm":
            events.append((kind, rng.randrange(3), rng.choice(("was_sent", "not_sent"))))
        elif kind in _INDEX_ONLY:
            events.append((kind, rng.randrange(3)))
        else:
            events.append((kind,))
    # the extra events a step adds can run past the target; a prefix of a sequence is a sequence
    seq = {"seed": seed, "brokers": chosen, "events": events[:max_steps + 2], "draft": draft}
    if seed not in LONG_TIER_SEEDS:  # R32 (F5): a long-tier seed replays the path it was kept for
        seq["events"] = _late_events(seed, seq["events"])  # FIX175: from a stream of its own: the drawn events do not change
    if round14:
        seq["round14"] = True
        seq["round15"] = True  # FIX106: the strict random tier judges I20 to I23 and the twin whose letters differ
        if round16:
            seq["round16_paths"] = True
            seq["check16"] = True  # FIX111: I24 and the twin over every substantive class join the random tier
            if round17:
                seq["round17_paths"] = True
                seq["round17"] = True  # FIX116: I26, I27 and the twin over every silence pack join the random tier
                if round18:
                    seq["round18_paths"] = True  # FIX118: its runner reads the paths of KEY_PATHS18
                    seq["round18"] = True  # FIX122: I28 joins the random tier
                    if round19:
                        seq["round19_paths"] = True  # FIX126: its runner reads the paths of KEY_PATHS19
    return seq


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


class SequenceEnd(Exception):
    """R31 (part 3.4): the sequence ends here with no violation: the product stopped itself, rightly (``Runner._bounce_stop``)."""


def _line_outcome(line: str, words: dict) -> str:
    """Which deadline outcome a sentence of the complaint text states (most specific first).  R45 (rule 2): a request
    whose date a pause or a web form changed (``followup.date_changed`` of its chain, confirmed or not) is stated as
    ``date_changed`` (``complaints._outcome``), in the text and in the timeline alike, and its date is not stated."""
    for key in ("date_changed", "answered_late", "missed", "met", "extended", "open", "cancelled"):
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
        self.events = list(seq["events"]) + DRAIN
        self.every, self.last = every, len(self.events) - 1
        self.reach_at = len(seq["events"]) - 1  # the last step before the time drain
        self.ended_at = None  # R31 (part 3.4): the step a right bounce-rate stop ended the sequence at
        self.stop_pending = None  # R32 (F4): the step whose run stopped rightly; its checks run, then the sequence ends
        self.tried: dict[str, int] = {}
        self.refused: dict[str, int] = {}
        self.pack_day: dict[str, _dt.date] = {}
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
        self.letters_at_close: dict[str, set] = {}  # case ref -> the ids of its letters when it was first seen closed (I22)
        self.packs_seen: set[str] = set()
        self.skipped = 0
        self.applied: dict[str, int] = {}
        self.paused_prev: dict = {}
        self._now_kind = ""
        self.reached: set[str] = set()
        self.person_silenced: set[str] = set()
        self.round14 = bool(seq.get("round14"))  # the invariants I13 to I17 (FIX91)
        # FIX102 (round 15, model first): the checks the round-15 findings need, and the clock with one instant for
        # all the readings of an event.  The fixed sequences of ROUND15_FINDINGS ask for them, and since FIX106 so
        # does every round-14 random sequence (``generate``); only ``same_second`` stays with the fixed sequences.
        self.round15 = bool(seq.get("round15"))
        self.same_second = bool(seq.get("same_second"))
        # FIX107 (round 16, model first): I24, I25 and the twin over every substantive reply class, asked for by the fixed
        # sequences of ROUND16_FINDINGS; (FIX111) I24 and the twin also by the random sequences of a round-16 run.
        self.round16 = bool(seq.get("round16"))
        self.check16 = self.round16 or bool(seq.get("check16"))  # FIX111: I24 and the release read; I25 needs round16
        self.paths16 = self.round16 or bool(seq.get("round16_paths"))
        # FIX112 (round 17): I26 and I27, asked for by the fixed sequences of ROUND17_FINDINGS and (FIX116) by every
        # ``generate(round17=True)`` sequence; ``round17_paths`` reads the paths of KEY_PATHS17
        self.round17 = bool(seq.get("round17"))
        self.paths17 = self.round17 or bool(seq.get("round17_paths"))
        # FIX118 (round 18): I28, asked for by the fixed sequences of ROUND18_FINDINGS and (FIX122) by every
        # ``generate(round18=True)`` sequence; ``round18_paths`` reads KEY_PATHS18
        self.round18 = bool(seq.get("round18"))
        self.paths18 = self.round18 or bool(seq.get("round18_paths"))
        self.paths19 = bool(seq.get("round19_paths"))  # FIX126: KEY_PATHS19
        # FIX126 (round 19, flipped in FIX129): I29 (``check_i29b``) and a refused ``unknown_confirm`` is a finding;
        # asked only by the fixed sequences of ROUND19_FINDINGS and the cells of ``round19_cells``, never by a random one
        self.round19 = bool(seq.get("round19"))
        # FIX131 (round 20, FLIP-IN-FIX132): I31, asked only by the fixed sequences of ROUND20_FINDINGS, never by a random one
        self.round20 = bool(seq.get("round20"))
        self.missed_rows: set[int] = set()  # the response rows read ``missed`` at an earlier step (I31)
        self.step_now = 0
        # ``only`` (a table cell of ``round19_cells``): the one invariant the sequence is judged by; a violation of another one
        # is kept in ``ignored`` and the run goes on (the cell asks one question, not every question the model has)
        self.only = seq.get("only")
        self.ignored: list[str] = []
        self.reminder_chain: dict[str, tuple] = {}  # reminder ref -> (chain, the chain's response date when it was first read)
        self.released: set[str] = set()  # case refs of a release that the next real run has not yet sent (I21 through the send)
        self.filed_sent: dict[str, set] = {}  # case ref -> the requests that had left when the person filed (I15)
        self.filed_outside: dict[str, str] = {}  # case ref -> pack the person filed with the authority, not yet recorded
        self.stage_prev: dict[str, str] = {}
        # FIX91b (round-14 runs only): excusals that expire, a clock with an order within the day, the
        # obligations read at chosen steps (C1), how many reviews were open when one was done
        self.excuses: dict[str, tuple] = {}  # case ref -> (inbound messages when the person acted, broker slug or "")
        self.capture = set(seq.get("capture", ()))
        self.obl: dict[int, frozenset] = {}
        self.sent_at: dict[int, frozenset] = {}  # the letters already sent at a captured step (C1: sent letters stay)
        self.review_open: list[int] = []
        self.ticks = 0
        self.reads = 0  # readings of the round-14 clock since the day began (``_now``)
        self._clock = None
        if self.round14:
            self._clock, util.now_local = util.now_local, self._now
        conn = db.connect()
        try:
            wanted = [BROKERS[s] for s in self.slugs]
            marks = ", ".join("?" for _ in wanted)
            conn.execute(f"UPDATE brokers SET enabled = 0 WHERE id NOT IN ({marks})", wanted)
            conn.commit()
        finally:
            conn.close()
        if seq.get("draft"):
            self._draft_mode()

    def _draft_mode(self) -> None:
        """``draft_erasure_on_silence`` on: the erasure letter is written as a draft and waits for the
        person.  The setting is part of the consent hash, so the consent is granted again for it."""
        import tomllib
        path = self.home / paths.CONFIG_NAME
        current = tomllib.loads(path.read_text(encoding="utf-8"))
        current.setdefault("routine", {})["draft_erasure_on_silence"] = True
        path.write_bytes(helpers._render_toml(current).encode("utf-8"))
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO consents (subject_id, granted_at, safety_sha256, config_sha256, summary_json, "
                "summary_sha256, third_parties_json) SELECT subject_id, ?, safety_sha256, ?, summary_json, "
                "summary_sha256, third_parties_json FROM consents",
                (util.utcnow_iso(), config.consent_sha256(config.load_config())))
            conn.commit()
        finally:
            conn.close()

    def _now(self) -> _dt.datetime:
        """The test clock with an order within the day (FIX91b): 12:00 on the sequence's day, a minute later for
        each event applied that day, so a reply the run reads after a send is stamped after it.  Without it the
        whole day is one instant and a reply on the day of the send cannot be told from one before it.

        FIX97: and a second for each reading of the clock, so that within one run the letter a message causes is
        stamped after the message was ingested, as in life (the run reads the clock again for each stamp).  Before, the
        reply and the letter sent in the same run carried the same instant, which the product reads as "answers
        nobody" (F3), so a reply that the effect had credited to a request counted for nobody in the deadline (I18).

        FIX102: a ``same_second`` sequence does not tick per reading, so a reply and the letter a run sends after it
        carry one instant again: the one case in which life can do that (two stamps in the same second), and the
        only way to see how the product reads it (m1)."""
        if not self.same_second:
            self.reads += 1
        return _dt.datetime.combine(self.day, _dt.time(12, 0)) + _dt.timedelta(
            seconds=min(60 * self.ticks + self.reads, 39000))

    def _leave(self):
        if self._clock is not None:
            util.now_local, self._clock = self._clock, None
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

    @staticmethod
    def _letter_ids(conn, ref: str) -> set:
        return {int(r[0]) for r in conn.execute(
            "SELECT r.id FROM requests r JOIN cases c ON c.id = r.case_id WHERE c.ref = ?", (ref,))}

    @staticmethod
    def _sent_of_case(conn, ref: str) -> set:
        return {int(r[0]) for r in conn.execute(
            "SELECT r.id FROM requests r JOIN cases c ON c.id = r.case_id "
            "WHERE c.ref = ? AND r.sent_at IS NOT NULL", (ref,))}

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
        self.ticks = 0 if kind == "time" else self.ticks + 1
        if kind == "time":
            self.reads = 0
        self._apply(event, step)
        self.tried[kind] = self.tried.get(kind, 0) + 1
        if self.skipped == before:
            self.applied[kind] = self.applied.get(kind, 0) + 1
        else:
            self.refused[kind] = self.refused.get(kind, 0) + 1

    def _apply(self, event: tuple, step: int) -> None:
        kind = event[0]
        self.step_now = step
        link = event[3] if len(event) > 3 else "linked"
        if kind == "enable_all":
            self._enable_all()
        elif kind == "run_real":
            self._run(True, step)
        elif kind == "run_dry":
            self._run(False, step)
        elif kind == "time":
            self.day += _dt.timedelta(days=int(event[1]))
            os.environ["BR_TODAY"] = self.day.isoformat()
        elif kind == "reply":
            self._reply(event[1], event[2], link=link)
        elif kind == "reply_erasure":
            self._reply(event[1], event[2], "erasure_objection", link)
        elif kind == "reply_reminder":
            self._reply(event[1], event[2], "reminder", link)
        elif kind == "reply_readdress":
            self._reply(event[1], event[2], "readdress", link)
        elif kind == "reply_letter":  # FIX126: a reply threaded on the first sent letter of any kind
            self._reply(event[1], event[2], event[4], link)
        elif kind == "reclassify":  # FIX126: the person corrects the class of the case's newest classified reply
            self._reclassify(event[1], event[2], event[3] if len(event) > 3 else None)
        elif kind == "hard_bounce":
            self._reply(event[1], "bounce")
        elif kind == "new_address":
            self._task_outcome("new_address", event[1], "readdress")
        elif kind == "file_outside":
            self._file_outside(event[1])
        elif kind == "more_info_done":
            self._task_outcome("more_info", event[1], event[2])
        elif kind == "unknown_confirm":
            self._task_outcome("unknown_outcome", event[1], event[2])
        elif kind == "tasks_letter":
            self._tasks_letter(event[1], *event[2:3])
        elif kind == "info_after_id":  # R42 (finding A): the broker asks for more information after our ID answer left
            self._reply(event[1], "more_info", link="linked")
        elif kind == "dead_done":
            self._dead_done()
        elif kind == "confirm_date":  # R44: the person confirms (or corrects) the date shown on one open confirm_date task
            self._confirm_date(event[1], event[2] if len(event) > 2 else "shown")
        elif kind == "confirm_all":  # R44 (the drain): the person confirms the date shown on every open confirm_date task
            self._confirm_all()
        elif kind == "send_unknown":
            self._send_unknown(event[1])
        elif kind == "interrupt":  # FIX126: the run died after the letter was handed to the mailbox
            self._interrupt(event[1], event[2])
        elif kind == "mailbox_down":
            self._mailbox_down(event[1])
        elif kind == "mailbox_reject":  # FIX175 (U2): the broker's mailbox now answers 550
            self._mailbox_reject(event[1])
        elif kind == "review":
            self._review(event[1], event[2])
        elif kind == "scope":
            self._scope(event[1], event[2])
        elif kind == "form_done":
            self._form_done(event[1])
        elif kind == "draft_on":  # FIX102: the person turns draft_erasure_on_silence on in the middle of a case
            self._draft_mode()
        else:
            self._human(kind, event[1] if len(event) > 1 else 0, step)

    def _refused(self, exc) -> None:
        """The product refused an event that does not fit the state; that is not a finding."""
        self.skipped += 1

    def _inbound(self, conn, ref: str) -> int:
        return int(conn.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in' AND case_id = "
                                "(SELECT id FROM cases WHERE ref = ?)", (ref,)).fetchone()[0])

    def _excuse(self, conn, ref: str, slug: str = "") -> None:
        """The person's own act (``cases cancel-pending``, a broker taken out of scope) explains the silence of
        *ref* (I5, I11, I12).  A round-14 run keeps it only until something new reaches the case (a reply) or the
        broker is back in scope; a plain run keeps it for good, as before FIX91b.  FIX175: a scope excuse (slug set)
        never overwrites a live cancel-pending excuse (slug "", nothing new since): that excuse ends only with a reply.
        It does not end when the broker is back in scope (``_scope``, ``_enable_all``), because those two drop only
        entries whose slug is set.  A stale cancel-pending excuse (a reply came) is replaced, so a scope excuse alone
        still works."""
        self.person_silenced.add(ref)
        seen = self._inbound(conn, ref)
        old = self.excuses.get(ref)
        if slug and old is not None and old[1] == "" and old[0] == seen:
            return  # FIX175: keep the person's cancel-pending excuse (seed 20190, I11)
        self.excuses[ref] = (seen, slug)

    def _excused(self, conn) -> set:
        if not self.round14:
            return set(self.person_silenced)
        return {ref for ref, (seen, _slug) in self.excuses.items() if self._inbound(conn, ref) == seen}

    def _enable_all(self) -> None:
        """The drain starts with every broker of the sequence back in scope (the person's choice ends)."""
        conn = self._conn()
        try:
            for slug in self.slugs:
                conn.execute("UPDATE brokers SET enabled = 1 WHERE id = ?", (BROKERS[slug],))
            conn.commit()
        finally:
            conn.close()
        self.excuses = {ref: item for ref, item in self.excuses.items() if not item[1]}  # the scope is back on

    def _reply(self, index: int, cls: str, request_kind: str = "access", link: str = "linked") -> None:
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
                "AND ((r.sent_at IS NOT NULL AND r.state = 'sent') OR r.state = 'send_unknown') "  # FIX126: an interrupted letter
                "ORDER BY m.id LIMIT 1", (case["id"], request_kind)).fetchone()  # left too, when it has an out message
            domain = json.loads(conn.execute("SELECT domains_json FROM brokers WHERE id = ?",
                                             (case["broker_id"],)).fetchone()[0])[0]
        finally:
            conn.close()
        if out is None:
            return self._refused(None)
        name, own = REPLY_FIXTURE.get(cls) or REPLY_EXTRA[cls]
        raw = (REPLIES / f"{name}.eml").read_bytes().replace(own.encode(), domain.encode())
        for old, new in REPLY_EDITS.get(cls, ()):
            raw = raw.replace(old, new)
        if cls in REPLY_BODY:
            raw = raw.replace(REPLY_BODY[cls][0].encode(), REPLY_BODY[cls][1].encode())
        self.mail_n += 1
        raw = raw.replace(b"<fx-", f"<m{self.mail_n}-fx-".encode(), 1)
        if link == "linked" or cls == "bounce":  # a bounce is tied to its letter by the quoted id
            raw = helpers.link_fixture(raw, out[0], str(case["ref"]))
        else:
            raw = unlink_fixture(raw, str(case["ref"]) if link == "ref" else None)
        drop =self.home / "inbox-drop"
        drop.mkdir(parents=True, exist_ok=True)
        (drop / f"{self.mail_n:04d}-{cls}.eml").write_bytes(raw)

    def _review(self, pick: int, outcome: str) -> None:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT id FROM human_tasks WHERE kind = 'review_reply' "
                                "AND status = 'open' ORDER BY id").fetchall()
            if not rows:
                return self._refused(None)
            self.review_open.append(len(rows))  # C1 compares two runs only when each had ONE review to do
            try:
                tasks.done(conn, int(rows[pick % len(rows)][0]), outcome=outcome)
            except BrError as exc:
                self._refused(exc)
        finally:
            conn.close()

    def _reclassify(self, pick: int, cls: str, was: str | None = None) -> None:
        """``classify set`` (FIX126): the newest reply of the case that is not waiting for review gets the class *cls*; the
        next real run applies the effect.  What the review task does for a reply waiting, done for one already counted.
        With *was* (FIX131) the reply is the newest one that carries that class, whatever it is."""
        conn = self._conn()
        try:
            case = self._case_at(conn, pick)
            classes = SUBSTANTIVE if was is None else (was,)
            row = None if case is None else conn.execute(
                "SELECT id FROM messages WHERE direction = 'in' AND case_id = ? AND needs_review = 0 AND classification IN ("
                + ", ".join("?" for _ in classes) + ") ORDER BY id DESC LIMIT 1", (case["id"], *classes)).fetchone()
            if row is None:
                return self._refused(None)
            try:
                with db.transaction(conn):
                    classify.set_class(conn, int(row[0]), cls)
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
                if self.round19 and kind == "unknown_outcome" and outcome in ("was_sent", "not_sent"):
                    # FIX126: the person's answer to an open unknown_outcome task is always legal (I29)
                    raise Violation("I29", self.step_now, f"tasks done --outcome {outcome} on the open unknown_outcome "
                                    f"task {task['id']} was refused: {exc}")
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

    def _dead_done(self) -> None:
        """``tasks done`` on every open dead_address task of a refused letter (its payload has request_ref; R29, T3).
        The product may refuse it while the letter is stuck: that is legal, not R5, and not a refusal R1 counts.
        R30: also an event of the random tier (FIX175).  It does NOT judge a refusal: whether the product should have refused
        (U1) is covered by the unit tests and the mutants of FIX172, not by a model rule."""
        conn = self._conn()
        try:
            rows = [row for row in conn.execute("SELECT id, payload_json FROM human_tasks WHERE kind = 'dead_address' "
                                                "AND status = 'open' ORDER BY id")
                    if "request_ref" in json.loads(row["payload_json"] or "{}")]
            for row in rows:
                try:
                    tasks.done(conn, int(row["id"]), outcome="address fixed", today=self.day)
                except BrError:
                    pass
        finally:
            conn.close()

    #: R44: a "corrected" confirmation enters the date shown plus this many days (invented; later, so no older row of the
    #: request carries a later date than the one the person entered, which I2 would read as the valid date)
    CORRECTED_DAYS = 3

    def _confirm_one(self, conn, task, mode: str) -> None:
        """R44: ``tasks.done`` on one open ``confirm_date`` task (the function behind the human-only command); the model
        records the access chain's date history the person confirmed (I33).  A refusal (the date is paused again, the
        history changed) is legal: the product opens a new task later."""
        payload = json.loads(task["payload_json"] or "{}")
        try:
            if mode == "corrected" and payload.get("shown_date"):
                day = _dt.date.fromisoformat(str(payload["shown_date"])[:10]) + _dt.timedelta(days=self.CORRECTED_DAYS)
                tasks.done(conn, int(task["id"]), outcome="corrected", date=day, today=self.day)
            else:
                tasks.done(conn, int(task["id"]), outcome="confirmed", today=self.day)
        except BrError as exc:
            return self._refused(exc)
        self.__dict__.setdefault("confirmed_history", {})[int(task["case_id"])] = self._i33_history(
            conn, int(task["case_id"]))

    def _confirm_date(self, pick: int, mode: str) -> None:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT * FROM human_tasks WHERE kind = 'confirm_date' AND status = 'open' "
                                "ORDER BY id").fetchall()
            if not rows:
                return self._refused(None)
            self._confirm_one(conn, rows[pick % len(rows)], mode)
        finally:
            conn.close()

    def _confirm_all(self) -> None:
        conn = self._conn()
        try:
            for task in conn.execute("SELECT * FROM human_tasks WHERE kind = 'confirm_date' AND status = 'open' "
                                     "ORDER BY id").fetchall():
                self._confirm_one(conn, task, "shown")
        finally:
            conn.close()

    @staticmethod
    def _i33_history(conn, case_id: int) -> tuple:
        """I33: the model's reading of the access chain's date history of a case: ``(changed, history)``.  The chain is the
        access letter and every letter whose ``parent_ref`` walk reaches it through reminders, readdress letters and ID
        answers (the erasure letter and a letter by hand are their own requests); the demands are its ID answer letters and
        each more_info or id_request task with a pause stamp whose message answers a letter of the chain.  R44b (5): a
        demand counts only when it came while a date of the chain ran (its first day to its date plus the grace)."""
        rows = conn.execute("SELECT * FROM requests WHERE case_id = ? ORDER BY id", (case_id,)).fetchall()
        own = {str(r["ref"]) for r in rows if r["kind"] in ("erasure_objection", "objection_dm", "withdraw_consent")}
        parents = {str(r["ref"]): ("" if str(r["ref"]) in own else str(r["parent_ref"] or "")) for r in rows}
        access = next((str(r["ref"]) for r in rows if r["kind"] == "access"), None)
        if access is None:
            return False, ()
        chain = [r for r in rows if chain_root(parents, str(r["ref"])) == access]
        ids = {int(r["id"]) for r in chain}
        dates = [(int(d["id"]), str(d["kind"]), int(d["request_id"]), str(d["start_date"] or "")[:10],
                  str(d["due_date"] or "")[:10], str(d["paused_from"] or "")[:10], int(d["paused_days"] or 0))
                 for d in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND kind IN ('statutory_response', "
                                       "'extended_response') ORDER BY id", (case_id,)).fetchall()
                 if d["request_id"] is not None and int(d["request_id"]) in ids]
        grace = _dt.timedelta(days=followup._REMINDER_GRACE_DAYS)

        def day_of(value):
            try:
                return _dt.date.fromisoformat(str(value or "")[:10])
            except ValueError:
                return None

        def ran_on(day) -> bool:
            # R44b (5): a demand pauses a date only while a date of the chain ran (started, not past it plus the grace)
            return day is not None and any(day_of(d[3]) is not None and day_of(d[4]) is not None
                                           and day_of(d[3]) <= day <= day_of(d[4]) + grace for d in dates)

        demands = []
        for r in chain:
            if r["kind"] != "id_wall_reply":
                continue
            days = []
            for incident in conn.execute("SELECT message_id FROM incidents WHERE case_id = ? AND kind = 'id_demand' "
                                         "AND message_id IS NOT NULL ORDER BY id", (case_id,)).fetchall():
                message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(incident[0]),)).fetchone()
                answered = None if message is None else followup._reply_request(conn, case_id, message)
                if answered is not None and str(answered["ref"]) == str(r["parent_ref"] or ""):
                    days.append(routine._local_date(message["received_at"]))
            known = [day for day in days if day is not None]
            if ran_on(min(known) if known else routine._local_date(r["created_at"])):
                demands.append(f"r{int(r['id'])}")
        for task in conn.execute("SELECT * FROM human_tasks WHERE case_id = ? AND kind IN ('more_info', 'id_request') "
                                 "ORDER BY id", (case_id,)).fetchall():
            payload = json.loads(task["payload_json"] or "{}")
            if not payload.get("paused_from") or not str(payload.get("message_id") or "").isdigit():
                continue
            message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(payload["message_id"]),)).fetchone()
            request = None if message is None else followup._reply_request(conn, case_id, message)
            if (request is not None and chain_root(parents, str(request["ref"])) == access
                    and ran_on(day_of(payload["paused_from"]))):
                demands.append(f"t{int(task['id'])}")
        forms = any("resubmitted by form" in str(r["state_reason"] or "") for r in chain)
        return i33_history_changed(dates, demands, forms), (tuple(dates), tuple(demands))

    def _i33_watch(self, conn) -> dict:
        """I33, read before a real run: the ids of the silence letters already made and already sent, and of the packs."""
        return {"made": {int(r[0]) for r in conn.execute(
                    "SELECT id FROM requests WHERE kind IN ('reminder', 'erasure_objection', 'readdress')")},
                "sent": self._sent_ids(conn),
                "packs": {int(r[0]) for r in conn.execute("SELECT id FROM complaints")}}

    def _check_i33(self, conn, before: dict, step: int) -> None:
        """I33 (R44), after a real run: every access-chain reminder (and readdress of one), erasure letter on silence and
        ``silence_access`` pack the run made or sent rests on a date that did not change or that the person confirmed."""
        confirmed = self.__dict__.get("confirmed_history", {})
        items = []
        for case in self._cases(conn):
            cid = int(case["id"])
            changed, history = self._i33_history(conn, cid)
            if not changed:
                continue
            ok = cid in confirmed and confirmed[cid][1] == history
            rows = conn.execute("SELECT * FROM requests WHERE case_id = ? ORDER BY id", (cid,)).fetchall()
            own = {str(r["ref"]) for r in rows if r["kind"] in ("erasure_objection", "objection_dm", "withdraw_consent")}
            parents = {str(r["ref"]): ("" if str(r["ref"]) in own else str(r["parent_ref"] or "")) for r in rows}
            kinds = {str(r["ref"]): str(r["kind"]) for r in rows}
            access = next((str(r["ref"]) for r in rows if r["kind"] == "access"), None)
            silent = any(json.loads(i["detail_json"] or "{}").get("reason") == "silence_access" for i in conn.execute(
                "SELECT detail_json FROM incidents WHERE kind = 'silence' AND case_id = ?", (cid,)))
            for r in rows:
                new = int(r["id"]) not in before["made"] or (
                    r["sent_at"] is not None and int(r["id"]) not in before["sent"])
                if not new or str(r["state"]) == "cancelled":
                    continue
                parent, what, letter = str(r["parent_ref"] or ""), str(r["kind"]), r
                if what == "readdress":
                    # R44b (1): a readdress (of a readdress ...) goes through the gate of the letter the chain re-sent
                    walked = {str(r["ref"])}
                    while kinds.get(parent) == "readdress" and parent not in walked:
                        walked.add(parent)
                        parent = str(next((x["parent_ref"] for x in rows if str(x["ref"]) == parent), "") or "")
                    what = kinds.get(parent, "")
                    letter = next((x for x in rows if str(x["ref"]) == parent), None)
                    if what == "reminder":
                        parent = parents.get(parent, "")
                    elif what != "erasure_objection" or letter is None:
                        continue
                if what == "reminder" and chain_root(parents, parent) == access:
                    items.append({"ref": str(r["ref"]), "what": "reminder", "changed": changed, "confirmed": ok})
                elif (what == "erasure_objection" and silent
                      and not str(letter["state_reason"] or "").startswith("human")):
                    released = conn.execute("SELECT 1 FROM incidents WHERE kind = 'silence' AND case_id = ? AND "
                                            "detail_json LIKE '%data_driven%'", (cid,)).fetchone()
                    if released is None:
                        items.append({"ref": str(r["ref"]), "what": "erasure letter", "changed": changed,
                                      "confirmed": ok})
            # R44b: the complaints table has no ref column (id, case_id, authority_code, reason, pack_dir, ...)
            for pack in conn.execute("SELECT id, reason FROM complaints WHERE case_id = ? ORDER BY id",
                                     (cid,)).fetchall():
                if int(pack["id"]) not in before["packs"] and str(pack["reason"]) == "silence_access":
                    items.append({"ref": f"pack {int(pack['id'])}", "what": "silence pack", "changed": changed,
                                  "confirmed": ok})
        bad = check_i33(items)
        if bad:
            raise Violation("I33", step, "; ".join(bad))

    def _check_i34(self, conn, before: dict, step: int) -> None:
        """I34 (R45, rule 1), after a real run: the program re-sent no reminder and no erasure letter planned on silence to a
        new address by itself (no readdress row of one the run made and left uncancelled, none it sent), and every such
        letter whose address a handled ``moved`` reply changed, or whose readdress row the program cancelled, has a
        ``new_address`` task keyed on it, open or done, or a dismissed one that H026 names.  The silence reading is the
        product's own (``followup.silence_letter``); closed and held cases are left to I1 and the hold."""
        items = []
        named = " ".join(str(f["message"]) for f in health.check(conn, config.load_config()) if f["code"] == "H026")
        for case in self._cases(conn):
            cid = int(case["id"])
            visible = not is_closed(str(case["stage"])) and case["held_at"] is None
            letters = {}
            for r in conn.execute("SELECT * FROM requests WHERE case_id = ? AND kind = 'readdress' ORDER BY id",
                                  (cid,)).fetchall():
                if not followup.silence_letter(conn, r):
                    continue
                made = int(r["id"]) not in before["made"] and str(r["state"]) != "cancelled"
                sent = r["sent_at"] is not None and int(r["id"]) not in before["sent"]
                if made or sent:
                    items.append({"ref": str(r["ref"]), "what": "readdress", "made": made, "sent": sent,
                                  "task": None, "named": False})
                if str(r["state"]) == "cancelled" and followup.READDRESS_BY_HAND in str(r["state_reason"] or ""):
                    letter = followup.resent_letter(conn, r)
                    if letter is not None:
                        letters[str(letter["ref"])] = letter
            for m in conn.execute("SELECT * FROM messages WHERE case_id = ? AND direction = 'in' AND classification = "
                                  "'moved' AND needs_review = 0 AND handled_at IS NOT NULL ORDER BY id", (cid,)).fetchall():
                answered = followup._reply_request(conn, cid, m)
                if answered is not None and followup.silence_letter(conn, answered):
                    letter = followup.resent_letter(conn, answered)
                    if letter is not None:
                        letters[str(letter["ref"])] = letter
            if not visible:
                continue
            for ref in sorted(letters):
                task = conn.execute("SELECT status FROM human_tasks WHERE case_id = ? AND kind = 'new_address' AND "
                                    "task_key = ? ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'done' THEN 1 ELSE 2 END, "
                                    "id LIMIT 1", (cid, ref)).fetchone()
                items.append({"ref": ref, "what": "moved", "made": False, "sent": False,
                              "task": None if task is None else str(task["status"]),
                              "named": f"{case['ref']} ({ref})" in named})
        bad = check_i34(items)
        if bad:
            raise Violation("I34", step, "; ".join(bad))

    def _tasks_letter(self, index: int, letter_kind: str = "objection_dm") -> None:
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            row = None if case is None else conn.execute(
                "SELECT id FROM human_tasks WHERE case_id = ? AND status = 'open' ORDER BY id LIMIT 1",
                (case["id"],)).fetchone()
            if row is None:
                return self._refused(None)
            try:
                tasks.letter(conn, int(row[0]), letter_kind)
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

    def _interrupt(self, index: int, letter_kind: str) -> None:
        """FIX126: a SENT letter of *letter_kind* turned send_unknown, as a run killed between the SMTP hand-over and the
        write of its state leaves it: no ``sent_at``, an open ``unknown_outcome`` task whose ``claim_time`` is the send."""
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            row = None if case is None else conn.execute(
                "SELECT * FROM requests WHERE case_id = ? AND kind = ? AND state = 'sent' AND sent_at IS NOT NULL "
                "ORDER BY id DESC LIMIT 1", (case["id"], letter_kind)).fetchone()
            if row is None:
                return self._refused(None)
            conn.execute("UPDATE requests SET state = 'send_unknown', state_reason = 'interrupted run', sent_at = NULL, "
                         "receipt_date = NULL, updated_at = ? WHERE id = ?", (util.utcnow_iso(), row["id"]))
            tasks.open_task(conn, "unknown_outcome", case_id=int(case["id"]), broker_id=str(case["broker_id"]),
                            key=str(row["ref"]), payload={"request_ref": row["ref"], "claim_time": row["sent_at"],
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
            _set_mailboxes(conn, case["broker_id"], "privacy-tempfail", BROKER_DOMAIN["tempfail"])
            conn.commit()
        finally:
            conn.close()

    def _mailbox_reject(self, index: int) -> None:
        """FIX175 (U2): the broker's mailbox now answers 550 (FakeSMTP refuses a local part containing "bounce").
        A later letter to it bounces for good."""
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            if case is None:
                return self._refused(None)
            slug = next(name for name, broker_id in BROKERS.items() if broker_id == case["broker_id"])
            _set_mailboxes(conn, case["broker_id"], "bounce", BROKER_DOMAIN[slug])
            conn.commit()
        finally:
            conn.close()

    def _scope(self, index: int, on: int) -> None:
        conn = self._conn()
        try:
            slug = self.slugs[index % len(self.slugs)]
            conn.execute("UPDATE brokers SET enabled = ? WHERE id = ?", (int(on), BROKERS[slug]))
            if not on:  # a letter the scope check then cancels is the person's choice (I5, I11, I12)
                for row in conn.execute("SELECT ref FROM cases WHERE broker_id = ?", (BROKERS[slug],)).fetchall():
                    self._excuse(conn, str(row[0]), slug)
            else:  # the broker is back in scope: its silence is no longer the person's choice
                self.excuses = {ref: item for ref, item in self.excuses.items() if item[1] != slug}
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

    def _facts(self, conn, case) -> dict:
        """What ``human_act_legal`` needs to know about a case."""
        ready = conn.execute("SELECT pack_dir FROM complaints WHERE case_id = ? AND status = 'ready' "
                             "ORDER BY id LIMIT 1", (case["id"],)).fetchone()
        draft = conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                             "AND status = 'open' AND task_key LIKE ?",
                             (case["id"], followup._DRAFT_KEY + "%")).fetchone()
        return {"stage": str(case["stage"]), "paused": case["paused_at"] is not None,
                "ready_pack": None if ready is None else str(ready[0]), "open_draft": draft is not None}

    def _outcomes(self, conn, case) -> dict:
        """``deadline id -> outcome`` for every deadline of the case, as the product reads it today (I19)."""
        return {int(row["id"]): followup.deadline_outcome(conn, row, self.day)[0] for row in conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? ORDER BY id", (case["id"],))}

    def _file_outside(self, index: int) -> None:
        """The person files the ready pack with the authority (outside the product); recording it with
        ``complaint mark-filed`` comes later, and the product must still take it (FIX91, M4)."""
        conn = self._conn()
        try:
            case = self._case_at(conn, index)
            pack = None if case is None else self._facts(conn, case)["ready_pack"]
            if pack is None:
                return self._refused(None)
            self.filed_outside[str(case["ref"])] = str(pack)
        finally:
            conn.close()

    def _human(self, kind: str, index: int, step: int = 0) -> None:
        """A command only a person may run.  Where ``human_act_legal`` says the act is legal in the case's
        state, a refusal is a finding (R2); where it does not, the refusal is the product doing its job."""
        conn = self._conn()
        try:
            cases = self._cases(conn)
            if not cases:
                return self._refused(None)
            case = cases[index % len(cases)]
            facts = self._facts(conn, case)
            outside = [c for c in cases if str(c["ref"]) in self.filed_outside]
            if kind == "complaint_filed" and outside:
                # the person already filed this pack with the authority: recording it is legal even if the
                # product has since closed the pack (an accepted extension), and a refusal is a finding
                case = outside[0]
                facts = dict(self._facts(conn, case), ready_pack=self.filed_outside[str(case["ref"])])
            if kind in ("resume", "release_erasure", "complaint_filed") and not human_act_legal(kind, facts):
                # these only apply in a rare state: take the case that is in it, as a person would
                for other in cases:
                    other_facts = self._facts(conn, other)
                    if human_act_legal(kind, other_facts):
                        case, facts = other, other_facts
                        break
                else:
                    return self._refused(None)
            ref = str(case["ref"])
            outcomes_before = self._outcomes(conn, case) if kind == "close" and self.round14 else None
            args = SimpleNamespace(ref=ref, reason="model", json=True, authority_ref="MODEL-1")
            if kind == "complaint_filed":
                args.ref = Path(facts["ready_pack"]).name
        finally:
            conn.close()
        command = {"close": followup.cmd_cases_close, "cancel_pending": followup.cmd_cases_cancel_pending,
                   "resume": followup.cmd_cases_resume, "release_erasure": followup.cmd_cases_release_erasure,
                   "complaint_filed": complaints.cmd_mark_filed}[kind]
        def attempt():
            with helpers.human_gate_passes(), contextlib.redirect_stdout(io.StringIO()):
                command(args)
        try:
            try:
                attempt()
            except BrError as exc:
                # FIX91b: a draft written before another letter took the next reference is out of date; the
                # product says so, writes a new draft and asks for the same command again (seed 20080: a
                # tasks letter had bumped the reference).  That refusal is the guard working; the second try
                # must succeed, and if it is refused too it is R2 as any other refusal of a legal act.
                if kind != "release_erasure" or "out of date" not in str(exc):
                    raise
                attempt()
        except BrError as exc:
            if human_act_legal(kind, facts):
                raise Violation("R2", step, f"{kind} on {ref} (stage {facts['stage']}) is a legal human act "
                                f"and the product refused it: {exc}")
            return self._refused(exc)
        if not human_act_legal(kind, facts):  # FIX91b, R2 the other way: an illegal act must be refused
            raise Violation("R2", step, f"{kind} on {ref} (stage {facts['stage']}) is not a legal human act "
                            "and the product accepted it")
        if outcomes_before is not None:  # FIX91b, I19: closing a case leaves a missed deadline missed
            conn = self._conn()
            try:
                after = self._outcomes(conn, case)
            finally:
                conn.close()
            bad = check_i19(outcomes_before, after)
            if bad:
                raise Violation("I19", step, "; ".join(bad))
        if kind == "release_erasure" and self.round15:  # FIX102, I21 (R15-B): a release that says it worked sends something
            conn = self._conn()
            try:
                letters = [str(r[0]) for r in conn.execute(
                    "SELECT state FROM requests WHERE case_id = ? AND kind = 'erasure_objection'", (int(case["id"]),))]
            finally:
                conn.close()
            bad = check_i21(letters)
            if bad:
                raise Violation("I21", step, f"release_erasure on {ref}: " + "; ".join(bad))
            if self.check16:
                self.released.add(ref)  # FIX107b (16b-2): the next real run must send what the person released
        if kind == "complaint_filed":
            self.filed_outside.pop(ref, None)
        if kind == "complaint_filed" and ref in self.closed_seen:
            self.closed_seen[ref] = "complaint_filed"  # the person's recorded filing is the one move a closed case may make (I3)
        if kind == "close" and ref in self.closed_seen and facts["stage"] == "complaint_filed":
            self.closed_seen[ref] = "closed_by_human"  # FIX85: the person closing a filed case is the other legal move (I3)
        if kind == "cancel_pending":
            conn = self._conn()
            try:
                self._excuse(conn, ref)  # the silence that follows is the person's choice (I5)
            finally:
                conn.close()
        if kind == "complaint_filed":
            conn = self._conn()
            try:
                self.filed_sent[ref] = self._sent_of_case(conn, ref)
            finally:
                conn.close()

    # -- a run ---------------------------------------------------------------
    def _run(self, real: bool, step: int) -> None:
        conn = self._conn()
        try:
            before_stages = self._stages(conn)
            before_sent = self._sent_ids(conn)
            i32_before = self._i32_watch(conn) if real else None  # R42: I32 on every real run of every sequence
            i33_before = self._i33_watch(conn) if real else None  # R44: I33 on every real run of every sequence
        finally:
            conn.close()
        closed_before = {ref for ref, stage in before_stages.items() if is_closed(stage)}
        mark = len(self.server.messages)
        outbox_before = self._outbox()
        snap_before = self._snapshot() if not real and self._deep(step) else None
        code, data, _report = routine._execute(send=real, offline=True)
        if self.round14:  # FIX91b: a run's exit code and step errors are not thrown away
            bad = run_failures(code, data)
            others = bad
            if bad:
                if self._bounce_stop():
                    # R31 (part 3.4): heal.auto_pause stopped the program, rightly.  R32 (F4): only the paused exit is excused,
                    # and the checks of this step still run; ``execute`` ends the sequence after them (only a person resumes)
                    others = [item for item in bad if item not in PAUSED_EXIT]
                    if not others:
                        self.stop_pending = step
                if others:
                    raise Violation("R5", step, "the run did not finish cleanly: " + "; ".join(bad))
        conn = self._conn()
        try:
            if real:
                if self.round19:
                    self._check_i29b(conn, step)
                    self._check_i30(conn, step)
                if self.round20:
                    self._check_i31(conn, step)
                refs =self._smtp_case_refs(mark)
                closed_now = {ref for ref, stage in self._stages(conn).items() if is_closed(stage)}
                bad = check_i1(closed_before | closed_now, refs)
                if bad:
                    raise Violation("I1", step, f"letter sent on closed case {bad}")
                self._check_silence_letters(conn, before_sent, step)
                self._check_i32(conn, i32_before, step)
                self._check_i33(conn, i33_before, step)
                self._check_i34(conn, i33_before, step)
                self._check_release_sent(conn, step)
                if self.round17:
                    self._check_i26(conn, step)
                    self._check_i27(conn, step)
                if self.round18:
                    self._check_i28(conn, step)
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

    _BOUNCE_REASON = re.compile(r"bounce rate [0-9]+\.[0-9]+ over limit [0-9]+\.[0-9]+")

    def _bounce_stop(self) -> bool:
        """R31 (part 3.4): is the stop of this run the bounce-rate stop of ``heal.auto_pause``, and right?

        Both must hold: the first line of the stop file (``paths.KILL_NAME``) is the reason auto_pause writes, and the model's
        own count says the rate is over the limit: the latest ``heal.PAUSE_WINDOW`` letters in state sent or bounced (newest
        ``updated_at`` first, then id; only those after the ``last_resume`` file), at least ``heal.PAUSE_MIN_SENDS`` of them,
        bounced ones over ``pause_if_bounce_rate_over`` of the safety file.  Any other stop (the mailer's own, a stop file
        written by hand, a rate the rows do not bear out) is not excused and stays R5."""
        try:
            first = (self.home / paths.KILL_NAME).read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            return False
        if not self._BOUNCE_REASON.fullmatch(first):
            return False
        try:
            since = heal._parse((self.home / "last_resume").read_text(encoding="utf-8").splitlines()[0])
        except (OSError, IndexError):
            since = None
        conn = self._conn()
        try:
            rows = conn.execute("SELECT state, updated_at FROM requests WHERE state IN ('sent', 'bounced') "
                                "ORDER BY updated_at DESC, id DESC").fetchall()
        finally:
            conn.close()
        window = []
        for row in rows:
            if since is not None:
                when = heal._parse(row["updated_at"])
                if when is None or when <= since:
                    continue
            window.append(row)
            if len(window) == heal.PAUSE_WINDOW:
                break
        if len(window) < heal.PAUSE_MIN_SENDS:
            return False
        limit = float(safety.load_safety()["pause_if_bounce_rate_over"])
        return sum(1 for row in window if row["state"] == "bounced") / len(window) > limit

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
        letters, chain_letters = [], []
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
            if self.round16:  # FIX107b (16b-1): the same read over the whole chain, not the parent letter alone
                chain_rows = self._chain_response_rows(conn, req["case_id"], str(parent["ref"]))
                chain_dues = [d for d in (_local_day(r["due_date"]) for r in chain_rows) if d is not None]
                chain_letters.append({
                    "ref": str(req["ref"]), "sent_on": _local_day(req["sent_at"]) or self.day,
                    "valid_due": max(chain_dues) if chain_dues else None,
                    "paused": any(r["status"] == "open" and r["paused_from"] for r in chain_rows)})
        bad = check_i2(letters)
        if bad:
            raise Violation("I2", step, f"silence letter before the valid date plus grace: {bad}")
        bad = check_i2(chain_letters)
        if bad:
            raise Violation("I25", step, f"silence letter before the chain's current response date plus grace: {bad}")

    def _check_release_sent(self, conn, step: int) -> None:
        """I21 through the send (FIX107b, 16b-2): the real run after a release leaves an erasure letter waiting or sent.
        At the release itself a ``planned`` row counts as live; this run is the send that row was waiting for."""
        released, self.released = self.released, set()
        for ref in sorted(released):
            case = conn.execute("SELECT id, stage FROM cases WHERE ref = ?", (ref,)).fetchone()
            if case is None or is_closed(str(case["stage"])):
                continue
            # R31 (part 3.3): a released letter the mail server rejected (bounced, reason smtp 5xx) with a dead_address task keyed on
            # THAT letter (mailer.py) went to the broker and was refused there: the release did its work, the person has the task.
            # Only that exact state is read as sent; a bounce by mail, a 4xx, or a rejected letter with no task of its own stays I21.
            keyed = {str(r[0]) for r in conn.execute("SELECT task_key FROM human_tasks WHERE case_id = ? AND "
                                                     "kind = 'dead_address'", (int(case["id"]),))}
            bad = check_i21([
                "sent" if (str(r["state"]) == "bounced" and str(r["state_reason"] or "").startswith("smtp 5")
                           and str(r["ref"]) in keyed) else str(r["live"])
                for r in conn.execute(
                    "SELECT ref, state, state_reason, CASE WHEN state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3 "
                    "THEN 'planned' ELSE state END AS live FROM requests WHERE case_id = ? AND kind = 'erasure_objection'",
                    (int(case["id"]),))])  # a retry still waits
            if bad:
                raise Violation("I21", step, f"the run after the release on {ref}: " + "; ".join(bad))

    def _i32_watch(self, conn) -> dict:
        """I32 (R42), read before a real run: each open ``more_info`` task with a pause stamp (``_i32_tasks``), and the ids
        of the sent letters and of the silence packs already there."""
        return {"tasks": self._i32_tasks(conn), "sent": self._sent_ids(conn),
                "packs": {int(r[0]) for r in conn.execute("SELECT id FROM complaints")}}

    @staticmethod
    def _i32_tasks(conn) -> list:
        """I32: each open ``more_info`` task with a pause stamp and the request whose demand opened it (the product's own
        attribution, ``followup._reply_request``).  Read before a real run and, for the tasks the run opened, after it."""
        tasks = []
        for task in conn.execute(
                "SELECT t.id, t.case_id, t.payload_json, c.ref FROM human_tasks t JOIN cases c ON c.id = t.case_id "
                "WHERE t.kind = 'more_info' AND t.status = 'open' ORDER BY t.id").fetchall():
            payload = json.loads(task["payload_json"] or "{}")
            if not payload.get("paused_from") or not str(payload.get("message_id") or "").isdigit():
                continue  # no pause stamp: the demand paused no date (it came after the date, or before any letter)
            message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(payload["message_id"]),)).fetchone()
            request = None if message is None else followup._reply_request(conn, int(task["case_id"]), message)
            if request is None:
                continue
            tasks.append({"case": str(task["ref"]), "case_id": int(task["case_id"]), "task": int(task["id"]),
                          "request": str(request["ref"]), "kind": str(request["kind"])})
        return tasks

    def _check_i32(self, conn, before: dict, step: int) -> None:
        """I32 (R42, finding A), after a real run: see ``check_i32``."""
        watch = []
        for item in i32_judged_tasks(before["tasks"], self._i32_tasks(conn)):  # R42d: also a task the run opened
            status = conn.execute("SELECT status FROM human_tasks WHERE id = ?", (item["task"],)).fetchone()
            new_sent = [(str(r["ref"]), str(r["kind"]), str(r["parent_ref"] or "")) for r in conn.execute(
                "SELECT id, ref, kind, parent_ref FROM requests WHERE case_id = ? AND sent_at IS NOT NULL "
                "AND kind IN ('reminder', 'erasure_objection', 'readdress') ORDER BY id", (item["case_id"],)).fetchall()
                if int(r["id"]) not in before["sent"]]
            # R42c: each silence and each new pack is the task's only when it rests on the task's letter (i32_rests_on)
            details = [json.loads(i["detail_json"] or "{}") for i in conn.execute(
                "SELECT detail_json FROM incidents WHERE kind = 'silence' AND case_id = ? ORDER BY id", (item["case_id"],))]
            parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in conn.execute(
                "SELECT ref, parent_ref FROM requests WHERE case_id = ? AND kind = 'reminder'", (item["case_id"],))}
            new_packs = [str(pack["reason"]) for pack in conn.execute(
                "SELECT id, reason FROM complaints WHERE case_id = ? ORDER BY id", (item["case_id"],)).fetchall()
                if int(pack["id"]) not in before["packs"]]
            on_silence, packs = i32_rests_on(item["request"], details, parents, new_packs)
            reminders, erasure = i32_letters(item["request"], new_sent, parents, on_silence)  # R42d: readdress too
            watch.append({
                "case": item["case"], "task": item["task"], "request": item["request"],
                "still_open": status is not None and str(status["status"]) == "open",
                "reminders": reminders, "erasure": erasure, "packs": packs})
        bad = check_i32(watch)
        if bad:
            raise Violation("I32", step, "; ".join(bad))

    @staticmethod
    def _chain_response_rows(conn, case_id: int, ref: str) -> list:
        """The live response rows (statutory and extended) of every access or readdress letter in the chain of *ref*.

        Round 27 (Q6, D2): the erasure letter and a letter by hand are each their own request, as in ``_check_i26``: the walk of
        ``parent_ref`` ends at them, and their own response date is the date of their own chain (a reminder of the erasure letter is
        not read against the access chain's date)."""
        rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (case_id,)).fetchall()
        hand = {str(r["ref"]) for r in rows if r["kind"] in ("objection_dm", "erasure_objection")}
        parents = {str(r["ref"]): ("" if str(r["ref"]) in hand else str(r["parent_ref"] or "")) for r in rows}
        root = chain_root(parents, ref)
        ids = [int(r["id"]) for r in rows
               if r["kind"] in ("access", "readdress", "erasure_objection", "objection_dm")
               and chain_root(parents, str(r["ref"])) == root]
        if not ids:
            return []
        return conn.execute(
            "SELECT due_date, status, paused_from FROM deadlines WHERE kind IN ('statutory_response', "
            f"'extended_response') AND status != 'cancelled' AND request_id IN ({', '.join('?' for _ in ids)})",
            ids).fetchall()

    # -- after every step ----------------------------------------------------
    def check_state(self, step: int) -> None:
        conn = self._conn()
        try:
            if step in self.capture:  # read first: the invariants below may stop the run at this very step
                self.obl[step] = self._obligations(conn)
                self.sent_at[step] = frozenset(
                    (index, str(req["kind"])) for index, case in enumerate(self._cases(conn))
                    for req in conn.execute("SELECT kind FROM requests WHERE case_id = ? AND sent_at IS NOT NULL",
                                            (int(case["id"]),)))
            now = self._stages(conn)
            bad = check_i3(self.closed_seen, now)
            if bad:
                raise Violation("I3", step, f"closed case changed: {bad} "
                                f"{[(self.closed_seen[r], now[r]) for r in bad]}")
            for ref, value in now.items():
                if is_closed(value) and ref not in self.closed_seen:
                    self.closed_seen[ref] = value
                    self.letters_at_close[ref] = self._letter_ids(conn, ref)
            if self.round15:  # FIX102, I22: no letter row is made for a case once it is closed
                bad = check_i22({ref: self._letter_ids(conn, ref) - ids for ref, ids in self.letters_at_close.items()})
                if bad:
                    raise Violation("I22", step, "; ".join(bad))
            bad = check_i6([(r["ref"], r["parent_ref"], r["state"]) for r in conn.execute(
                "SELECT c.ref AS ref, r.parent_ref, r.state FROM requests r "
                "JOIN cases c ON c.id = r.case_id WHERE r.kind = 'reminder'")])
            if bad:
                raise Violation("I6", step, f"more than one reminder for {bad}")
            self._check_i10(conn, step)
            self._check_i5(conn, step)
            if self.round14:
                self._check_round14(conn, step, now)
                self._check_i18(conn, step)
            if self.round15:
                self._check_i23(conn, step)
                if self._now_kind == "run_real":
                    self._check_i20(conn, step)
            if self.check16 and self._now_kind == "run_real":
                self._check_i24(conn, step)
            root = self.home / "complaints"
            for pack in (sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else ()):
                self.pack_day.setdefault(pack, self.day)  # the day the text was written
            # A pack's text is read once, at the step it first shows (FIX97): in a sparse run (every 5th step) it
            # used to be read steps later, after a review had changed the replies the text was written against,
            # so the verdict depended on the interval and not on the product.
            self._check_i4(conn, step)
            if step == self.reach_at:
                self.reached = self._reach(conn)
            if step >= self.last:
                if self.round14:  # the code paths of rounds 13 and 14 are read at the end, the drain included
                    self.reached = self.reached | self._paths(conn)
                if self.stop_pending is None:  # R32 (F4): I11 and I12 judge a drained home (every open case has an outcome, the
                    # owed erasure letter left); a home the bounce-rate stop paused is never drained, so they are not judged on it
                    self._check_i11(conn, step)
                    self._check_i12(conn, step)
        finally:
            conn.close()

    def _obligations(self, conn) -> frozenset:
        """What is still to come in each case, for C1: letters waiting to go, open response windows, ready packs.
        Cases are named by their index (the refs are random per home).  Sent letters and done tasks are not in it."""
        out = set()
        for index, case in enumerate(self._cases(conn)):
            cid = int(case["id"])
            for req in conn.execute("SELECT kind, state, state_reason, attempts FROM requests WHERE case_id = ?",
                                    (cid,)):
                if req["state"] in PENDING or (req["state"] == "failed" and req["attempts"] < 3
                                               and str(req["state_reason"] or "").startswith("tempfail")):
                    out.add(("letter", index, str(req["kind"]), "waiting"))
            for row in conn.execute("SELECT kind, due_date FROM deadlines WHERE case_id = ? AND status = 'open' "
                                    "AND kind IN ('statutory_response', 'extended_response')", (cid,)):
                out.add(("window", index, str(row["kind"]), str(row["due_date"])))
            for row in conn.execute("SELECT reason FROM complaints WHERE case_id = ? AND status = 'ready'", (cid,)):
                out.add(("pack", index, str(row["reason"]), "ready"))
        return frozenset(out)

    def _reach_at_stop(self, step: int) -> None:
        """A round-14 sequence that stopped on a violation still counts the states and paths it passed through
        (FIX91b).  The strict checks stop the very sequences that build the states a reach table is about: before
        this the table showed 0% for a state the generator built, because the run ended on its finding first."""
        conn = self._conn()
        try:
            found = set(self.reached)
            if step <= self.reach_at:  # stopped before the state was read (or at it): the state it was in counts
                found |= self._reach(conn)
            self.reached = found | self._paths(conn)
        finally:
            conn.close()

    def _has_live_task(self, conn, case) -> bool:
        """An open task of the case; in a round-14 run only one that is still the case's obligation (``task_is_live``)."""
        kinds = [str(row[0]) for row in conn.execute(
            "SELECT kind FROM human_tasks WHERE case_id = ? AND status = 'open'", (case["id"],))]
        return any(task_is_live(kind, str(case["stage"])) for kind in kinds) if self.round14 else bool(kinds)

    def _check_round14(self, conn, step: int, stages: dict) -> None:
        """I13 to I17 (FIX91): the letters of each chain, the stage against its letters, no letter after a filing."""
        letters, cases = [], []
        for case in self._cases(conn):
            rows = conn.execute(
                "SELECT ref, kind, parent_ref, sent_at, state_reason, CASE WHEN state = 'failed' AND state_reason LIKE "
                "'tempfail%' AND attempts < 3 THEN 'planned' ELSE state END AS state "  # a retry still waits
                "FROM requests WHERE case_id = ?", (case["id"],)).fetchall()
            parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
            letters += [{"ref": str(r["ref"]), "kind": str(r["kind"]), "parent": str(r["parent_ref"] or ""),
                         "root": chain_root(parents, str(r["ref"])), "sent": r["sent_at"] is not None}
                        for r in rows]
            # A letter that failed its last attempt has an open dead_address task: it is in a person's hands, like
            # the held draft, so the stage that says it is queued is true (FIX97, a model correction: the letter
            # exists, only I16's "planned or sent" list did not know the task).
            has_task = conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'dead_address' "
                                    "AND status = 'open'", (case["id"],)).fetchone() is not None
            # R30 (FIX175): the same for a letter the mail server rejected (state bounced, reason smtp 5xx) when a dead_address
            # task keyed on THAT letter exists, open, done or dismissed (mailer.py): I16 judges the label only, which stays
            # erasure_queued (a known minor fault); silence is judged by I5 and I11, which are not touched
            keyed = {str(r[0]) for r in conn.execute("SELECT task_key FROM human_tasks WHERE case_id = ? AND "
                                                     "kind = 'dead_address'", (case["id"],))}
            cases.append({"ref": str(case["ref"]), "stage": str(case["stage"]), "erasure_states": [
                "planned" if (has_task and r["state"] == "failed") or (
                    r["state"] == "bounced" and str(r["state_reason"] or "").startswith("smtp 5")
                    and str(r["ref"]) in keyed) else str(r["state"])
                for r in rows if r["kind"] == "erasure_objection"],
                "open_draft": conn.execute(
                    "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' AND status = 'open'",
                    (case["id"],)).fetchone() is not None})
        sent_now = {ref: self._sent_of_case(conn, ref) for ref in self.filed_sent}
        before, self.stage_prev = self.stage_prev, dict(stages)
        for name, bad in (("I13", check_i13(letters)), ("I14", check_i14(letters)),
                          ("I15", check_i15(self.filed_sent, sent_now)), ("I16", check_i16(cases, self._excused(conn))),
                          ("I17", check_i17(before, stages))):
            if bad:
                raise Violation(name, step, "; ".join(bad))

    def _check_i18(self, conn, step: int) -> None:
        """I18: every reply the effect read as the answer to the access request counts for it in the deadline."""
        items = []
        for case in self._cases(conn):
            cid = int(case["id"])
            if str(case["ref"]) in getattr(self, "held", ()):
                continue  # FIX141: a held case keeps what its earlier handling recorded; its rows are not read again
            access = conn.execute("SELECT * FROM requests WHERE case_id = ? AND kind = 'access' "
                                  "ORDER BY id LIMIT 1", (cid,)).fetchone()
            if access is None or not access["sent_at"]:
                continue
            counted = {str(when) for when in followup._substantive_replies(conn, cid, access)}
            for row in conn.execute(
                    "SELECT m.received_at AS at, m.request_id, m.match_method FROM incidents i "
                    "JOIN messages m ON m.id = i.message_id WHERE i.case_id = ? AND i.kind = 'data_held' "
                    "AND m.needs_review = 0", (cid,)):
                # The model's own reading of the attribution rule (FIX99): a reply threaded by In-Reply-To answers
                # that request; any other reply answers the latest request sent before it.  Only an answer to the
                # access request or to its reminders (one chain) is the effect's "answer to the access request";
                # a reply to a letter by hand and its reminder is not (the old query took every unlinked reply for
                # one, which is what E2 reported after FIX99 had made the two readings the same).
                if row["request_id"] is not None and row["match_method"] == "in_reply_to":
                    answered = conn.execute("SELECT * FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
                else:
                    answered = conn.execute(
                        "SELECT * FROM requests WHERE case_id = ? AND sent_at IS NOT NULL AND sent_at < ? "
                        "ORDER BY sent_at DESC, id DESC LIMIT 1", (cid, str(row["at"]))).fetchone()
                seen_refs = set()
                while (answered is not None and answered["kind"] == "reminder" and answered["parent_ref"]
                       and answered["ref"] not in seen_refs):
                    seen_refs.add(answered["ref"])
                    answered = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                                            (answered["parent_ref"], cid)).fetchone()
                if answered is None or answered["id"] != access["id"]:
                    continue
                items.append({"case": case["ref"], "at": str(row["at"]), "counted": str(row["at"]) in counted})
        bad = check_i18(items)
        if bad:
            raise Violation("I18", step, "; ".join(bad))

    def _check_i23(self, conn, step: int) -> None:
        cases = [{"ref": str(case["ref"]), "stage": str(case["stage"]),
                  "erasure_sent": conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                                               "AND state = 'sent'", (int(case["id"]),)).fetchone() is not None}
                 for case in self._cases(conn)]
        bad = check_i23(cases)
        if bad:
            raise Violation("I23", step, "; ".join(bad))

    def _paths(self, conn) -> set:
        """The code paths (``PATH_SQL``, and ``PATH_SQL16`` in a round-16 sequence) this sequence has passed through."""
        sql = dict(PATH_SQL, **PATH_SQL16) if self.paths16 else PATH_SQL
        if self.paths17:
            sql = dict(sql, **PATH_SQL17)
        if self.paths18:
            sql = dict(sql, **PATH_SQL18)
        if self.paths19:
            sql = dict(sql, **PATH_SQL19, **PATH_SQL20)
        return {key for key, text in sql.items() if conn.execute(text).fetchone() is not None}

    def _check_i26(self, conn, step: int) -> None:
        """I26 (FIX112): read after a real run, which is the send path.  A reminder's chain date is read once, when it is
        first seen sent (a later extension moves the date for the NEXT reminder, not for this one); the model's own read:
        the newest live response row of every letter in the chain, not the product's ``chain_current_response``."""
        items = []
        for case in self._cases(conn):
            rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (int(case["id"]),)).fetchall()
            parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
            for req in rows:
                if req["kind"] != "reminder" or req["state"] != "sent" or not req["sent_at"]:
                    continue
                ref = str(req["ref"])
                if ref not in self.reminder_chain:
                    # FIX122 (round-18 D, seed 145): a letter by hand (objection_dm) is its own request with its own
                    # response date, though it carries a parent_ref: it ends the walk, so its reminder and the reminder
                    # of the access letter (the same date by the stand-still clock) are two chains, not one
                    # FIX156 (round 26, D2): the erasure letter is its own request too (the owner's N1 ruling, as in v0.3.1): its
                    # reminder and the reminder of an access letter whose date is close to it are two chains, not one
                    hand = {str(r["ref"]) for r in rows if r["kind"] in ("objection_dm", "erasure_objection")}
                    root = chain_root({k: ("" if k in hand else v) for k, v in parents.items()}, ref)
                    # FIX118 (round-18 D): the walk of ``chain_root`` follows parent_ref through a letter by hand
                    # (objection_dm) too, and that letter has its own response date; the date set left it out, so a
                    # reminder of it was stamped with the erasure letter's older date (seed 917103).  And only the
                    # letters that had left when the reminder did: a letter by hand sent in the same run AFTER the reminder
                    # makes a date the reminder never chased
                    ids = [int(r["id"]) for r in rows
                           if r["kind"] in ("access", "readdress", "erasure_objection", "objection_dm")
                           and chain_root({k: ("" if k in hand else v) for k, v in parents.items()}, str(r["ref"])) == root
                           and (r["sent_at"] or "") != "" and str(r["sent_at"]) <= str(req["sent_at"])]
                    dues = [d for d in (_local_day(r["due_date"]) for r in conn.execute(
                        "SELECT due_date FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') "
                        f"AND status != 'cancelled' AND request_id IN ({', '.join('?' for _ in ids)})", ids))
                        if d is not None]
                    self.reminder_chain[ref] = (f"{case['ref']} from {root}", max(dues).isoformat() if dues else "none")
                items.append({"chain": self.reminder_chain[ref][0], "date": self.reminder_chain[ref][1], "ref": ref})
        bad = check_i26(items)
        if bad:
            raise Violation("I26", step, "; ".join(bad))

    def _check_i27(self, conn, step: int) -> None:
        """I27 (FIX112): read after a real run.  A reminder window that has ended and was answered by no reply on or before
        its last day reads missed; the days are the model's own (``_reply_days``), not ``followup._substantive_replies``."""
        windows = []
        for case in self._cases(conn):
            cid = int(case["id"])
            for window in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND kind = 'reminder_window'",
                                       (cid,)).fetchall():
                due = _local_day(window["due_date"])
                reminder = conn.execute("SELECT * FROM requests WHERE id = ?", (window["request_id"],)).fetchone()
                if due is None or due >= self.day or reminder is None or not reminder["parent_ref"]:
                    continue
                days = self._reply_days(conn, str(reminder["parent_ref"]))
                windows.append({"case": case["ref"], "due": due, "status": str(window["status"]), "days": days})
        bad = check_i27(windows)
        if bad:
            raise Violation("I27", step, "; ".join(bad))

    def _check_i28(self, conn, step: int) -> None:
        """I28 (FIX118): read after a real run.  The model's own read of a chain: its letters follow ``parent_ref`` up to the
        first letter (``chain_root``); the dates are the response rows of the access, readdress, erasure and by-hand letters
        of it that are not cancelled, the windows are those of its reminders."""
        held = set()
        for marker in conn.execute("SELECT key FROM meta WHERE key LIKE ?", (followup._HELD_REMINDER_PREFIX + "%",)):
            tail = str(marker["key"])[len(followup._HELD_REMINDER_PREFIX):]
            row = conn.execute("SELECT case_id FROM deadlines WHERE id = ?", (int(tail) if tail.isdigit() else -1,)).fetchone()
            if row is not None:
                held.add(int(row[0]))
        excused = self._excused(conn)
        chains = []
        for case in self._cases(conn):
            cid = int(case["id"])
            if (is_closed(str(case["stage"])) or case["paused_at"] is not None or str(case["ref"]) in excused
                    or cid in held or self._has_live_task(conn, case)
                    or conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND (state IN (?, ?, ?, ?) OR "
                                    "(state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3))",
                                    (cid, *PENDING)).fetchone()):
                continue
            rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (cid,)).fetchall()
            parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
            packs = conn.execute("SELECT 1 FROM complaints WHERE case_id = ? AND status != 'withdrawn'", (cid,)).fetchall()
            by_root: dict[str, list] = {}
            for req in rows:
                by_root.setdefault(chain_root(parents, str(req["ref"])), []).append(req)
            for root, members in sorted(by_root.items()):
                dated = [int(r["id"]) for r in members if r["kind"] in ("access", "readdress", "erasure_objection", "objection_dm")]
                reminders = [r for r in members if r["kind"] == "reminder"]
                if not dated:
                    continue
                marks = ", ".join("?" for _ in dated)
                dates = conn.execute(
                    "SELECT due_date, status FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') "
                    f"AND status != 'cancelled' AND request_id IN ({marks})", dated).fetchall()
                newest = max((_local_day(d["due_date"]) for d in dates if _local_day(d["due_date"]) is not None),
                             default=None)
                windows = [str(w["status"]) for r in reminders for w in conn.execute(
                    "SELECT status FROM deadlines WHERE kind = 'reminder_window' AND request_id = ?", (int(r["id"]),))]
                reminded = newest is not None and any(
                    r["sent_at"] and _local_day(r["sent_at"]) is not None and _local_day(r["sent_at"]) >= newest
                    for r in reminders)
                chains.append({"case": case["ref"], "chain": root, "dates": [str(d["status"]) for d in dates],
                               "windows": windows, "reminded": reminded, "packs": len(packs)})
        bad = check_i28(chains)
        if bad:
            raise Violation("I28", step, "; ".join(bad))

    def _check_i29b(self, conn, step: int) -> None:
        """I29 (FIX126, item 2): a letter that may have left (an open ``unknown_outcome`` task, or a reply threaded on it) is
        never cancelled, and one a reply was threaded on has its ``sent_at``."""
        letters = []
        for case in self._cases(conn):
            if is_closed(str(case["stage"])):
                continue
            cid = int(case["id"])
            proved = {int(m["request_id"]) for m in conn.execute(
                "SELECT request_id FROM messages WHERE direction = 'in' AND case_id = ? AND needs_review = 0 "
                "AND request_id IS NOT NULL AND classification != 'bounce'", (cid,))}
            unknown = set()
            for t in conn.execute("SELECT payload_json FROM human_tasks WHERE case_id = ? AND kind = 'unknown_outcome' "
                                  "AND status = 'open'", (cid,)):
                unknown.add(str(json.loads(t[0] or "{}").get("request_ref")))
            for letter in conn.execute("SELECT * FROM requests WHERE case_id = ?", (cid,)).fetchall():
                ref = str(letter["ref"])
                if letter["kind"] in ("readdress", "reminder"):
                    letters.append({"ref": ref, "sent": letter["sent_at"] is not None, "state": str(letter["state"]),
                                    "open_unknown": ref in unknown,
                                    "proved": letter["kind"] == "readdress" and int(letter["id"]) in proved})
        bad = check_i29b(letters)
        if bad:
            raise Violation("I29", step, "; ".join(bad))

    def _check_i31(self, conn, step: int) -> None:
        """I31 (FIX131): every response row of an open case, its stored status against the product's one outcome function."""
        items = []
        for case in self._cases(conn):
            if is_closed(str(case["stage"])) or str(case["ref"]) in getattr(self, "held", ()):
                continue  # FIX141: a held case keeps the rows it had at the correction (H2 judges them), none is read again
            for row in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND status IN ('met', 'open', 'missed') "
                                    "AND kind IN (?, ?, 'reminder_window') ORDER BY id",  # FIX135: the window row too
                                    (int(case["id"]), *RESPONSE_KINDS)):
                items.append({"case": case["ref"], "row": int(row["id"]), "due": row["due_date"], "stored": row["status"],
                              "outcome": followup.deadline_outcome(conn, row)[0],
                              "was_missed": int(row["id"]) in self.missed_rows})
                if row["status"] == "missed":
                    self.missed_rows.add(int(row["id"]))
        bad = check_i31(items)
        if bad:
            raise Violation("I31", step, "; ".join(bad))

    def _check_i30(self, conn, step: int) -> None:
        """I30 (FIX126): the withdrawn ``silence_erasure`` packs of the open cases, against the replies that came after the
        first erasure letter left (``check_i30``)."""
        packs = []
        for case in self._cases(conn):
            if is_closed(str(case["stage"])):
                continue
            cid = int(case["id"])
            first = conn.execute("SELECT MIN(sent_at) FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                                 "AND sent_at IS NOT NULL", (cid,)).fetchone()[0]
            for pack in conn.execute("SELECT reason FROM complaints WHERE case_id = ? AND reason = 'silence_erasure' "
                                     "AND status = 'closed'", (cid,)):
                packs.append({"case": case["ref"], "reason": pack["reason"], "first_sent": first, "replies": [
                    str(m[0]) for m in conn.execute(
                        "SELECT received_at FROM messages WHERE direction = 'in' AND case_id = ? AND needs_review = 0 "
                        "AND classification IN (?, ?, ?)", (cid, *CASE_WIDE))]})
        bad = check_i30(packs)
        if bad:
            raise Violation("I30", step, "; ".join(bad))

    def _check_i24(self, conn, step: int) -> None:
        """I24 (FIX107): read after a run, which is when the send gate has looked at the erasure letter.  The ground is
        the model's own: the chain's newest live response row, not the product's ``silence_verdict``."""
        letters = []
        for case in self._cases(conn):
            if is_closed(str(case["stage"])):
                continue
            cid = int(case["id"])
            rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (cid,)).fetchall()
            parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
            replaced = any(r["kind"] == "erasure_objection" and (r["state"] in PENDING or r["state"] == "sent")
                           for r in rows) or conn.execute(  # FIX107b: a draft waiting for the person follows the silence up
                "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' AND status = 'open'",
                (cid,)).fetchone() is not None
            for gone in rows:
                if (gone["kind"] != "erasure_objection" or gone["state"] != "cancelled"
                        or not str(gone["state_reason"] or "").startswith("send gate:")):
                    continue
                root = chain_root(parents, str(gone["ref"]))
                chain = [r for r in rows if r["kind"] in ("access", "readdress", "reminder")
                         and chain_root(parents, str(r["ref"])) == root]
                answered = any(self._reply_days(conn, str(r["ref"])) for r in chain if r["kind"] != "reminder")
                marks = ", ".join("?" for _ in chain)
                live = conn.execute(
                    "SELECT * FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') "
                    f"AND status != 'cancelled' AND request_id IN ({marks}) ORDER BY id DESC",
                    [int(r["id"]) for r in chain]).fetchone() if chain else None
                due = _local_day(live["due_date"]) if live is not None else None
                ground = (not answered and live is not None and due is not None and live["paused_from"] is None
                          and self.day > due + _dt.timedelta(days=GRACE_DAYS))
                letters.append({"case": str(case["ref"]), "reason": str(gone["state_reason"]), "ground": ground,
                                "replaced": replaced})
        bad = check_i24(letters)
        if bad:
            raise Violation("I24", step, "; ".join(bad))

    def _check_i20(self, conn, step: int) -> None:
        """I20 (FIX102): read after a run, which is when the product has applied what was reviewed (between a review
        and the next run a window that has passed legitimately still reads unanswered)."""
        windows = []
        for case in self._cases(conn):
            cid = int(case["id"])
            for window in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND kind = 'reminder_window' "
                                       "AND status != 'cancelled'", (cid,)).fetchall():
                reminder = conn.execute("SELECT * FROM requests WHERE id = ?", (window["request_id"],)).fetchone()
                parent = None if reminder is None else conn.execute(
                    "SELECT * FROM requests WHERE ref = ? AND case_id = ?", (reminder["parent_ref"], cid)).fetchone()
                if parent is None:
                    continue
                root = followup._chain_root(conn, parent) or parent
                days = [_local_day(at) for at in followup._substantive_replies(conn, cid, root)]
                windows.append({"case": case["ref"], "due": _local_day(window["due_date"]),
                                "outcome": followup.deadline_outcome(conn, window, self.day)[0],
                                "days": [day for day in days if day is not None]})
        bad = check_i20(windows)
        if bad:
            raise Violation("I20", step, "; ".join(bad))

    def _check_i11(self, conn, step: int) -> None:
        cases = []
        for case in self._cases(conn):
            cid = int(case["id"])
            cases.append({
                "ref": case["ref"], "stage": case["stage"], "paused": case["paused_at"] is not None,
                "pending": bool(conn.execute(
                    "SELECT 1 FROM requests WHERE case_id = ? AND (state IN (?, ?, ?, ?) OR "
                    "(state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3))",
                    (cid, *PENDING)).fetchone()),
                "open_task": self._has_live_task(conn, case),
                "has_pack": bool(conn.execute(
                    "SELECT 1 FROM complaints WHERE case_id = ?", (cid,)).fetchone())})
        findings = health.check(conn, config.load_config())
        silent = sum(1 for finding in findings if finding["code"] == "H023")
        named = " ".join(str(finding["message"]) for finding in findings if finding["code"] == "H025")
        for item, case in zip(cases, self._cases(conn)):  # R44: waiting for the person is legal only while it is shown
            pending = followup.pending_confirmations(conn, int(case["id"]), self.day)
            item["awaits_confirmation"] = bool(pending)
            item["confirmation_shown"] = all(
                followup._confirm_blocked(conn, root) or str(case["ref"]) in named or conn.execute(
                    "SELECT 1 FROM human_tasks WHERE kind = 'confirm_date' AND status = 'open' AND case_id = ? "
                    "AND task_key = ?", (int(case["id"]), str(root["ref"]))).fetchone() is not None
                for root in pending)
        bad = check_i11(cases, silent, self._excused(conn))
        if bad:
            raise Violation("I11", step, "; ".join(bad))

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
                    (cid,)).fetchone()) or (str(case["stage"]) == "new" and bool(conn.execute(
                    # R42: a first letter the scope check cancelled is planned again once its broker is back in scope
                    "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'access' AND parent_ref = '' "
                    "AND state = 'cancelled' AND state_reason = ?", (cid, routine.SCOPE_CANCELLED)).fetchone())),
                "open_task": self._has_live_task(conn, case),
                "held": cid in held})
        findings = health.check(conn, config.load_config())
        h023 = 0
        for finding in findings:
            if finding["code"] == "H023":
                match = re.match(r"(\d+)", str(finding["message"]))
                h023 = int(match.group(1)) if match else 1
        bad = check_i5(cases, h023, self._excused(conn))
        if bad:
            raise Violation("I5", step, "; ".join(bad))

    def _check_i12(self, conn, step: int) -> None:
        """I12: every case whose access request was answered with data owes an erasure letter that left."""
        cases = []
        for case in self._cases(conn):
            cid = int(case["id"])
            owed = erasure = None
            if self.round14:
                # FIX91b: data also answers the access request through its reminder, or through no request at
                # all (a reply tied to the case by its Subject only); the erasure letter is looked for anywhere
                # in the chain of the access request, whatever its parent ref
                rows = conn.execute("SELECT ref, kind, parent_ref, state FROM requests WHERE case_id = ? "
                                    "ORDER BY id", (cid,)).fetchall()
                parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
                access = next((str(r["ref"]) for r in rows if r["kind"] == "access"), None)
                for row in conn.execute(
                        "SELECT r.ref AS ref, r.kind AS kind, r.parent_ref AS parent FROM incidents i "
                        "JOIN messages m ON m.id = i.message_id LEFT JOIN requests r ON r.id = m.request_id "
                        "WHERE i.case_id = ? AND i.kind = 'data_held' ORDER BY i.id", (cid,)):
                    if row["kind"] == "access":
                        owed = str(row["ref"])
                    elif row["kind"] == "reminder" and row["parent"]:
                        owed = str(row["parent"])
                    elif row["kind"] is None and access is not None:
                        owed = access
                if owed is not None:
                    root = chain_root(parents, owed)
                    later = [str(r["state"]) for r in reversed(rows)
                             if r["kind"] == "erasure_objection" and chain_root(parents, str(r["ref"])) == root]
                    erasure = "sent" if "sent" in later else (later[0] if later else None)
            else:
                for row in conn.execute(
                        "SELECT r.ref FROM incidents i JOIN messages m ON m.id = i.message_id "
                        "JOIN requests r ON r.id = m.request_id WHERE i.case_id = ? AND i.kind = 'data_held' "
                        "AND r.kind = 'access' ORDER BY i.id", (cid,)):
                    owed = str(row[0])
                if owed is not None:
                    found = conn.execute(
                        "SELECT state FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                        "AND parent_ref = ? ORDER BY id DESC LIMIT 1", (cid, owed)).fetchone()
                    erasure = None if found is None else str(found[0])
            cases.append({
                "ref": case["ref"], "stage": case["stage"], "paused": case["paused_at"] is not None,
                "erasure_owed": owed is not None, "erasure_state": erasure,
                "open_task": self._has_live_task(conn, case)})
        bad = check_i12(cases, self._excused(conn))
        if bad:
            raise Violation("I12", step, "; ".join(bad))

    def _reach(self, conn) -> set[str]:
        """The key states (``KEY_STATES``) this sequence is in, read from what it left in the home."""
        def has(sql, *args):
            return conn.execute(sql, args).fetchone() is not None
        found = set()
        if has("SELECT 1 FROM requests WHERE kind = 'reminder' AND state = 'sent'"):
            found.add("reminder_sent")
        if has("SELECT 1 FROM requests WHERE kind = 'erasure_objection'") or has(
                "SELECT 1 FROM cases WHERE stage = 'escalation_ready'"):
            found.add("escalated")
        if has("SELECT 1 FROM complaints"):
            found.add("pack_ready")
        if has("SELECT 1 FROM cases WHERE stage = 'complaint_filed'"):
            found.add("complaint_filed")
        if has("SELECT 1 FROM deadlines WHERE kind = 'extended_response'"):
            found.add("extension")
        if has("SELECT 1 FROM requests WHERE state = 'cancelled' AND state_reason LIKE 'send gate:%'"):
            found.add("gate_cancellation")
        if has("SELECT 1 FROM human_tasks WHERE kind = 'erasure_draft'"):
            found.add("erasure_held")
        return found

    def _check_i4(self, conn, step: int) -> None:
        root = self.home / "complaints"
        if not root.is_dir():
            return
        for pack in sorted(p for p in root.iterdir() if p.is_dir()):
            if pack.name in self.packs_seen:
                continue
            # a withdrawn pack is the same text under a new folder name: I35 judged it when it was built (a pause that
            # came later does not make the text written before it false)
            renamed = pack.name.split("-withdrawn-")[0]
            old_text = renamed != pack.name and renamed in self.packs_seen
            self.packs_seen.add(pack.name)
            bad = self._pack_problems(conn, pack, strict=True)
            if old_text:
                bad = [item for item in bad if item[0] != "I35"]
            if bad:
                raise Violation(bad[0][0], step, f"{pack.name}: {bad[0][1]}")

    @staticmethod
    def _follow_up_family(conn, row) -> set:
        """Ids of the request chain *row* belongs to: its first letter and every follow-up of it (a reminder, an ID-wall
        reply, a readdress letter, however deep); the model's own walk, as the product's ``_chain_root`` (FIX125)."""
        kinds = ("reminder", "id_wall_reply", "readdress")
        root, seen = row, set()
        while root["kind"] in kinds and root["parent_ref"] and int(root["id"]) not in seen:
            seen.add(int(root["id"]))
            parent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                                  (root["parent_ref"], root["case_id"])).fetchone()
            if parent is None:
                break
            root = parent
        family, refs = {int(root["id"])}, {str(root["ref"])}
        grew = True
        while grew:
            grew = False
            for r in conn.execute("SELECT id, ref, parent_ref FROM requests WHERE case_id = ? AND kind IN (?, ?, ?)",
                                  (row["case_id"], *kinds)):
                if str(r["parent_ref"]) in refs and int(r["id"]) not in family:
                    family.add(int(r["id"]))
                    refs.add(str(r["ref"]))
                    grew = True
        return family

    @staticmethod
    def _reply_days(conn, ref: str, family: bool = False) -> list:
        """The days of the reviewed substantive replies that answer request *ref*, by the model's own rule
        (FIX73, written without ``followup._substantive_replies``): a reply counts when it arrived strictly
        after the request was sent (the test clock stands still within a day, so a reply stamped at the
        same instant as the send is not an answer, F3) and it is linked to the request or to a reminder of
        it, or it is not linked to any request and came before the next request outside the chain went out.
        With *family* a readdress letter repeats its parent's request and the product attributes a reply to the chain
        root, so the chain is the first letter and all its follow-ups, not only the reminders.
        """
        row = conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()
        if row is None or not row["sent_at"]:
            return []
        sent = str(row["sent_at"])
        chain = {int(row["id"])} | {int(r[0]) for r in conn.execute(
            "SELECT id FROM requests WHERE case_id = ? AND parent_ref = ? AND kind = 'reminder'",
            (row["case_id"], ref))}
        if family:
            chain = Runner._follow_up_family(conn, row)
            # a readdress letter repeats the request: a reply from before it left, after the first letter, answers the
            # chain and the pack says so (R20-A), so the reply is read from the first letter's send
            sent = min([sent] + [str(r[0]) for r in conn.execute(
                "SELECT sent_at FROM requests WHERE id IN (%s) AND sent_at IS NOT NULL" % ", ".join("?" for _ in chain),
                tuple(chain))])
        until = next((str(r[0]) for r in conn.execute(
            "SELECT sent_at FROM requests WHERE case_id = ? AND sent_at > ? AND id NOT IN (%s) "
            "ORDER BY sent_at, id" % ", ".join("?" for _ in chain), (row["case_id"], sent, *chain))), None)
        days = []
        for m in conn.execute(
                "SELECT received_at, request_id FROM messages WHERE direction = 'in' AND case_id = ? "
                "AND needs_review = 0 AND classification IN (?, ?, ?, ?)", (row["case_id"], *SUBSTANTIVE)):
            at = str(m["received_at"])
            if at <= sent:
                continue
            if m["request_id"] is None:
                if until is not None and at > until:  # the second the next letter left is still the earlier one's (m1)
                    continue
            elif int(m["request_id"]) not in chain:
                continue
            days.append(_local_day(at) or _dt.date.max)
        return days

    def _pack_problems(self, conn, pack: Path, strict: bool = False) -> list[tuple[str, str]]:
        """``(invariant, text)`` pairs: I9 for a sentence that names no request or marks a deadline
        met without a reply to its request; I4 when text and timeline disagree or contradict a reply.

        *strict* (a real run, round 13) adds the two date checks of I4: no "ended on" a date after the
        text's own date, and no "a reply was recorded in time" unless ``followup._substantive_replies``
        finds one for that request on or before its date.  They need the full schema."""
        text = (pack / "complaint.txt").read_text(encoding="utf-8")
        rows = list(csv.reader(io.StringIO((pack / "timeline.csv").read_text(encoding="utf-8"))))[1:]
        problems: list[tuple[str, str]] = []
        sentences = []
        text_day = self.pack_day.get(pack.name) if strict else None
        ended, met = [], []
        claimed: set[int] = set()
        for date, direction, kind, ref, _cls, detail in rows:
            if direction != "deadline" or kind not in RESPONSE_KINDS:
                continue
            outcome = detail.rsplit("; ", 1)[-1]
            changed = strict and self._chain_changed(conn, ref)  # I35 needs the full schema, as the strict I4 checks
            if changed and outcome != "date_changed":  # R45 (rule 2), I35: a changed chain never states its date
                problems.append(("I35", f"timeline row of {ref} due {date} says {outcome}, but a pause or a web form "
                                 "changed the date of its chain: no response date may be stated for it"))
            if outcome == "date_changed":
                if strict and not changed:
                    problems.append(("I35", f"timeline says the date of {ref} was changed, but its chain has no "
                                     "changed date"))
                found = []
                for lang in ("en", "pt"):
                    label = complaints._DEADLINE_LABEL[lang].get(kind, kind)
                    said_words = complaints._FACT[lang]["date_changed"]
                    found = [(n, ln) for n, ln in enumerate(text.splitlines())
                             if f"{ref} ({label})" in ln and said_words in ln and n not in claimed]
                    if found:
                        break
                if found:
                    claimed.add(found[0][0])
                    sentences.append({"ref": ref, "named": True, "said": "date_changed",
                                      "reply_for_request": False})
                else:
                    problems.append(("I35", f"timeline says the date of {ref} was changed, but the text has no "
                                     "sentence saying its response date is not stated"))
                continue
            line = lang = None
            for lang in ("en", "pt"):
                label = complaints._DEADLINE_LABEL[lang].get(kind, kind)
                shown = drafting.format_date(_dt.date.fromisoformat(date), lang)
                # FIX89: a resubmitted request has two rows with the same ref, kind and date (the
                # old one cancelled, the new one missed), and the text has one sentence per row, so
                # a row is paired with its own unused sentence, not always with the first match.
                found = [(n, ln) for n, ln in enumerate(text.splitlines())
                         if f"{ref} ({label})" in ln and shown in ln and n not in claimed]
                if found:
                    n, line = next(((n, ln) for n, ln in found
                                    if _line_outcome(ln, complaints._FACT[lang]) == outcome), found[0])
                    claimed.add(n)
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
                day <= _dt.date.fromisoformat(date) for day in self._reply_days(conn, ref, family=True))
            sentences.append({"ref": ref, "named": True, "said": said,
                              "reply_for_request": reply_in_time})
            if said in ("missed", "answered_late") and reply_in_time:
                problems.append(("I4", f"text says no substantive reply for {ref} due {date}, but a "
                                 f"reviewed substantive reply arrived in time: {line}"))
            due = _dt.date.fromisoformat(date)
            if text_day is not None:
                ended.append((ref, due, text_day, line))
            if strict and said == "met" and request is not None:
                full = conn.execute("SELECT * FROM requests WHERE id = ?", (request["id"],)).fetchone()
                days = [_local_day(when) or _dt.date.max
                        for when in followup._substantive_replies(conn, full["case_id"], full)]
                met.append((ref, due, said, days))
        problems += [("I4", text) for text in check_i4_ended(ended) + check_i4_met(met)]
        if strict:
            problems += [("I35", text) for text in self._changed_lines_stating_a_date(conn, text, rows)]
        return [("I9", text) for text in check_i9(sentences)] + problems

    @staticmethod
    def _chain_changed(conn, ref: str) -> bool:
        """R45 (rule 2): whether a pause or a web form changed the date of the chain of request *ref*, confirmed or
        not (``followup.date_changed`` of the chain root); the model reads it on the product's own rows."""
        row = conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()
        if row is None:
            return False
        return bool(followup.date_changed(conn, followup._chain_root(conn, row) or row))

    def _changed_lines_stating_a_date(self, conn, text: str, rows: list) -> list[str]:
        """I35 (R45, rule 2): no sentence of the complaint text states that the response date of a request whose
        chain date was changed was met, missed or answered late, whatever the timeline says (a superseded row too)."""
        found = []
        refs = {ref for _date, direction, kind, ref, _cls, _detail in rows
                if direction == "deadline" and kind in RESPONSE_KINDS}
        for ref in sorted(refs):
            if not self._chain_changed(conn, ref):
                continue
            for line in text.splitlines():
                if f"{ref} (" not in line:
                    continue
                for lang in ("en", "pt"):
                    if _line_outcome(line, complaints._FACT[lang]) in ("missed", "answered_late", "met"):
                        found.append(f"the text states a response date outcome for {ref}, whose chain date a pause "
                                     f"or a web form changed: {line}")
                        break
        return found

    # -- a whole sequence ----------------------------------------------------
    def execute(self, seq: dict, every: int = 1, probe=None) -> Violation | None:
        """Run *seq*; the expensive invariants (I4, I7) run every *every* steps and at the end.

        *probe*, if given, is called as ``probe(runner, step, event)`` after each event and before that
        step's checks, while the home still exists (a test uses it to look at the state a sequence
        reaches, even when the invariants then flag it)."""
        self._enter(seq, every)
        try:
            for step, event in enumerate(self.events):
                try:
                    self.apply(event, step)
                    if probe is not None:
                        probe(self, step, event)
                    self.check_state(step)
                    if self.stop_pending is not None:  # R32 (F4): the stop step was judged; the rest and the drain stay
                        raise SequenceEnd(step)  # unplayed: only a person may run ``resume``
                except Violation as found:
                    if self.only and found.invariant not in (
                            self.only if isinstance(self.only, (tuple, list, set, frozenset)) else (self.only,)):
                        self.ignored.append(found.invariant)
                        if self.stop_pending is None:
                            continue
                        self.ended_at = step  # R32 (F4): an ignored violation of the stop step still ends the sequence
                        return None
                    if self.round14:
                        self._reach_at_stop(step)
                    return found
                except SequenceEnd:
                    self.ended_at = step  # R31 (part 3.4): the right bounce-rate stop ends the sequence, no violation
                    return None
        finally:
            self._leave()
        return None

    def execute_with_twin(self, seq: dict, every: int = 1, probe=None) -> Violation | None:
        """``execute``, and for a round-14 sequence with one late review also C1 (commutation, FIX91b).

        The twin is the same sequence with the review done on arrival (``commutation_twin``).  Both runs are read
        at the same step; the two are compared only when each had exactly one review to do when it did it.  The
        counters the caller reads after a sequence (applied, tried, refused, reached) are those of the sequence
        itself, not of its twin.
        """
        self.commute: list[str] = []  # the differences of the last pair, whatever else the first run found
        twin = commutation_twin(seq["events"]) if seq.get("round14") else None
        if twin is None:
            return self.execute(seq, every, probe)
        found = self.execute(dict(seq, capture=[twin[1]]), every, probe)
        mine = (dict(self.obl), list(self.review_open), dict(self.sent_at))
        keep = {name: getattr(self, name) for name in ("applied", "tried", "refused", "reached", "skipped")}
        self.execute(dict(seq, events=twin[0], capture=[twin[1]]), every)
        theirs = (dict(self.obl), list(self.review_open), dict(self.sent_at))
        for name, value in keep.items():
            setattr(self, name, value)
        # a run that stopped before the compare step, a review that picked among several tasks or was refused:
        # the two runs did not do the same, and there is nothing to compare.  Nor when the late run had already SENT
        # a letter the early run never planned (the erasure letter of a silence the review then superseded): a sent
        # letter stays, and so does the window it opened, so the obligations differ by the letter, not by the review
        # FIX102 (R15-M): not skipped for that reason in a round-15 sequence.  When the letters differ the two runs are
        # still compared on what a letter cannot explain: the pack of the ACCESS silence (``keep_unexplained_by_letters``).
        # That one is a ground the access request's own reply answers, however the reply was reviewed; the sent erasure
        # letter and its window, and the erasure silence they open, are a consequence of the letter, not of the review.
        if twin[1] in mine[0] and twin[1] in theirs[0] and mine[1] == [1] and theirs[1] == [1]:
            late, early = mine[0][twin[1]], theirs[0][twin[1]]
            if mine[2].get(twin[1]) == theirs[2].get(twin[1]):
                self.commute = check_c1(late, early)
            elif seq.get("round15") and any(e[0] == "review" and e[2] in SUBSTANTIVE for e in seq["events"]):
                # FIX106, FIX111 (R16-2): for EVERY substantive reply class the product reads as the answer (data_provided,
                # refused, no_data, erasure_confirmed): a late review must leave no ready pack of the access silence that a
                # review on arrival would not have (seeds 3003, 5055).  An extension notice answers nothing, it moves a
                # date: the late run's SENT reminder keeps a window re-dated to the extended date plus the grace, and when
                # that has ended the access silence is real (seed 57), so it is not compared.
                # FIX112 (R17-2): a round-17 sequence compares EVERY silence pack, the erasure one too (FIX116: all of them)
                every = bool(seq.get("round17"))
                self.commute = check_c1(keep_unexplained_by_letters(late, every), keep_unexplained_by_letters(early, every))
        if found is not None:
            return found
        return Violation("C1", twin[1], "; ".join(self.commute)) if self.commute else None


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


def _round19_seq(item: dict, events=None, round20: bool = False) -> dict:
    """The sequence dict of a ROUND19_FINDINGS item or table cell, judged by its own invariant alone (``only``; a tuple of
    invariants for a cell of ``round21_cells``)."""
    return {"seed": item["name"], "brokers": item.get("brokers", ["pt-people"]), "events": list(events or item["events"]),
            "draft": item.get("draft", False), "round14": True, "round15": True, "round16": True, "round17": True,
            "round18": True, "round19": True, "round20": round20, "same_second": item.get("same_second", False),
            "only": item.get("invariant", "I29")}


def judge_round19(runner, item: dict, round20: bool = False) -> dict:
    """Run one ROUND19_FINDINGS item (FIX126, flipped in FIX129): ``{invariant, name, step, fires, detail, twin_differs}``.

    It fires when its invariant does, or when the end state differs from the twin's (the same case with nothing wrong in it).
    With *round20* (FIX131) it runs an item of ``ROUND20_FINDINGS``, which also judges I31."""
    seen: dict = {}

    def keep(into):
        def probe(r, step, event):
            if step == len(r.events) - 1:
                conn = r._conn()
                try:
                    into.update(end_signature(conn))
                finally:
                    conn.close()
        return probe
    found = runner.execute(_round19_seq(item, None, round20), 1, keep(seen))
    twin_differs, detail = False, "" if found is None else f"{found.invariant}: {found.detail}"
    if item.get("twin_events"):
        other: dict = {}
        runner.execute(_round19_seq(item, item["twin_events"], round20), 1, keep(other))
        mine, theirs = sorted(seen.values(), key=str), sorted(other.values(), key=str)
        twin_differs = mine != theirs
        if twin_differs and not detail:
            detail = f"end state {mine} differs from the twin's {theirs}"
    return {"invariant": item["invariant"], "name": item["name"], "step": None if found is None else found.step,
            "fires": found is not None or twin_differs, "detail": detail, "twin_differs": twin_differs}


def signature22(conn) -> list[dict]:
    """FIX137: what each case ends in, for the twin compare of round 22: the response deadlines and windows (kind, date,
    status), the incidents by kind, the packs (reason, status), the letters (kind, state, day sent) and the stage, one
    dict per case.  An ``extended_response`` row ended by a corrected class (``cancelled``, FIX138) is left out: it is the
    record of a notice that was none, and the twin never had it."""
    out = []
    for case in conn.execute("SELECT id, stage FROM cases ORDER BY id").fetchall():
        cid = case["id"]
        out.append({
            "stage": str(case["stage"]),
            "dl": sorted(f"{r['kind']} {str(r['due_date'])[:10]} {r['status']}" for r in conn.execute(
                "SELECT kind, due_date, status FROM deadlines WHERE case_id = ? "
                "AND NOT (kind = 'extended_response' AND status = 'cancelled')", (cid,))),
            "inc": sorted(f"{r['kind']} x{r['n']}" for r in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM incidents WHERE case_id = ? GROUP BY kind", (cid,))),
            "packs": sorted(f"{r['reason']} {r['status']}" for r in conn.execute(
                "SELECT reason, status FROM complaints WHERE case_id = ?", (cid,))),
            "letters": sorted(f"{r['kind']} {r['state']} {str(r['sent_at'] or '')[:10]}" for r in conn.execute(
                "SELECT kind, state, sent_at FROM requests WHERE case_id = ?", (cid,)))})
    return out


def diff22(mine: list, theirs: list, keys=ROUND22_ALL_KEYS) -> list[str]:
    """The differences between two ``signature22`` results, one line each (empty when the end states are equal)."""
    if len(mine) != len(theirs):
        return [f"{len(mine)} cases against the twin's {len(theirs)}"]
    return [f"{key}: {a[key]} against the twin's {b[key]}" for a, b in zip(mine, theirs) for key in keys if a[key] != b[key]]


@contextlib.contextmanager
def _watch_cancels(seen: list):
    """Collect, per real run, the refs of the letters its report says it cancelled (F3 of round 22)."""
    real = routine._execute

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        seen.append(sorted(set(re.findall(r"cancelled (BR-[A-Z0-9]+-\d+)", json.dumps(result[1], default=str)))))
        return result
    routine._execute = wrapped
    try:
        yield
    finally:
        routine._execute = real


def _first_dates22(conn) -> list:
    """The due dates of the statutory rows of the first request that has any (the letter the reply answers)."""
    row = conn.execute("SELECT request_id FROM deadlines WHERE kind = 'statutory_response' "
                       "ORDER BY request_id LIMIT 1").fetchone()
    return [] if row is None else sorted(str(r[0])[:10] for r in conn.execute(
        "SELECT due_date FROM deadlines WHERE kind = 'statutory_response' AND request_id = ?", (row[0],)))


def judge_round22(runner, item: dict, keys=ROUND22_ALL_KEYS, explain: bool = False) -> dict:
    """Run one ROUND22_FINDINGS item or sweep cell (FIX137): ``{invariant, name, step, fires, detail, twin_differs, repeats,
    explained, dates}``.

    It fires when its invariant does, when the end state differs from the twin's in *keys* (``signature22``), or, with the
    item's ``repeat``, when two runs both report cancelling the same letter.  With *explain* (the sweep, FIX138) a difference
    from the twin is not a fire when an open reclass task (``<message>:reclass``) says that the corrected class's effect was
    not applied (``explained``), and an item with ``arrival_events`` (the same reply with the class it arrived with, never
    corrected) fires when the statutory dates of the first letter moved: a correction never moves the statutory date."""
    seen: dict = {}

    def keep(into):
        def probe(r, step, event):
            if step == len(r.events) - 1:
                conn = r._conn()
                try:
                    into["sig"] = signature22(conn)
                    into["dates"] = _first_dates22(conn)
                    into["reclass"] = conn.execute(
                        "SELECT COUNT(*) FROM human_tasks WHERE kind = 'review_reply' AND status = 'open' "
                        "AND task_key LIKE '%:reclass'").fetchone()[0]
                finally:
                    conn.close()
        return probe
    cancels: list = []
    with _watch_cancels(cancels):
        found = runner.execute(_round19_seq(item), 1, keep(seen))
    parts = [] if found is None else [f"{found.invariant}: {found.detail}"]
    diffs: list = []
    if item.get("twin_events"):
        other: dict = {}
        runner.execute(_round19_seq(item, item["twin_events"]), 1, keep(other))
        if seen.get("sig") and other.get("sig"):  # a run that ended before its last step has no end state to compare
            diffs = diff22(seen["sig"], other["sig"], keys)
        if not (diffs and explain and seen.get("reclass")):  # an open reclass task explains the difference (sweep)
            parts += [f"end state differs: {line}" for line in diffs]
    moved = []
    if explain and item.get("arrival_events"):
        arrival: dict = {}
        runner.execute(_round19_seq(item, item["arrival_events"]), 1, keep(arrival))
        if seen.get("dates") is not None and arrival.get("dates") is not None and seen["dates"] != arrival["dates"]:
            moved = [f"the statutory date moved: {seen['dates']} against {arrival['dates']} with no correction"]
            parts += moved
    repeats = sorted({ref for run_refs in cancels for ref in run_refs
                      if sum(ref in later for later in cancels) > 1}) if item.get("repeat") else []
    parts += [f"{ref} is reported cancelled by more than one run" for ref in repeats]
    return {"invariant": item["invariant"], "name": item["name"], "step": None if found is None else found.step,
            "fires": bool(parts), "detail": "; ".join(parts), "twin_differs": bool(diffs), "repeats": repeats,
            "explained": bool(diffs) and bool(explain) and bool(seen.get("reclass")), "dates": moved}


def with_runner(work):
    """Call ``work(runner)`` on a runner made the way ``play`` makes it (cached templates, unsynced database)."""
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    original_pairs = drafting._template_pairs
    drafting._template_pairs = _cached_template_pairs()
    original_connect, db.connect = _unsynced_connect()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, FakeSMTP() as server:
            return work(Runner(build_template(Path(tmp), server.port), server, Path(tmp)))
    finally:
        drafting._template_pairs = original_pairs
        db.connect = original_connect
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def sweep22(cells, progress=None) -> list[dict]:
    """Judge each cell of ``round22_cells`` (its dates, incident counts and packs against the on-arrival twin, and
    ``ROUND21_INVARIANTS``) and return the verdicts of those that fire."""
    def work(runner):
        bad = []
        for done, cell in enumerate(cells, 1):
            steps = 2 * len(cell["chain"])  # each change is the change and its run
            item = dict(cell, invariant=ROUND21_INVARIANTS, events=cell["events"] + ROUND22_FORWARD,
                        twin_events=cell["twin_events"] + ROUND22_FORWARD,
                        arrival_events=cell["events"][:-steps] + [("run_real",)] * len(cell["chain"]) + ROUND22_FORWARD)
            verdict = judge_round22(runner, item, ROUND22_SWEEP_KEYS, explain=True)
            if verdict["fires"]:
                bad.append(verdict)
            if progress and done % 50 == 0:
                progress(f"round 22 sweep: {done} cells, {len(bad)} fire")
        return bad
    return with_runner(work)


def run(seeds: int, base_seed: int = 1, max_steps: int = DEFAULT_MAX_STEPS, *, shrink_found=True,
        fixed=True, known=False, round13=False, fix88=False, refusal_check=True, reach_check=True,
        progress=None, round14=False, round15=False, round16=False, findings16=True,
        strict16=False, round17=False, findings17=True, round18=False, findings18=True, round19=False,
        findings19=True) -> dict:
    """Run the fixed sequences, then *seeds* random ones from *base_seed*; return the summary.

    ``unreached`` lists the fixed sequences whose key events the product refused (did not fit the
    state), so a scenario that no longer reproduces shows up instead of passing silently.
    With *known*, ``known_findings`` lists the sequences of ``KNOWN_FINDINGS`` and whether their
    invariant fired.
    *progress*, if given, is called with one line per ``PROGRESS_EVERY`` random sequences.
    With *refusal_check* off the ``refusals`` table is still returned but ``R1`` is not judged (a caller
    that splits a run into chunks adds the tables up and judges the total).  The same holds for
    *reach_check* and ``R3`` (a key state reached in under ``MIN_REACH`` of the random sequences, judged
    from ``REACH_MIN_SEQUENCES`` sequences on); ``reach`` counts, per key state, the random sequences that
    were in it when their events ended, ``reach_total`` how many there were.
    With *fix88*, ``fix88_findings`` lists the sequences of ``FIX88_FINDINGS`` and whether their invariant fired.
    With *round15* (FIX102), ``round15_findings`` lists the sequences of ``ROUND15_FINDINGS`` and whether their
    invariant fired; each says "does not fire" since the round-15 fixes, and the random tier judges I20 to I23 too (FIX106).
    With *round16* (FIX107), ``round16_findings`` lists the sequences of ``ROUND16_FINDINGS`` and whether their invariant
    fired (none does since FIX111), the random sequences are made with ``generate(round16=True)`` (the start pool holds
    ``ROUND16_STATES``) and the reach of ``KEY_PATHS16`` is judged (``reach`` also counts them); with *findings16* off
    the fixed sequences of ``ROUND16_FINDINGS`` are not run (a caller that splits a run into chunks runs them once);
    with *strict16* (and *round14*) every random sequence is also judged for I24 and the widened twin (FIX111).
    With *round17* (FIX112, and *round14*, *round16*), ``round17_findings`` lists the sequences of ``ROUND17_FINDINGS`` and
    whether their invariant fired (all do until FIX113 to FIX115), the random sequences are made with
    ``generate(round17=True)`` and the reach of ``KEY_PATHS17`` is judged; *findings17* off skips the fixed sequences.
    With *round18* (FIX118, and *round14*, *round16*, *round17*), ``round18_findings`` lists the sequences of
    ``ROUND18_FINDINGS`` and whether their invariant fired (all but ``ROUND18_QUIET`` until FIX122), the random sequences
    are made with ``generate(round18=True)`` and the reach of ``KEY_PATHS18`` is judged; *findings18* off skips the fixed ones.
    With *round19* (FIX126, and *round18*), ``round19_findings`` lists the sequences of ``ROUND19_FINDINGS`` and whether
    they fire (flipped in FIX129: none does now), the random sequences are made with ``generate(round19=True)`` and the
    reach of ``KEY_PATHS19`` is judged; *findings19* off skips the fixed ones.  The random tier does not judge them.
    With *round14* (FIX91), ``round14_findings`` lists the sequences of ``ROUND14_FINDINGS`` and whether their
    invariant fired, and the random sequences are made with ``generate(round14=True)``: they start from
    ``ROUND14_STATES`` now and then, may hold the round-14 events, and are checked for I13 to I17 as well.
    """
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    violations: list[dict] = []
    counts: dict[str, int] = {}
    unreached: list[str] = []
    found_known: list[dict] = []
    found_round13: list[dict] = []
    found_fix88: list[dict] = []
    found_round14: list[dict] = []
    found_part2: list[dict] = []
    found_round15: list[dict] = []
    found_round16: list[dict] = []
    found_round17: list[dict] = []
    found_round18: list[dict] = []
    found_round19: list[dict] = []
    found_round20: list[dict] = []
    found_round21: list[dict] = []
    found_round22: list[dict] = []
    reach: dict[str, int] = {}
    steps = skipped = 0
    refusals: dict[str, list[int]] = {}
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
            for invariant, name, slugs, events in (ROUND13_FINDINGS if round13 else ()):
                found = runner.execute({"seed": name, "brokers": slugs, "events": list(events)})
                found_round13.append({"invariant": invariant, "name": name,
                                      "step": None if found is None else found.step,
                                      "fires": found is not None and found.invariant == invariant,
                                      "detail": "" if found is None else f"{found.invariant}: {found.detail}"})
            for invariant, name, slugs, events in (FIX88_FINDINGS if fix88 else ()):
                found = runner.execute({"seed": name, "brokers": slugs, "events": list(events)})
                found_fix88.append({"invariant": invariant, "name": name,
                                    "step": None if found is None else found.step,
                                    "fires": found is not None and found.invariant == invariant,
                                    "detail": "" if found is None else f"{found.invariant}: {found.detail}"})
            for invariant, name, slugs, events in (ROUND14_FINDINGS if round14 else ()):
                found = runner.execute({"seed": name, "brokers": slugs, "events": list(events), "round14": True})
                found_round14.append({"invariant": invariant, "name": name,
                                      "step": None if found is None else found.step,
                                      "fires": found is not None and found.invariant == invariant,
                                      "detail": "" if found is None else f"{found.invariant}: {found.detail}"})
            for item in (ROUND14_PART2 if round14 else ()):
                found = runner.execute_with_twin({"seed": item["name"], "brokers": item["brokers"],
                                                  "events": list(item["events"]), "draft": item["draft"],
                                                  "round14": True})
                found_part2.append({"invariant": item["invariant"], "name": item["name"],
                                    "step": None if found is None else found.step,
                                    "fires": (bool(runner.commute) if item["invariant"] == "C1" else
                                              found is not None and found.invariant == item["invariant"]),
                                    "detail": (f"C1: {'; '.join(runner.commute)}" if item["invariant"] == "C1" else
                                               "" if found is None else f"{found.invariant}: {found.detail}")})
            for item in (ROUND15_FINDINGS if round15 else ()):
                seq = {"seed": item["name"], "brokers": item["brokers"], "events": list(item["events"]),
                       "draft": item["draft"], "round14": True, "round15": True,
                       "same_second": item["same_second"]}
                runner.commute = []
                found = runner.execute_with_twin(seq) if item["twin"] else runner.execute(seq)
                fires = (bool(runner.commute) if item["invariant"] == "C1" else
                         found is not None and found.invariant == item["invariant"])
                found_round15.append({"invariant": item["invariant"], "name": item["name"],
                                      "step": None if found is None else found.step, "fires": fires,
                                      "detail": (f"C1: {'; '.join(runner.commute)}" if item["invariant"] == "C1" else
                                                 "" if found is None else f"{found.invariant}: {found.detail}")})
            for item in (ROUND16_FINDINGS if (round16 or strict16) and findings16 else ()):
                seq = {"seed": item["name"], "brokers": item["brokers"], "events": list(item["events"]),
                       "draft": item["draft"], "round14": True, "round15": True, "round16": True,
                       "same_second": item["same_second"]}
                runner.commute = []
                found = runner.execute_with_twin(seq) if item["twin"] else runner.execute(seq)
                fires = (bool(runner.commute) if item["invariant"] == "C1" else
                         found is not None and found.invariant == item["invariant"])
                found_round16.append({"invariant": item["invariant"], "name": item["name"],
                                      "step": None if found is None else found.step, "fires": fires,
                                      "detail": (f"C1: {'; '.join(runner.commute)}" if item["invariant"] == "C1" else
                                                 "" if found is None else f"{found.invariant}: {found.detail}")})
            for item in (ROUND17_FINDINGS if round17 and findings17 else ()):
                seq = {"seed": item["name"], "brokers": item["brokers"], "events": list(item["events"]),
                       "draft": item["draft"], "round14": True, "round15": True, "round16": True, "round17": True,
                       "same_second": item["same_second"]}
                runner.commute = []
                found = runner.execute_with_twin(seq) if item["twin"] else runner.execute(seq)
                fires = (bool(runner.commute) if item["invariant"] == "C1" else
                         found is not None and found.invariant == item["invariant"])
                found_round17.append({"invariant": item["invariant"], "name": item["name"],
                                      "step": None if found is None else found.step, "fires": fires,
                                      "detail": (f"C1: {'; '.join(runner.commute)}" if item["invariant"] == "C1" else
                                                 "" if found is None else f"{found.invariant}: {found.detail}")})
            for item in (ROUND18_FINDINGS if round18 and findings18 else ()):
                seq = {"seed": item["name"], "brokers": item["brokers"], "events": list(item["events"]),
                       "draft": item["draft"], "round14": True, "round15": True, "round16": True, "round17": True,
                       "round18": True, "same_second": item["same_second"]}
                runner.commute = []
                found = runner.execute_with_twin(seq) if item["twin"] else runner.execute(seq)
                fires = (bool(runner.commute) if item["invariant"] == "C1" else
                         found is not None and found.invariant == item["invariant"])
                found_round18.append({"invariant": item["invariant"], "name": item["name"],
                                      "step": None if found is None else found.step, "fires": fires,
                                      "detail": (f"C1: {'; '.join(runner.commute)}" if item["invariant"] == "C1" else
                                                 "" if found is None else f"{found.invariant}: {found.detail}")})
            for item in (ROUND19_FINDINGS if round19 and findings19 else ()):  # FIX126, flipped in FIX129
                found_round19.append(judge_round19(runner, item))
            for item in (ROUND20_FINDINGS + ROUND20_QUIET if round19 and findings19 else ()):  # FIX131: the first fire until FIX132
                found_round20.append(judge_round19(runner, item, True))
            for item in (ROUND21_FINDINGS if round19 and findings19 else ()):  # FIX134: fires until FIX136
                found_round21.append(judge_round19(runner, item))
            for item in (ROUND22_FINDINGS if round19 and findings19 else ()):  # FIX137: fires until FIX139
                found_round22.append(judge_round22(runner, item))
            for done, seed in enumerate(range(base_seed, base_seed + seeds), 1):
                seq = generate(seed, max_steps, round14, round16 and round14, round17 and round16 and round14,
                               round18 and round17 and round16 and round14,
                               round19 and round18 and round17 and round16 and round14)
                if strict16 and round14:
                    seq["check16"] = True
                found = runner.execute_with_twin(seq, EXPENSIVE_EVERY)
                steps += len(seq["events"])
                skipped += runner.skipped
                for key in runner.reached:
                    reach[key] = reach.get(key, 0) + 1
                for kind, tried in runner.tried.items():
                    cell = refusals.setdefault(kind, [0, 0])
                    cell[0] += tried
                    cell[1] += runner.refused.get(kind, 0)
                if progress and (done % PROGRESS_EVERY == 0 or done == seeds):
                    progress(f"  {done}/{seeds} sequences, {steps} steps, "
                             f"{sum(counts.values())} violations, {time.monotonic() - started:.0f}s")
                if found is None:
                    continue
                counts[found.invariant] = counts.get(found.invariant, 0) + 1
                first = counts[found.invariant] == 1  # shrink the first of each invariant only
                small = (shrink(runner, seq, found.invariant, found.step)
                         if shrink_found and first and found.invariant != "C1" else seq)  # C1 needs its twin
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
    keys = KEY_STATES + (KEY_PATHS if round14 else ()) + (KEY_PATHS16 if round14 and round16 else ())  # FIX91b, FIX107
    keys += KEY_PATHS17 if round14 and round16 and round17 else ()  # FIX112
    keys += KEY_PATHS18 if round14 and round16 and round17 and round18 else ()  # FIX118
    keys += KEY_PATHS19 if round14 and round16 and round17 and round18 and round19 else ()  # FIX126
    keys += KEY_PATHS20 if round14 and round16 and round17 and round18 and round19 else ()  # FIX131
    blind = reach_failures(reach, seeds, keys=keys) if reach_check and seeds >= REACH_MIN_SEQUENCES else []
    if blind:  # a state the generator hardly ever reaches is a state the invariants never see
        counts["R3"] = len(blind)
        violations.append({"seed": None, "invariant": "R3", "step": 0, "brokers": [], "events": [],
                           "detail": f"key states reached in under {MIN_REACH:.0%} of the sequences: "
                                     + ", ".join(blind)})
    always = refusal_failures(refusals) if refusal_check else []
    if always:  # an event kind that never applies tests nothing: the generator is too polite or too blind
        counts["R1"] = len(always)
        violations.append({"seed": None, "invariant": "R1", "step": 0, "brokers": [], "events": [],
                           "detail": "event kinds refused every time they were tried: " + ", ".join(
                               f"{kind} ({refusals.get(kind, [0, 0])[1]} of {refusals.get(kind, [0, 0])[0]})"
                               for kind in always)})
    return {"sequences": seeds, "base_seed": base_seed, "steps": steps, "skipped_events": skipped,
            "fixed_sequences": fixed_run, "unreached": unreached, "known_findings": found_known,
            "round13_findings": found_round13, "fix88_findings": found_fix88,
            "round14_findings": found_round14, "round14_part2": found_part2, "round15_findings": found_round15,
            "round16_findings": found_round16, "round17_findings": found_round17, "round18_findings": found_round18,
            "round19_findings": found_round19, "round20_findings": found_round20,
            "round21_findings": found_round21, "round22_findings": found_round22,
            "reach": reach,
            "reach_total": seeds, "refusals": refusals, "violations": violations, "by_invariant": counts}


def play(slugs, events, probe=None, draft=False, round14=False, twin=False, round15=False,
         same_second=False, round16=False, round17=False, round18=False, only=None,
         ignored=None, round19=False, round20=False) -> Violation | None:
    """Run ONE sequence in a fresh template home, the way ``run`` does, and return its violation (or None).

    *probe* is called as ``probe(runner, step, event)`` after each event (see ``Runner.execute``); the
    mutation killers of ``test_wp27_model_harness`` use it to read what the product did.  With *twin* (and
    *round14*) a sequence with one late review is also run with the review on arrival and C1 is judged.
    *round15* and *same_second* are the FIX102 options of a round-15 sequence (``ROUND15_FINDINGS``): the checks I20 and
    I21 and the compare of the twin when the letters differ, and the clock that gives one instant to a whole event.
    *round16* (FIX107) adds I24 and the twin compare for every substantive reply class (``ROUND16_FINDINGS``).
    *round17* (FIX112) adds I26, I27 and the twin compare over every silence pack (``ROUND17_FINDINGS``).
    *round18* (FIX118) adds I28 (``ROUND18_FINDINGS``).
    *round19* (FIX126) adds I29 and I30 (``ROUND19_FINDINGS``, ``round19_cells``).
    *round20* (FIX131) adds I31 (``ROUND20_FINDINGS``).
    With *only* the sequence is judged by that one invariant (a violation of another is added to the list *ignored*).
    """
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    original_pairs = drafting._template_pairs
    drafting._template_pairs = _cached_template_pairs()
    original_connect, db.connect = _unsynced_connect()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, FakeSMTP() as server:
            runner = Runner(build_template(Path(tmp), server.port), server, Path(tmp))
            seq = {"seed": "play", "brokers": list(slugs), "events": list(events), "draft": draft,
                   "round14": round14 or round15 or round16 or round17 or round18,
                   "round15": round15 or round16 or round17 or round18, "round16": round16 or round17 or round18,
                   "round17": round17 or round18, "round18": round18, "only": only,
                   "same_second": same_second, "round19": round19, "round20": round20}
            try:
                return runner.execute_with_twin(seq, 1, probe) if twin else runner.execute(seq, 1, probe)
            finally:
                if ignored is not None:
                    ignored.extend(runner.ignored)
    finally:
        drafting._template_pairs = original_pairs
        db.connect = original_connect
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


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


def reach_line(counts: dict, total: int, keys=KEY_STATES, title: str = "REACH STATISTICS") -> str:
    """``REACH STATISTICS (60 sequences): reminder_sent 9 (15.0%), ...`` for the key states, in order."""
    if total <= 0:
        return f"{title}: no random sequences"
    return f"{title} ({total} sequences): " + ", ".join(
        f"{key} {counts.get(key, 0)} ({counts.get(key, 0) / total:.1%})" for key in keys)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Model test: random deadline and closing sequences.")
    parser.add_argument("--seeds", type=int, default=200)
    parser.add_argument("--base-seed", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument("--report", action="store_true",
                        help="print the summary and always exit 0 (a measuring tool for now)")
    parser.add_argument("--profile", action="store_true",
                        help="also print where the time goes (cProfile, top 20 by own time)")
    parser.add_argument("--long-seeds", action="store_true",
                        help="run each seed of LONG_TIER_SEEDS as a one-sequence range; exit 1 on any violation")
    parser.add_argument("--sweep22", type=int, metavar="STRIDE", default=0,
                        help="judge every STRIDE-th cell of the round-22 class-change sweep (1 = all) and exit 0 "
                             "(the sweep is large: a stride of 200 or more is a quick look)")
    args = parser.parse_args(argv)

    def progress(line: str) -> None:
        print(line, flush=True)

    if args.sweep22 > 0:  # FIX137
        every = args.sweep22
        cells = (cell for index, cell in enumerate(round22_cells(classify.CLASSES, round19_kinds())) if index % every == 0)
        bad = sweep22(cells, progress)
        print(f"round 22 sweep: every {every}th cell, {len(bad)} fire")
        for verdict in bad:
            print(f"  {verdict['name']}: {verdict['detail'][:300]}")
        return 0

    if args.long_seeds:  # FIX125
        bad = 0
        for seed in LONG_TIER_SEEDS:
            part = run(1, seed, args.max_steps, fixed=False, refusal_check=False, reach_check=False, progress=progress,
                       round14=True, round15=True, round16=True, findings16=False, round17=True, findings17=False,
                       round18=True, findings18=False)
            print(f"long-tier seed {seed}: {len(part['violations'])} violation(s)")
            for item in part["violations"]:
                print(f"  {item['invariant']} at step {item['step']}: {item['detail']}")
            bad += len(part["violations"])
        return 1 if bad else 0

    if args.profile:
        import cProfile
        import pstats
        profiler = cProfile.Profile()
        summary = profiler.runcall(run, args.seeds, args.base_seed, args.max_steps, known=True,
                                   round13=True, fix88=True, progress=progress, round14=True, round15=True,
                                   round16=True, round17=True, round18=True, round19=True)
        pstats.Stats(profiler, stream=sys.stdout).sort_stats("tottime").print_stats(20)
    else:
        summary = run(args.seeds, args.base_seed, args.max_steps, known=True, round13=True, fix88=True,
                      progress=progress, round14=True, round15=True, round16=True, round17=True, round18=True,
                      round19=True)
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
    for item in summary.get("round13_findings", []):
        print(f"  round 13: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("fix88_findings", []):
        print(f"  FIX88: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round14_findings", []):  # each says "does NOT fire" since the round-14 fixes
        print(f"  round 14: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round14_part2", []):  # each says "does NOT fire" since the round-14 fixes
        print(f"  round 14 part 2: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round15_findings", []):  # each says "does NOT fire" since the round-15 fixes
        print(f"  round 15: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round16_findings", []):  # each says "does NOT fire" since the round-16 fixes (FIX108 to FIX111)
        print(f"  round 16: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round17_findings", []):  # each says "does NOT fire" since the round-17 fixes (FIX113 to FIX115)
        print(f"  round 17: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round18_findings", []):  # each says "does NOT fire" since FIX122
        print(f"  round 18: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round19_findings", []):  # FIX126, flipped in FIX129: each reads clean now
        print(f"  round 19: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0)))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS,
                     "REACH OF THE ROUND 13 AND 14 CODE PATHS"))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS16,
                     "REACH OF THE ROUND 16 CODE PATHS"))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS17,
                     "REACH OF THE ROUND 17 CODE PATHS"))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS18,
                     "REACH OF THE ROUND 18 CODE PATHS"))
    for item in summary.get("round20_findings", []):  # FIX131: each fired on a62aaf9; none does since FIX132
        print(f"  round 20: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round21_findings", []):  # FIX134: each fires on 1a6a35b; FIX136 flips them
        print(f"  round 21: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    for item in summary.get("round22_findings", []):  # FIX137: each fires on e84b0fa; FIX139 flips them
        print(f"  round 22: {item['invariant']} {'fires' if item['fires'] else 'does NOT fire'} "
              f"(step {item['step']}): {item['name']}")
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS19,
                     "REACH OF THE ROUND 19 CODE PATHS"))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS20,
                     "REACH OF THE ROUND 20 CODE PATHS"))
    refusals = summary.get("refusals", {})
    if refusals:
        print("events refused by the product (did not fit the state), per kind: " + ", ".join(
            f"{kind} {cell[1]}/{cell[0]}" for kind, cell in sorted(refusals.items())))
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
