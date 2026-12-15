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
#: real run each (210 days: past every valid date, grace and window, with room for the three stages).
DRAIN = [("enable_all",)] + [step for _ in range(6) for step in (("time", 35), ("run_real",))]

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
    the H023 findings it causes are not counted against the model.
    """
    raw = [str(c["ref"]) for c in cases
           if not is_closed(c["stage"]) and c["stage"] != "new" and not c["paused"]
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


def keep_unexplained_by_letters(items) -> frozenset:
    """The obligations of ``Runner._obligations`` that a different set of SENT letters cannot explain (FIX102): the
    ready pack of the access silence.  Letters waiting, windows and the pack of an erasure silence follow from the
    letters that went out, so two runs that sent different letters may differ in them without either being wrong."""
    return frozenset(item for item in items if item[0] == "pack" and item[2] == "silence_access")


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

# ---------------------------------------------------------------------------
# Generating a sequence
# ---------------------------------------------------------------------------


def generate(seed: int, max_steps: int = DEFAULT_MAX_STEPS, round14: bool = False, round16: bool = False) -> dict:
    """One random sequence: ``{"seed", "brokers", "events"}``; every choice is stored in the event.

    With *round14* (FIX91) a share of the sequences starts from ``ROUND14_STATES``, the tail may hold the
    round-14 events, and the sequence carries ``"round14": True`` (its runner checks I13 to I17).  Without it
    the stream of choices, and so every sequence, is the same as before.  With *round16* (FIX107, and *round14*) the
    start pool also holds ``ROUND16_STATES`` (twice each) and the sequence carries ``"round16_paths": True`` and
    ``"check16": True``, so that its runner reads the round-16 paths and judges I24 and the widened twin (FIX111); the
    chain check I25 stays with ``ROUND16_FINDINGS`` (``"round16"``).
    """
    rng = random.Random(seed)
    extra = ROUND14_WEIGHTS if round14 else ()
    kinds = [name for name, weight in EVENT_WEIGHTS + extra for _ in range(weight)]
    started14 = round14 and rng.random() < (ROUND16_SHARE if round16 else ROUND14_SHARE)
    seeded = False if started14 else rng.random() < SEEDED_SHARE
    if started14:
        states = dict(ROUND14_STATES, **ROUND16_STATES) if round16 else ROUND14_STATES
        name = rng.choice(sorted(ROUND14_STATES) + sorted(ROUND14_DOUBLED)
                          + (sorted(ROUND16_STATES) * 2 if round16 else []))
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
    if round14:
        seq["round14"] = True
        seq["round15"] = True  # FIX106: the strict random tier judges I20 to I23 and the twin whose letters differ
        if round16:
            seq["round16_paths"] = True
            seq["check16"] = True  # FIX111: I24 and the twin over every substantive class join the random tier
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
        self.events = list(seq["events"]) + DRAIN
        self.every, self.last = every, len(self.events) - 1
        self.reach_at = len(seq["events"]) - 1  # the last step before the time drain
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
        broker is back in scope; a plain run keeps it for good, as before FIX91b."""
        self.person_silenced.add(ref)
        self.excuses[ref] = (self._inbound(conn, ref), slug)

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
                "AND r.sent_at IS NOT NULL AND r.state = 'sent' "
                "ORDER BY m.id LIMIT 1", (case["id"], request_kind)).fetchone()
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
        finally:
            conn.close()
        closed_before = {ref for ref, stage in before_stages.items() if is_closed(stage)}
        mark = len(self.server.messages)
        outbox_before = self._outbox()
        snap_before = self._snapshot() if not real and self._deep(step) else None
        code, data, _report = routine._execute(send=real, offline=True)
        if self.round14:  # FIX91b: a run's exit code and step errors are not thrown away
            bad = run_failures(code, data)
            if bad:
                raise Violation("R5", step, "the run did not finish cleanly: " + "; ".join(bad))
        conn = self._conn()
        try:
            if real:
                refs = self._smtp_case_refs(mark)
                closed_now = {ref for ref, stage in self._stages(conn).items() if is_closed(stage)}
                bad = check_i1(closed_before | closed_now, refs)
                if bad:
                    raise Violation("I1", step, f"letter sent on closed case {bad}")
                self._check_silence_letters(conn, before_sent, step)
                self._check_release_sent(conn, step)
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
            bad = check_i21([str(r[0]) for r in conn.execute(
                "SELECT CASE WHEN state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3 THEN 'planned' "
                "ELSE state END FROM requests WHERE case_id = ? AND kind = 'erasure_objection'",  # a retry still waits
                (int(case["id"]),))])
            if bad:
                raise Violation("I21", step, f"the run after the release on {ref}: " + "; ".join(bad))

    @staticmethod
    def _chain_response_rows(conn, case_id: int, ref: str) -> list:
        """The live response rows (statutory and extended) of every access or readdress letter in the chain of *ref*."""
        rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (case_id,)).fetchall()
        parents = {str(r["ref"]): str(r["parent_ref"] or "") for r in rows}
        root = chain_root(parents, ref)
        ids = [int(r["id"]) for r in rows
               if r["kind"] in ("access", "readdress") and chain_root(parents, str(r["ref"])) == root]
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
                "SELECT ref, kind, parent_ref, sent_at, CASE WHEN state = 'failed' AND state_reason LIKE "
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
            cases.append({"ref": str(case["ref"]), "stage": str(case["stage"]), "erasure_states": [
                "planned" if has_task and r["state"] == "failed" else str(r["state"])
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
        return {key for key, text in sql.items() if conn.execute(text).fetchone() is not None}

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
        silent = sum(1 for finding in health.check(conn, config.load_config()) if finding["code"] == "H023")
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
                    (cid,)).fetchone()),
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
            self.packs_seen.add(pack.name)
            bad = self._pack_problems(conn, pack, strict=True)
            if bad:
                raise Violation(bad[0][0], step, f"{pack.name}: {bad[0][1]}")

    @staticmethod
    def _reply_days(conn, ref: str) -> list:
        """The days of the reviewed substantive replies that answer request *ref*, by the model's own rule
        (FIX73, written without ``followup._substantive_replies``): a reply counts when it arrived strictly
        after the request was sent (the test clock stands still within a day, so a reply stamped at the
        same instant as the send is not an answer, F3) and it is linked to the request or to a reminder of
        it, or it is not linked to any request and came before the next request outside the chain went out.
        """
        row = conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()
        if row is None or not row["sent_at"]:
            return []
        sent = str(row["sent_at"])
        chain = {int(row["id"])} | {int(r[0]) for r in conn.execute(
            "SELECT id FROM requests WHERE case_id = ? AND parent_ref = ? AND kind = 'reminder'",
            (row["case_id"], ref))}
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
                day <= _dt.date.fromisoformat(date) for day in self._reply_days(conn, ref))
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
        return [("I9", text) for text in check_i9(sentences)] + problems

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
                except Violation as found:
                    if self.round14:
                        self._reach_at_stop(step)
                    return found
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
                self.commute = check_c1(keep_unexplained_by_letters(late), keep_unexplained_by_letters(early))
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


def run(seeds: int, base_seed: int = 1, max_steps: int = DEFAULT_MAX_STEPS, *, shrink_found=True,
        fixed=True, known=False, round13=False, fix88=False, refusal_check=True, reach_check=True,
        progress=None, round14=False, round15=False, round16=False, findings16=True,
        strict16=False) -> dict:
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
            for done, seed in enumerate(range(base_seed, base_seed + seeds), 1):
                seq = generate(seed, max_steps, round14, round16 and round14)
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
            "round16_findings": found_round16, "reach": reach,
            "reach_total": seeds, "refusals": refusals, "violations": violations, "by_invariant": counts}


def play(slugs, events, probe=None, draft=False, round14=False, twin=False, round15=False,
         same_second=False, round16=False) -> Violation | None:
    """Run ONE sequence in a fresh template home, the way ``run`` does, and return its violation (or None).

    *probe* is called as ``probe(runner, step, event)`` after each event (see ``Runner.execute``); the
    mutation killers of ``test_wp27_model_harness`` use it to read what the product did.  With *twin* (and
    *round14*) a sequence with one late review is also run with the review on arrival and C1 is judged.
    *round15* and *same_second* are the FIX102 options of a round-15 sequence (``ROUND15_FINDINGS``): the checks I20 and
    I21 and the compare of the twin when the letters differ, and the clock that gives one instant to a whole event.
    *round16* (FIX107) adds I24 and the twin compare for every substantive reply class (``ROUND16_FINDINGS``).
    """
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    original_pairs = drafting._template_pairs
    drafting._template_pairs = _cached_template_pairs()
    original_connect, db.connect = _unsynced_connect()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, FakeSMTP() as server:
            runner = Runner(build_template(Path(tmp), server.port), server, Path(tmp))
            seq = {"seed": "play", "brokers": list(slugs), "events": list(events), "draft": draft,
                   "round14": round14 or round15 or round16, "round15": round15 or round16, "round16": round16,
                   "same_second": same_second}
            return runner.execute_with_twin(seq, 1, probe) if twin else runner.execute(seq, 1, probe)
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
    args = parser.parse_args(argv)

    def progress(line: str) -> None:
        print(line, flush=True)

    if args.profile:
        import cProfile
        import pstats
        profiler = cProfile.Profile()
        summary = profiler.runcall(run, args.seeds, args.base_seed, args.max_steps, known=True,
                                   round13=True, fix88=True, progress=progress, round14=True, round15=True,
                                   round16=True)
        pstats.Stats(profiler, stream=sys.stdout).sort_stats("tottime").print_stats(20)
    else:
        summary = run(args.seeds, args.base_seed, args.max_steps, known=True, round13=True, fix88=True,
                      progress=progress, round14=True, round15=True, round16=True)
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
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0)))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS,
                     "REACH OF THE ROUND 13 AND 14 CODE PATHS"))
    print(reach_line(summary.get("reach", {}), summary.get("reach_total", 0), KEY_PATHS16,
                     "REACH OF THE ROUND 16 CODE PATHS"))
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
