"""Round 23 of the model (FIX140, model first): the case-hold rules, the fixed long-tier seeds of 8c759de and the
class-twice sweep.

Everything here is opt-in, so the round 20 to 22 findings and the suite tier of ``test_wp27_model`` read exactly what they
read before: a sequence asks for the hold rules with ``hold=True`` (``generate23`` and the hold sequences do), a fixed seed
is a literal (brokers, events, ``draft``), and the old ``judge_round22`` / ``sweep22`` stay as they are until FIX141
retires them.

THE HOLD RULES (round-23 brief, section A).  The model, not the product, decides which case is held: a message that was
handled (counted, not waiting for review) and whose class changes while it is read, by ``classify set``, by answering the
review task of a correction, or by any other path that calls ``set_class``.  A late review of a reply that still waits is
NOT a correction (it leaves ``needs_review`` set until the person answers) and is read exactly as an on-arrival class (C1).
For a held case:

* H1  no letter row and no complaint row is made by the product after the correction, and no planned, drafted or
      tempfail-retry letter is left at the step of the correction (the person's own letters, packs and resumes are absorbed);
* H2  every response deadline keeps its due date (a paused row aside), a missed row stays missed, and no new response row is
      derived from the new class; F5 (round 24): a NEW more_info reply after the hold may still move a row's record date
      later, as in v0.3.1 (the statutory date does not move), and only that;
* H3  one open hold task for the case, however many corrections: found by comparing the task ids before and after the
      correction (not by kind or key); its note names the latest class, and the commands it names exist and parse
      (``tasks done --outcome X`` closes with the CURRENT class of the message, never the old one);
* H4  closing the task does not end the hold: a held case whose task is closed and has no product hold flag is silent;
* H5  a product hold flag on a case the model does not hold.

``product_hold_flag`` is the contract FIX141 must implement: the product holds a case with ``cases.held_at`` (TEXT, UTC
ISO instant, set by ``classify.set_class`` on a handled message whose class changes, never cleared).  On the schema of
8c759de there is no such column and the accessor returns False.  A held case is accepted as not silent (I5, I11, I12, I16)
while its hold task is open, then while the flag is set; unheld cases are never excused.

The flip tags: a hold violation is ``FLIP-IN-FIX141``; the old faults are ``FLIP-IN-FIX142`` (the wrong letters: I26, I2) and
``FLIP-IN-FIX143`` (the silent and stuck cases: I5, I11, I16, I28).  The brief names the old faults but not which fix takes
which; this split is the builder's (FIX140).

ROUND 24 (FIX146, model first).  Five more rules for a held case, opt-in with ``hold24=True`` (the round-24 items carry it; the
round-23 tiers read what they read before):

* H6  a held case has no letter waiting to go (planned, drafted, a tempfail retry) except the person's own: a letter the
      correction left in ``send_unknown`` that the person then answers ``not_sent`` is cancelled, never re-drafted;
* H7  the hold task's note, written at the correction, says only what is true: a letter or task it says "stays" is there, a
      letter it lists as cancelled is cancelled;
* H8  a paused response date of a held case can be restarted: a waiting id_wall letter, an open more_info task or a resume
      date exists (what health H024 reads);
* H9  a held case whose stage says ``erasure_queued`` has an erasure letter behind it (I16 with no excuse for the hold);
* H10 a held closed case's re-scan is not a silent overdue row: the row is met and a NEW unheld case opens, as v0.3.1 does.

The flip tags of round 24: ``FLIP-IN-FIX147`` (F3, F1, I16), ``FLIP-IN-FIX148`` (F4), ``FLIP-IN-FIX149`` (I26, I28).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import model_invariants as m  # noqa: E402
from brokerrights import authorities, classify, cli, db, drafting, followup  # noqa: E402

FLIP_HOLD, FLIP_LETTERS, FLIP_SILENT = "FLIP-IN-FIX141", "FLIP-IN-FIX142", "FLIP-IN-FIX143"
FLIP_HELD24, FLIP_RESCAN24, FLIP_OLD24 = "FLIP-IN-FIX147", "FLIP-IN-FIX148", "FLIP-IN-FIX149"
HOLD_INVARIANTS = ("H1", "H2", "H3", "H4", "H5")
HOLD24_INVARIANTS = ("H6", "H7", "H8", "H9", "H10")
KEY_PATHS23 = ("class_corrected", "class_corrected_twice", "class_away_and_back")
#: the days a sweep cell and a generated sequence run on after EACH change (round-23 brief, A5)
FORWARD23 = 45

#: what a fixed seed of the long tier was run with (``generate(round14..round19=True)`` of the 8c759de long run); the
#: shrunk sequences of the log do not record ``draft``, so each item carries it as a literal
FLAGS = dict(round14=True, round15=True, round16_paths=True, check16=True, round17_paths=True, round17=True,
             round18_paths=True, round18=True, round19_paths=True)


def _item(name: str, invariant: str, seed: int, brokers: list, events: list, flip: str, draft: bool = False) -> dict:
    return {"name": name, "invariant": invariant, "seed": seed, "brokers": brokers, "draft": draft, "events": events,
            "flip": flip}


_RR = ["run_real"]

#: the 27 violating long-tier seeds of 8c759de that are asserted (shrunk sequences; the triage table is
#: ``logs/round22-triage.md``).  The seven of I9 and C1 are ``ROUND23_KNOWN``: listed, not asserted either way.
ROUND23_SEEDS = [
    # I26: two reminders for one response date (FIX142)
    _item("I26 20740", "I26", 20740, ["uk-search"], [_RR, ["reply", 1, "bounce", "linked"], ["time", 33], ["time", 33], _RR, ["time", 40], _RR, ["new_address", 0], _RR], FLIP_LETTERS),
    _item("I26 20827", "I26", 20827, ["pt-people"], [_RR, ["time", 34], _RR, ["time", 15], _RR, ["release_erasure", 0], _RR, ["reply", 0, "moved", "linked"], _RR], FLIP_LETTERS, True),
    _item("I26 21159", "I26", 21159, ["pt-people", "uk-search"], [_RR, ["time", 28], ["time", 6], _RR, ["time", 15], _RR, ["reply", 0, "moved", "linked"], _RR], FLIP_LETTERS),
    _item("I26 21216", "I26", 21216, ["es-lists", "de-adr", "uk-search"], [_RR, ["reply", 0, "bounce", "domain"], ["time", 34], _RR, ["time", 33], _RR, ["new_address", 0], _RR], FLIP_LETTERS),
    _item("I26 21443", "I26", 21443, ["pt-people", "tempfail"], [_RR, ["time", 34], _RR, ["time", 15], _RR, ["reply", 0, "moved", "linked"], _RR], FLIP_LETTERS),
    _item("I26 21604", "I26", 21604, ["pt-people"], [_RR, ["time", 34], _RR, ["time", 15], _RR, ["reply", 1, "moved", "linked"], _RR], FLIP_LETTERS),
    _item("I26 22215", "I26", 22215, ["pt-people"], [_RR, ["time", 28], ["time", 6], _RR, ["time", 15], _RR, ["reply", 1, "moved", "linked"], _RR], FLIP_LETTERS),
    _item("I26 22845", "I26", 22845, ["pt-people"], [_RR, ["time", 34], _RR, ["time", 15], _RR, ["reply", 1, "moved", "linked"], _RR], FLIP_LETTERS),
    # I2: a silence letter before its date plus grace (FIX142)
    _item("I2 21218", "I2", 21218, ["pt-people"], [_RR, ["reply", 0, "moved", "linked"], ["reply", 0, "more_info", "linked"]], FLIP_LETTERS),
    _item("I2 21241", "I2", 21241, ["pt-people"], [_RR, ["reply", 0, "moved", "linked"], ["reply", 2, "more_info", "linked"]], FLIP_LETTERS),
    _item("I2 22609", "I2", 22609, ["pt-people", "tempfail"], [_RR, ["reply", 0, "moved", "linked"], ["reply", 0, "more_info", "ref"]], FLIP_LETTERS),
    _item("I2 22635", "I2", 22635, ["pt-people"], [_RR, ["reply", 0, "moved", "linked"], ["reply", 1, "more_info", "linked"]], FLIP_LETTERS),
    # I5 old: a silent case (FIX143)
    _item("I5 21305", "I5", 21305, ["de-adr"], [_RR, ["reply", 0, "data_provided", "linked"], _RR], FLIP_SILENT, True),
    _item("I5 22528", "I5", 22528, ["tempfail", "pt-people", "es-lists"], [_RR, ["reply", 2, "data_provided", "linked"], _RR], FLIP_SILENT, True),
    # I5 new since FIX120 (66705f8): a late review of an extension notice, then a data reply (FIX143)
    _item("I5 20358", "I5", 20358, ["pt-people"], [_RR, ["time", 2], ["reply", 0, "extension", "domain"], _RR, ["time", 32], _RR, ["time", 15], _RR, ["time", 33], _RR, ["time", 15], _RR, ["review", 0, "extension"], _RR, ["reply_reminder", 1, "data_provided", "linked"], _RR], FLIP_SILENT),
    _item("I5 21409", "I5", 21409, ["pt-people"], [_RR, ["time", 2], ["reply", 0, "extension", "domain"], _RR, ["time", 32], _RR, ["time", 15], _RR, ["time", 33], _RR, ["time", 15], _RR, ["review", 0, "extension"], _RR, ["reply", 0, "data_provided", "linked"], _RR], FLIP_SILENT),
    # I11: a case stuck in new (FIX143)
    _item("I11 20072", "I11", 20072, ["pt-people", "fr-mkt", "tempfail"], [_RR, ["scope", 2, 0], _RR], FLIP_SILENT, True),
    _item("I11 20613", "I11", 20613, ["pt-people", "tempfail"], [_RR, ["scope", 1, 0], _RR], FLIP_SILENT),
    _item("I11 20691", "I11", 20691, ["tempfail", "pt-people"], [_RR, ["scope", 2, 0], _RR], FLIP_SILENT),
    _item("I11 21719", "I11", 21719, ["tempfail"], [_RR, ["scope", 1, 0], _RR], FLIP_SILENT),
    _item("I11 21818", "I11", 21818, ["tempfail"], [_RR, ["scope", 0, 0], _RR], FLIP_SILENT),
    _item("I11 22448", "I11", 22448, ["pt-people", "tempfail"], [_RR, ["scope", 1, 0], _RR], FLIP_SILENT),
    _item("I11 22507", "I11", 22507, ["pt-people", "tempfail"], [_RR, ["scope", 1, 0], _RR], FLIP_SILENT),
    _item("I11 22591", "I11", 22591, ["pt-people", "tempfail", "fr-mkt"], [_RR, ["scope", 1, 0], _RR], FLIP_SILENT),
    # I16: erasure_queued with no erasure letter (FIX143)
    _item("I16 21931", "I16", 21931, ["pt-people"], [_RR, ["mailbox_down", 0], ["reply", 0, "data_provided", "linked"], _RR, ["cancel_pending", 2], ["reply", 0, "claimed_erased", "linked"]], FLIP_SILENT),
    _item("I16 22745", "I16", 22745, ["pt-people"], [_RR, ["mailbox_down", 0], ["reply", 0, "data_provided", "linked"], _RR, ["cancel_pending", 2], ["reply", 1, "no_data", "domain"]], FLIP_SILENT),
]

#: listed as known items only (the brief: stay in the known issues unless they prove to be wrong letters or silent cases);
#: nothing asserts them either way.  I28 22705 moved here in FIX143 (``logs/round20-known-issues.md``, R23-I28)
ROUND23_KNOWN = [
    {"invariant": "I28", "seed": 22705, "brokers": ["pt-people"], "draft": False, "events": [_RR, ["time", 34], ["mailbox_down", 0], _RR, ["cancel_pending", 1], ["hard_bounce", 2]]},
    {"invariant": "I9", "seed": 20644, "brokers": ["pt-people", "uk-search"], "draft": False, "events": [_RR, ["reply", 0, "moved", "linked"], _RR, ["interrupt", 0, "readdress"], ["reply", 0, "data_provided", "linked"], _RR]},
    {"invariant": "I9", "seed": 21134, "brokers": ["pt-people"], "draft": False, "events": [_RR, ["reply", 0, "moved", "linked"], _RR, ["interrupt", 0, "readdress"], ["reply", 2, "data_provided", "domain"], _RR, ["review", 0, "data_provided"]]},
    {"invariant": "I9", "seed": 22102, "brokers": ["pt-people"], "draft": False, "events": [_RR, ["reply", 0, "moved", "linked"], _RR, ["interrupt", 0, "readdress"], ["reply", 1, "data_provided", "ref"], _RR]},
    {"invariant": "I9", "seed": 22168, "brokers": ["pt-people"], "draft": False, "events": [_RR, ["reply", 0, "moved", "linked"], _RR, ["interrupt", 0, "readdress"], ["reply", 0, "data_provided", "domain"], _RR, ["review", 2, "data_provided"]]},
    {"invariant": "C1", "seed": 20326, "brokers": ["pt-people"], "draft": True, "events": [_RR, _RR, ["run_dry"], ["reply", 0, "refused", "ref"], ["reply", 2, "bounce", "ref"], _RR, ["resume", 2], ["time", 33], ["run_dry"], ["resume", 0], _RR, ["complaint_filed", 0], ["time", 28], _RR, ["reply", 2, "more_info", "domain"], _RR, ["more_info_done", 0, "answered_by_human"], ["time", 40], ["review", 1, "extension"], _RR, ["cancel_pending", 1]]},
    {"invariant": "C1", "seed": 22412, "brokers": ["pt-people", "uk-search"], "draft": False, "events": [_RR, ["time", 28], ["reply", 0, "extension", "domain"], _RR, ["time", 6], _RR, ["time", 15], _RR, ["review", 2, "refused"], ["close", 0], ["reply_readdress", 1, "refused", "linked"], ["reply", 0, "use_form", "domain"], _RR, ["form_done", "submitted"]]},
    {"invariant": "C1", "seed": 22812, "brokers": ["pt-people", "tempfail"], "draft": False, "events": [_RR, ["time", 34], _RR, ["time", 3], ["reply", 0, "refused", "domain"], _RR, _RR, ["reply", 1, "other", "domain"], _RR, ["time", 8], ["review", 1, "data_provided"], _RR]},
]


def seed_sequence(item: dict) -> dict:
    """The sequence dict of a fixed seed or hold sequence: literal brokers, events and ``draft``, never recomputed."""
    return dict(seed=item.get("seed", item["name"]), brokers=list(item["brokers"]),
                events=[tuple(e) for e in item["events"]], draft=bool(item.get("draft")),
                **dict(FLAGS, **item.get("flags", {})), **({"hold": True} if item.get("hold") else {}),
                **({"hold24": True} if item.get("hold24") else {}), **({"hold25": True} if item.get("hold25") else {}),
                **({"hold26": True} if item.get("hold26") else {}),
                **({"check27": True} if item.get("check27") else {}),
                **({"authorities27": list(item["authorities27"])} if item.get("authorities27") else {}),
                **({"only": tuple(item["only"])} if item.get("only") else {}))


# ---------------------------------------------------------------------------
# The hold rules as pure functions over plain data (a unit test calls each one)
# ---------------------------------------------------------------------------

def product_hold_flag(conn, case_id: int) -> bool:
    """The product's hold flag of a case: ``cases.held_at`` is set.  THIS IS THE CONTRACT FIX141 MUST IMPLEMENT (see the
    module doc).  False on a schema without the column, as at 8c759de."""
    if "held_at" not in {row[1] for row in conn.execute("PRAGMA table_info(cases)")}:
        return False
    row = conn.execute("SELECT held_at FROM cases WHERE id = ?", (case_id,)).fetchone()
    return bool(row and row[0])


def command_table() -> dict:
    """``{command: {sub-command: {--option, ...}}}`` read from the real parser (``cli.build_parser``)."""
    import argparse as _ap

    def subs(parser):
        for action in parser._actions:
            if isinstance(action, _ap._SubParsersAction):
                return action.choices
        return {}
    table = {}
    for name, parser in subs(cli.build_parser()).items():
        table[name] = {sub: {o for a in q._actions for o in a.option_strings if o.startswith("--")}
                       for sub, q in subs(parser).items()}
        table[name]["*"] = {o for a in parser._actions for o in a.option_strings if o.startswith("--")}
    return table


_CMD_START = r"(?:`(?P<tick>[^`]+)`|(?:: |\bor |\brun |\buse )(?P<plain>(?:brokerrights )?[a-z][a-z-]* [a-z][^,.;`]*))"


def note_command_problems(note: str, table: dict) -> list[str]:
    """Every command the note names (in backticks, or after ``: ``, ``or ``, ``run `` or ``use ``) that is not a command of the
    parser, or names an option it does not have."""
    problems = []
    for match in re.finditer(_CMD_START, note):
        text = (match.group("tick") or match.group("plain") or "").strip()
        text = re.sub(r"^brokerrights ", "", text)
        words = text.split()
        if len(words) < 2 or words[0] not in table:
            if words and re.fullmatch(r"[a-z][a-z-]*", words[0]) and len(words) > 1 and match.group("tick"):
                problems.append(f"`{text}`: {words[0]} is not a command")
            continue
        top, subs = words[0], table[words[0]]
        has_subs = len(subs) > 1
        sub = words[1] if has_subs and not words[1].startswith("-") else None
        if has_subs and sub not in subs:
            problems.append(f"`{text}`: {top} has no sub-command {words[1]!r}")
            continue
        allowed = subs[sub] if sub else subs["*"]
        for word in words:
            if word.startswith("--") and word.split("=")[0] not in allowed | {"--json", "--home", "--help"}:
                problems.append(f"`{text}`: {top}{' ' + sub if sub else ''} has no option {word}")
    return problems


def check_h1(held_ids: set, rows: list, at_correction: bool, pending_states) -> list[str]:
    """H1.  *rows* are ``(id, kind, state, state_reason, attempts)`` of the case's letters now; *held_ids* the ids at the
    correction (and the ones the person made since).  A row the product made is a letter after the hold; at the step of the
    correction a planned, drafted or tempfail-retry letter was not cancelled (``sending`` and ``send_unknown`` are left)."""
    out = [f"a new {kind} letter row {rid} after the hold" for rid, kind, _s, _r, _a in rows if rid not in held_ids]
    if at_correction:
        out += [f"the {kind} letter {rid} is still {state} after the correction" for rid, kind, state, reason, attempts in rows
                if state in pending_states or (state == "failed" and attempts < 3 and str(reason or "").startswith("tempfail"))]
    return out


def check_h1_packs(held_ids: set, ids: set) -> list[str]:
    return [f"a new complaint row {i} after the hold" for i in sorted(ids - held_ids)]


def check_h2(held: dict, now: dict, new_more_info=False) -> list[str]:
    """H2.  *held* and *now* are ``{row id: (due_date, status, paused[, paused_days])}`` of the case's response deadlines: a row
    keeps its due date (unless it is paused, then or now), a missed row stays missed, and no row is made after the hold.

    F5 (owner ruling), strict since N5 (FIX151): only a NEW more_info reply on the case may move a record date, and only by what
    that reply implies.  *new_more_info* is a ``{row id: due date}`` dict: for each row the new reply paused, the date its clock
    gives for that pause (``Runner23._implied25``).  The row may move LATER to exactly that date; no other row, no other date, no
    other cause.  ``False``, an empty dict or a bare ``True`` allow no move at all (the old rule let any later move of any row
    through once ``True`` was passed)."""
    out = []
    allowed = new_more_info if isinstance(new_more_info, dict) else {}
    for rid, held_row in held.items():
        due, status, paused = held_row[:3]
        if rid not in now:
            out.append(f"deadline row {rid} is gone")
            continue
        due2, status2, paused2 = now[rid][:3]
        moved = str(due)[:10] != str(due2)[:10]
        if not paused and not paused2 and moved and not (str(allowed.get(rid, ""))[:10] == str(due2)[:10]
                                                          and str(due2)[:10] > str(due)[:10]):
            out.append(f"deadline row {rid} moved from {str(due)[:10]} to {str(due2)[:10]}"
                       + (f", not to the {str(allowed[rid])[:10]} the pause of the new more_info reply gives" if rid in allowed else ""))
        if status == "missed" and status2 != "missed":
            out.append(f"deadline row {rid} was missed and is now {status2}")
    out += [f"a new response row {rid} ({now[rid][1]}) after the hold" for rid in sorted(set(now) - set(held))]
    return out


def check_h3(tasks_before: set, tasks_after: list, hold_ids: set, cls_now: str, table: dict) -> tuple[list[str], set]:
    """H3, at the step of a correction.  *tasks_after* is ``[{id, status, note}]`` of the case; the hold task is found by id,
    not by kind or key: the tasks that did not exist before this correction, and those of the earlier corrections.  Returns
    the problems and the ids that make up the hold task(s)."""
    # a task the product opens beside the hold task (the more_info task that lets a paused date restart, R24 F1) has no
    # ``hold`` mark and is not a hold task; a task with no mark at all (a unit test's plain dict) is read as one
    ids = set(hold_ids) | {t["id"] for t in tasks_after if t["id"] not in tasks_before and t.get("hold", True)}
    open_now = [t for t in tasks_after if t["id"] in ids and t["status"] == "open"]
    out = []
    if len(open_now) != 1:
        out.append(f"{len(open_now)} open hold tasks for the case (want exactly one)")
        return out, ids
    note = str(open_now[0]["note"] or "")
    if not note.strip():
        out.append("the hold task has no note")
    if cls_now not in note:
        out.append(f"the hold task's note does not name the class now ({cls_now}): {note[:160]!r}")
    for outcome in re.findall(r"tasks done --outcome ([a-z_]+)", note):
        if outcome != cls_now:
            out.append(f"the note closes the task with --outcome {outcome}, which sets the class back from {cls_now}")
    out += [f"the note names a command that does not work: {p}" for p in note_command_problems(note, table)]
    return out, ids


def check_h4(held: bool, open_hold_tasks: int, flag: bool) -> list[str]:
    """H4 (silence): a held case is accepted while a hold task is open, then while the product flag is set."""
    return ["a held case with no open hold task and no product hold flag (closing the task left it silent)"] \
        if held and not open_hold_tasks and not flag else []


def check_h5(held: bool, flag: bool) -> list[str]:
    return ["the product holds a case that the model does not hold"] if flag and not held else []


# -- round 24: five more rules for a held case (``hold24``) ------------------

#: what the hold note says "stays", and what must then be there (``facts``: live letter kinds, open task kinds, extended
#: response rows that are not cancelled, whether the case is closed).  A note that makes no such claim says nothing false.
NOTE_CLAIMS24 = (
    ("the erasure letter it planned stays", "the erasure letter", lambda f: "erasure_objection" in f["live"]),
    ("the pause it took and the id_wall letter stay", "the id_wall letter", lambda f: "id_wall_reply" in f["live"]),
    ("the pause it took stays until its more_info task is answered", "an open more_info task",
     lambda f: "more_info" in f["open_tasks"]),
    ("the extended response date it opened stays", "an extended response date", lambda f: f["extended_rows"] > 0),
    ("the case it closed stays closed", "a closed case", lambda f: f["closed"]),
)


def check_h6(own: set, rows: list, pending_states) -> list[str]:
    """H6.  *rows* are ``(id, kind, state, state_reason, attempts)``; *own* the ids of the person's own letters.  A held case
    has no other letter waiting to go: planned, drafted, or a tempfail that waits for its retry."""
    return [f"the {kind} letter {rid} waits to be sent ({state}) on a held case" for rid, kind, state, reason, attempts in rows
            if rid not in own and (state in pending_states or (state == "failed" and attempts < 3
                                                                and str(reason or "").startswith("tempfail")))]


def check_h7(note: str, facts: dict, states_by_ref: dict) -> list[str]:
    """H7, at the correction.  A letter or task the note says "stays" is there, and a letter it lists as cancelled is cancelled."""
    out = [f"the note says {claim!r}, but {need} is not there" for claim, need, true in NOTE_CLAIMS24
           if claim in note and not true(facts)]
    listed = re.search(r"cancelled: ([^.]*)\.", note)
    for ref in (x.strip() for x in listed.group(1).split(",")) if listed else ():
        if states_by_ref.get(ref) != "cancelled":
            out.append(f"the note lists {ref} as cancelled, but it is {states_by_ref.get(ref, 'not a letter of the case')}")
    return out


def check_h11(note: str, facts: dict) -> list[str]:
    """H11 (round 25, N2).  H7 reads the note once, at the correction; this reads it again at every step (opt-in ``hold25``).  A
    letter the note says "stays" is still there: a letter the person answers ``not_sent`` is cancelled, and a note that goes on
    saying it stays is false.  Only the two letter claims are read again: the note of a pause or a date is true when it is
    written and is not asked to follow what the person does later."""
    return [f"the note still says {claim!r}, but {need} is not there" for claim, need, true in NOTE_CLAIMS24[:2]
            if claim in note and not true(facts)]


#: round 26 (FIX156, D3): the replies that pause a response date and, once the person answers or declines the more_info task they
#: open, restart it (F5 for a more_info reply; D3 for the new ID demand of the N4 restart)
PAUSING_CLASSES26 = ("more_info_request", "id_request")
HOLD26_INVARIANTS = ("H12",)

#: what the hold note says the engine did or left, and what must then be there (``facts``: the kinds of the letters that are
#: cancelled, the open response rows that are paused).  A note that makes no such claim says nothing false.
NOTE_CLAIMS26 = (
    ("its id_wall letter was cancelled above", "the case has no cancelled id_wall letter", lambda f: "id_wall_reply" in f["cancelled"]),
    ("no pause was taken", "a response date of the case is paused", lambda f: f["paused_rows"] == 0),
)


def check_h12(note: str, facts: dict) -> list[str]:
    """H12 (round 26, P2), at the correction.  The note says only what the engine did: it does not say a letter was cancelled
    when none was, and does not say no pause was taken while a response date is paused."""
    return [f"the note says {claim!r}, but {why}" for claim, why, true in NOTE_CLAIMS26 if claim in note and not true(facts)]


def tie_pauses26(now: dict, seen: dict, tied: dict, replies: list, used: set) -> tuple:
    """F5 and D3 (round 26): tie each growth of a row's paused days to the reply that paused it.  *now* and *seen* are
    ``{row id: paused days}`` now and at the last look, *tied* the days already tied per row, *replies* the ids of the new
    pausing replies, *used* those already tied.  A growth is tied to the first reply not used (one reply, one growth, however many
    rows grew with it); a growth with no reply left is returned as untied and its days are not allowed to move the date.
    Returns ``(tied, used, untied row ids)``."""
    tied, used = dict(tied), set(used)
    grown = sorted(rid for rid, days in now.items() if days > seen.get(rid, 0))
    free = [r for r in sorted(replies) if r not in used]
    if grown and free:
        used.add(free[0])
        tied.update({rid: now[rid] for rid in grown})
        return tied, used, []
    return tied, used, grown


def check_h8(stuck_dates: int, id_wall_waiting: bool, more_info_open: bool) -> list[str]:
    """H8.  *stuck_dates*: paused response dates with no resume date.  Something must be able to restart them, as health H024
    reads it: a waiting id_wall letter or an open more_info task."""
    return [f"{stuck_dates} response date(s) are paused and nothing can restart them (no waiting id_wall letter, no open "
            "more_info task, no resume date)"] if stuck_dates and not id_wall_waiting and not more_info_open else []


def check_h9(case: dict) -> list[str]:
    """H9: the stage of a held case is true to its letters, with no excuse for the hold: ``model_invariants.check_i16`` on it."""
    return m.check_i16([case])


def check_h10(rows: list, today: str) -> list[str]:
    """H10.  *rows*: ``(id, due_date, status, broker_enabled)`` of the re-scan rows of a held closed case, read after a real
    run.  A row still open past its date, with its broker in scope, is a silent overdue row: the re-scan opens a NEW case."""
    return [f"re-scan row {rid} is still {status} on {today}, past {str(due)[:10]}, and no new round was opened"
            for rid, due, status, enabled in rows if status == "open" and enabled and str(due)[:10] <= today]


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

#: the letter states a correction must have cancelled (``sending`` and ``send_unknown`` are left alone: the letter may have left)
UNSENT = frozenset(m.PENDING) - {"sending", "send_unknown"}

#: the person's own acts that make letters, packs or rows of a held case (absorbed into what the hold knows)
HUMAN_MAKES = {"tasks_letter", "new_address", "release_erasure", "complaint_filed", "resume", "file_outside",
               "form_done"}  # form_done: the person submitted the form, which opens its own statutory date (FIX141)


class Runner23(m.Runner):
    """The model's runner with the hold rules (a sequence with ``hold=True``); without it, it is the old runner."""

    def _enter(self, seq: dict, every: int = 1):
        super()._enter(seq, every)
        self.hold23 = bool(seq.get("hold"))
        self.hold24 = self.hold23 and bool(seq.get("hold24"))
        self.hold25 = self.hold24 and bool(seq.get("hold25"))
        self.hold26 = self.hold24 and bool(seq.get("hold26"))
        self.check27 = bool(seq.get("check27"))  # round 27: W1 and D2, read once at the last step
        self._authorities27 = None
        if seq.get("authorities27"):  # a temp authorities file in this temp home (never the shipped data/authorities.json)
            self._authorities27 = authorities.AUTHORITIES_PATH
            authorities.AUTHORITIES_PATH = write_authorities27(self.home, seq["authorities27"])
        self.held: dict[str, dict] = {}
        self.class_log: dict[int, list] = {}
        self.corrections: dict[str, int] = {}
        self.paths23: set[str] = set()
        self.table23 = command_table() if self.hold23 else {}

    # -- reads -----------------------------------------------------------
    def _messages23(self, conn) -> dict:
        return {int(r["id"]): (int(r["case_id"]), str(r["classification"]), r["handled_at"] is not None, int(r["needs_review"]))
                for r in conn.execute("SELECT id, case_id, classification, handled_at, needs_review FROM messages "
                                      "WHERE direction = 'in'")}

    @staticmethod
    def _task_rows(conn, case_id: int) -> list:
        out = []
        for r in conn.execute("SELECT id, status, payload_json FROM human_tasks WHERE case_id = ? ORDER BY id", (case_id,)):
            try:
                payload = json.loads(r["payload_json"] or "{}")
                note, hold = payload.get("note", ""), bool(payload.get("hold"))
            except (ValueError, AttributeError):
                note, hold = str(r["payload_json"] or ""), False
            out.append({"id": int(r["id"]), "status": str(r["status"]), "note": note, "hold": hold})
        return out

    @staticmethod
    def _letters23(conn, case_id: int) -> list:
        return [(int(r["id"]), str(r["kind"]), str(r["state"]), r["state_reason"], int(r["attempts"] or 0)) for r in conn.execute(
            "SELECT id, kind, state, state_reason, attempts FROM requests WHERE case_id = ?", (case_id,))]

    @staticmethod
    def _deadlines23(conn, case_id: int) -> dict:
        return {int(r["id"]): (str(r["due_date"]), str(r["status"]), r["paused_from"] is not None,
                               int(r["paused_days"] or 0)) for r in conn.execute(
            "SELECT id, due_date, status, paused_from, paused_days FROM deadlines WHERE case_id = ? "
            "AND kind IN ('statutory_response', 'extended_response')", (case_id,))}

    @staticmethod
    def _packs23(conn, case_id: int) -> set:
        return {int(r[0]) for r in conn.execute("SELECT id FROM complaints WHERE case_id = ?", (case_id,))}

    def _baseline23(self, conn, case_id: int) -> dict:
        return {"requests": {row[0] for row in self._letters23(conn, case_id)}, "packs": self._packs23(conn, case_id),
                "deadlines": self._deadlines23(conn, case_id)}

    @staticmethod
    def _implied25(conn, case_id: int, hold: dict) -> dict:
        """N5: what a new more_info reply implies for each response row it paused: ``{row id: the due date the clock gives}``.  A
        row is paused by that reply when its ``paused_days`` grew since the hold; the date is the product's own ``clock`` rule for
        the start date and the paused days now (``followup._due_after_pause``), so a weekend roll is not mistaken for a move."""
        out = {}
        for row in conn.execute("SELECT id, kind, start_date, paused_days FROM deadlines WHERE case_id = ? "
                                "AND kind IN ('statutory_response', 'extended_response')", (case_id,)):
            base = hold["deadlines"].get(int(row["id"]))
            if base is not None and len(base) > 3 and int(row["paused_days"] or 0) > base[3]:
                out[int(row["id"])] = followup._due_after_pause(row, int(row["paused_days"])).isoformat()
        return out

    def _implied26(self, conn, case_id: int, hold: dict, deadlines: dict) -> dict:
        """F5 and D3 (round 26): ``{row id: due date}`` for each row whose paused days grew since the hold AND whose growth is tied
        to a new reply of the person's case that pauses (a more_info reply or an id_request, one reply per growth), by exactly the
        days of that pause (``followup._due_after_pause``).  A growth that no unused reply explains is not allowed: H2 fires."""
        # round 27 (Q5): a reply that PAUSED the row stays the cause of the pause after the person corrects its class (the product keeps
        # the pause until its more_info task is answered), so a reply counts when ANY class it had was a pausing one
        replies = [int(r["id"]) for r in conn.execute(
            "SELECT id, classification FROM messages WHERE case_id = ? AND direction = 'in' AND id > ? ORDER BY id",
            (case_id, hold["last_msg"]))
            if str(r["classification"]) in PAUSING_CLASSES26
            or (COUNT_CORRECTED_REPLIES27 and set(self.class_log.get(int(r["id"]), ())) & set(PAUSING_CLASSES26))]
        now = {rid: row[3] for rid, row in deadlines.items() if rid in hold["deadlines"] and len(hold["deadlines"][rid]) > 3}
        seen = hold.setdefault("seen26", {rid: row[3] for rid, row in hold["deadlines"].items() if len(row) > 3})
        tied, used, _untied = tie_pauses26(now, seen, hold.setdefault("tied26", {}), replies, hold.setdefault("used26", set()))
        hold["tied26"], hold["used26"], hold["seen26"] = tied, used, {**seen, **now}
        out = {}
        for row in conn.execute("SELECT id, kind, start_date, paused_days FROM deadlines WHERE case_id = ? "
                                "AND kind IN ('statutory_response', 'extended_response')", (case_id,)):
            rid = int(row["id"])
            base = hold["deadlines"].get(rid)
            if base is not None and len(base) > 3 and tied.get(rid, 0) > base[3]:
                out[rid] = followup._due_after_pause(row, tied[rid]).isoformat()
        return out

    def _facts26(self, conn, case_id: int) -> dict:
        """What the hold note of a corrected id_request can claim about the engine's own work (H12), read from the case now."""
        cancelled = {str(r[0]) for r in conn.execute("SELECT kind FROM requests WHERE case_id = ? AND state = 'cancelled'", (case_id,))}
        paused = conn.execute("SELECT COUNT(*) FROM deadlines WHERE case_id = ? AND status = 'open' AND paused_from IS NOT NULL "
                              "AND kind IN ('statutory_response', 'extended_response')", (case_id,)).fetchone()[0]
        return {"cancelled": cancelled, "paused_rows": int(paused)}

    def _facts24(self, conn, case_id: int) -> dict:
        """What a hold note can claim stands, read from the case now (H7)."""
        live = {str(r["kind"]) for r in conn.execute(
            "SELECT kind, state, state_reason, attempts FROM requests WHERE case_id = ?", (case_id,))
            if str(r["state"]) in m.LIVE_LETTER_STATES or (str(r["state"]) == "failed" and int(r["attempts"] or 0) < 3
                                                           and str(r["state_reason"] or "").startswith("tempfail"))}
        open_tasks = {str(r[0]) for r in conn.execute("SELECT kind FROM human_tasks WHERE case_id = ? AND status = 'open'",
                                                      (case_id,))}
        extended = conn.execute("SELECT COUNT(*) FROM deadlines WHERE case_id = ? AND kind = 'extended_response' "
                                "AND status != 'cancelled'", (case_id,)).fetchone()[0]
        stage = str(conn.execute("SELECT stage FROM cases WHERE id = ?", (case_id,)).fetchone()[0])
        return {"live": live, "open_tasks": open_tasks, "extended_rows": int(extended), "closed": m.is_closed(stage)}

    def _hits24(self, conn, case, hold: dict) -> list:
        """The round-24 rules H6 to H10 for one held case: ``[(rule, line)]``."""
        cid, hits = int(case["id"]), []
        rows = self._letters23(conn, cid)
        hits += [("H6", line) for line in check_h6(hold["own"], rows, UNSENT)]
        marks = ", ".join("?" for _ in followup._RESPONSE_KINDS)
        stuck = [d for d in conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? AND status = 'open' AND paused_from IS NOT NULL AND kind IN ("
            + marks + ")", (cid, *followup._RESPONSE_KINDS)) if followup._resume_date(conn, d) is None]
        waiting = conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND (state NOT IN ('sent', 'cancelled', "
            "'failed', 'bounced') OR (state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3))",
            (cid,)).fetchone() is not None
        more_info = conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'",
                                 (cid,)).fetchone() is not None
        if case["paused_at"] is None:
            hits += [("H8", line) for line in check_h8(len(stuck), waiting, more_info)]
        has_task = conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'dead_address' AND status = 'open'",
                                (cid,)).fetchone() is not None
        erasure = []
        # R30 (FIX175): a letter the mail server rejected (bounced, smtp 5xx) with a dead_address task (any status) keyed on THAT letter
        # is accepted for its label too, as in model_invariants._check_round14 (the stage label stays erasure_queued, a known minor fault)
        keyed = {int(r[0]) for r in conn.execute(
            "SELECT r.id FROM requests r JOIN human_tasks t ON t.case_id = r.case_id AND t.task_key = r.ref AND "
            "t.kind = 'dead_address' WHERE r.case_id = ?", (cid,))}
        for _rid, kind, state, reason, attempts in rows:
            if kind == "erasure_objection":  # a retry that still waits, or a failed letter in a person's hands, is planned
                retry = state == "failed" and attempts < 3 and str(reason or "").startswith("tempfail")
                rejected = state == "bounced" and str(reason or "").startswith("smtp 5") and int(_rid) in keyed
                erasure.append("planned" if retry or (has_task and state == "failed") or rejected else state)
        hits += [("H9", line) for line in check_h9({
            "ref": str(case["ref"]), "stage": str(case["stage"]), "erasure_states": erasure,
            "open_draft": conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                                       "AND status = 'open'", (cid,)).fetchone() is not None})]
        if self._now_kind == "run_real" and m.is_closed(str(case["stage"])):
            scans = [(int(r["id"]), str(r["due_date"]), str(r["status"]), bool(r["enabled"])) for r in conn.execute(
                "SELECT d.id, d.due_date, d.status, b.enabled FROM deadlines d JOIN cases c ON c.id = d.case_id "
                "JOIN brokers b ON b.id = c.broker_id WHERE d.case_id = ? AND d.kind = 'rescan_due'", (cid,))]
            hits += [("H10", line) for line in check_h10(scans, self.day.isoformat())]
        if self.hold25:  # H11: the hold note, read NOW, still says only what is true about its letters
            note = next((t["note"] for t in self._task_rows(conn, cid) if t["id"] in hold["tasks"] and t["status"] == "open"), "")
            hits += [("H11", line) for line in check_h11(str(note), self._facts24(conn, cid))]
        return hits

    @property
    def _only_set(self) -> tuple:
        only = self.only
        return tuple(only) if isinstance(only, (tuple, list, set, frozenset)) else ((only,) if only else ())

    def _violation(self, hits: list, step: int, prefix: str = "") -> m.Violation:
        """The violation to raise for *hits* (``[(rule, line)]``): the first rule the sequence is judged by, else the first."""
        only = self._only_set
        rule = next((h[0] for h in hits if not only or h[0] in only), hits[0][0])
        return m.Violation(rule, step, prefix + "; ".join(line for r, line in hits if r == rule))

    # -- events ----------------------------------------------------------
    def _leave(self):
        if self._authorities27 is not None:
            authorities.AUTHORITIES_PATH, self._authorities27 = self._authorities27, None
        super()._leave()

    def _apply(self, event: tuple, step: int) -> None:
        if event[0] == "set_country":  # round 27: the subject's country (the shipped authorities file has an entry for PT only)
            self.step_now = step
            conn = self._conn()
            try:
                conn.execute("UPDATE subjects SET country = ?", (event[1],))
                conn.commit()
            finally:
                conn.close()
            return None
        if event[0] != "fix_action":
            return super()._apply(event, step)
        # a real crash leaves the action row of a send_unknown letter 'unknown' (the model's interrupt leaves it 'done', so the
        # mailer would never claim the letter again: a model artifact, not the product; the round-23 review's repro, F3)
        self.step_now = step
        conn = self._conn()
        try:
            conn.execute("UPDATE actions SET state = 'unknown' WHERE request_id IN "
                         "(SELECT id FROM requests WHERE state = 'send_unknown')")
            conn.commit()
        finally:
            conn.close()

    def apply(self, event: tuple, step: int) -> None:
        if not self.hold23:
            return super().apply(event, step)
        kind = event[0]
        if kind == "reclass_back":
            event = self._back_event(event)
            if event is None:
                self._now_kind, self.ticks = kind, self.ticks + 1
                self.skipped += 1
                self.tried[kind] = self.tried.get(kind, 0) + 1
                self.refused[kind] = self.refused.get(kind, 0) + 1
                return
        conn = self._conn()
        try:
            before, tasks_before = self._messages23(conn), {c: {t["id"] for t in self._task_rows(conn, c)} for c in
                                                           {v[0] for v in self._messages23(conn).values()}}
            cases_before = {int(c["id"]): str(c["ref"]) for c in self._cases(conn)}
        finally:
            conn.close()
        super().apply(event, step)
        conn = self._conn()
        try:
            after = self._messages23(conn)
            for mid, (case_id, was, handled, review) in before.items():
                if mid in after and handled and not review and after[mid][1] != was:
                    self._correct(conn, case_id, cases_before.get(case_id, ""), mid, was, after[mid][1],
                                  tasks_before.get(case_id, set()), step)
            if kind in HUMAN_MAKES:
                for ref in self.held:
                    cid = conn.execute("SELECT id FROM cases WHERE ref = ?", (ref,)).fetchone()[0]
                    base = self._baseline23(conn, cid)
                    self.held[ref]["own"] |= base["requests"] - self.held[ref]["requests"]  # H6: the person's own letters
                    self.held[ref]["requests"] |= base["requests"]
                    self.held[ref]["packs"] |= base["packs"]
                    self.held[ref]["deadlines"].update({k: v for k, v in base["deadlines"].items()
                                                        if k not in self.held[ref]["deadlines"]})
        finally:
            conn.close()

    def _back_event(self, event: tuple):
        """``("reclass_back", pick)``: the class the newest corrected message had before its last correction."""
        conn = self._conn()
        try:
            case = self._case_at(conn, event[1])
            if case is None:
                return None
            for mid in sorted((i for i, log in self.class_log.items() if len(log) > 1), reverse=True):
                row = conn.execute("SELECT case_id, classification FROM messages WHERE id = ?", (mid,)).fetchone()
                if row and int(row[0]) == int(case["id"]):
                    return ("reclassify", event[1], self.class_log[mid][-2], str(row[1]))
        finally:
            conn.close()
        return None

    def _correct(self, conn, case_id: int, ref: str, mid: int, was: str, now: str, tasks_before: set, step: int) -> None:
        """A handled message changed class: the case is held (H1 at once, H3), and the hold stays."""
        self.class_log.setdefault(mid, [was]).append(now)
        first = ref not in self.held
        if first:
            self.held[ref] = dict(self._baseline23(conn, case_id), tasks=set(), msg=mid, own=set(),
                                  last_msg=int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]))
        else:  # the person's own letters and the rows they made are not what the hold forbids
            pass
        self.held[ref]["msg"] = mid
        self.corrections[ref] = self.corrections.get(ref, 0) + 1
        self.paths23.add("class_corrected")
        if self.corrections[ref] > 1:
            self.paths23.add("class_corrected_twice")
        if now in self.class_log[mid][:-1]:
            self.paths23.add("class_away_and_back")
        problems = [("H1", line) for line in check_h1(self.held[ref]["requests"], self._letters23(conn, case_id), True,
                                                       UNSENT)]
        tasks_now = self._task_rows(conn, case_id)
        found, ids = check_h3(tasks_before, tasks_now, self.held[ref]["tasks"], now, self.table23)
        self.held[ref]["tasks"] = ids
        problems += [("H3", line) for line in found]
        if self.hold24:  # H7: the note says only what is true (the hold task is the open one of the case's hold ids)
            note = next((t["note"] for t in tasks_now if t["id"] in ids and t["status"] == "open"), "")
            states = {str(r["ref"]): str(r["state"]) for r in conn.execute("SELECT ref, state FROM requests WHERE case_id = ?",
                                                                            (case_id,))}
            problems += [("H7", line) for line in check_h7(str(note), self._facts24(conn, case_id), states)]
            if self.hold26:  # H12: what the note says the engine did or left is what it did (round 26, P2)
                problems += [("H12", line) for line in check_h12(str(note), self._facts26(conn, case_id))]
        if problems:
            only = self._only_set  # a sequence judged by one rule is stopped by that rule, whatever else the correction broke
            rule = next((r for r, _line in problems if not only or r in only), problems[0][0])
            raise m.Violation(rule, step, f"case {ref} corrected {was} -> {now}: " + "; ".join(
                f"{r}: {line}" for r, line in problems))

    def _check_hold(self, conn, step: int) -> None:
        held_cases = {}
        for case in self._cases(conn):
            ref = str(case["ref"])
            flag = product_hold_flag(conn, int(case["id"]))
            bad = check_h5(ref in self.held, flag)
            if bad:
                raise m.Violation("H5", step, f"case {ref}: {bad[0]}")
            if ref in self.held:
                held_cases[ref] = (case, flag)
        for ref, (case, flag) in held_cases.items():
            cid, hold = int(case["id"]), self.held[ref]
            hits = []
            deadlines = self._deadlines23(conn, cid)
            implied = self._implied26(conn, cid, hold, deadlines)  # F5 and D3: only a move tied to the reply that paused the row
            for rule, found in (
                    ("H1", check_h1(hold["requests"], self._letters23(conn, cid), False, UNSENT)
                     + check_h1_packs(hold["packs"], self._packs23(conn, cid))),
                    ("H2", check_h2(hold["deadlines"], deadlines, implied))):
                if found:
                    hits.append((rule, f"case {ref} is held: " + "; ".join(found)))
            open_hold = [t for t in self._task_rows(conn, cid) if t["id"] in hold["tasks"] and t["status"] == "open"]
            if len(open_hold) > 1:
                hits.append(("H3", f"case {ref}: {len(open_hold)} open hold tasks (want one)"))
            found = check_h4(True, len(open_hold), flag)
            if found:
                hits.append(("H4", f"case {ref}: {found[0]}"))
            if self.hold24:
                hits += [(rule, f"case {ref} is held: {line}") for rule, line in self._hits24(conn, case, hold)]
            if hits:
                raise self._violation(hits, step)

    def check_state(self, step: int) -> None:
        if self.hold23:
            conn = self._conn()
            try:
                self._check_hold(conn, step)
            finally:
                conn.close()
        super().check_state(step)
        if self.check27 and step == self.last and self.stop_pending is None:  # R32 (F4): W1 and D2 read a drained home, as I11
            conn = self._conn()
            try:
                self._check27(conn, step)
            finally:
                conn.close()

    def _check27(self, conn, step: int) -> None:
        """W1 and D2 (round 27), read once, at the last step (the drain included)."""
        windows, chains, today = [], [], self.day
        for case in self._cases(conn):
            cid = int(case["id"])
            if m.is_closed(str(case["stage"])) or case["paused_at"] is not None or case["held_at"] is not None:
                continue
            for w in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND kind = 'reminder_window'", (cid,)):
                due = m._local_day(w["due_date"])
                if due is not None:
                    windows.append({"case": str(case["ref"]), "due": due, "status": str(w["status"]), "paused": w["paused_from"] is not None})
            chains += self._chains27(conn, case)
        for rule, found in (("W1", check_w1(windows, today)), ("D2", check_d2(chains))):
            if found:
                raise m.Violation(rule, step, "; ".join(found))

    @staticmethod
    def _chains27(conn, case) -> list:
        """The own chains of one case for D2: the erasure letter, a letter by hand and a withdraw_consent letter end the walk of
        ``parent_ref`` (each is its own request, as in v0.3.1 and as the model's I26 reads it).  Per chain: the newest live response
        date of its sent letters, whether every row of that date is missed, and whether a reminder of the chain went out on or after it."""
        rows = conn.execute("SELECT * FROM requests WHERE case_id = ?", (int(case["id"]),)).fetchall()
        own = {str(r["ref"]) for r in rows if r["kind"] in OWN_CHAIN27}
        parents = {str(r["ref"]): ("" if str(r["ref"]) in own else str(r["parent_ref"] or "")) for r in rows}
        by_root: dict = {}
        for req in rows:
            by_root.setdefault(m.chain_root(parents, str(req["ref"])), []).append(req)
        out = []
        for root, members in sorted(by_root.items()):
            ids = [int(r["id"]) for r in members if r["kind"] in DATED27 and r["sent_at"]]
            if not ids:
                continue
            dated = [(m._local_day(d["due_date"]), str(d["status"])) for d in conn.execute(
                "SELECT due_date, status FROM deadlines WHERE kind IN ('statutory_response', 'extended_response') "
                f"AND status != 'cancelled' AND request_id IN ({', '.join('?' for _ in ids)})", ids)]
            dated = [(d, s) for d, s in dated if d is not None]
            if not dated:
                continue
            newest = max(d for d, _s in dated)
            sent = [m._local_day(r["sent_at"]) for r in members if r["kind"] == "reminder" and r["sent_at"]]
            out.append({"case": str(case["ref"]), "chain": root, "date": newest,
                        "missed": all(s == "missed" for d, s in dated if d == newest),
                        "reminded": any(day is not None and day >= newest for day in sent)})
        return out

    def _excused(self, conn) -> set:
        out = super()._excused(conn)
        if getattr(self, "hold23", False):
            for ref, hold in self.held.items():
                case = conn.execute("SELECT id FROM cases WHERE ref = ?", (ref,)).fetchone()
                if case is None:
                    continue
                opened = conn.execute("SELECT COUNT(*) FROM human_tasks WHERE case_id = ? AND status = 'open' AND id IN (%s)"
                                      % ", ".join(str(i) for i in sorted(hold["tasks"]) or [0]), (case[0],)).fetchone()[0]
                if opened or product_hold_flag(conn, int(case[0])):
                    out.add(ref)
        return out

    def _paths(self, conn) -> set:
        return super()._paths(conn) | getattr(self, "paths23", set())


class HeldRunner23(Runner23):
    """A ``Runner23`` that asks for the hold rules on every sequence: the old round 20 to 22 tests run their corrections
    through it, so a corrected case is judged by the hold and an uncorrected one by its twin (FIX141)."""

    def _enter(self, seq: dict, every: int = 1):
        super()._enter(dict(seq, hold=True), every)


def with_runner23(work, runner_class=None):
    """``m.with_runner`` with a ``Runner23`` (or *runner_class*)."""
    saved = {k: m.os.environ.get(k) for k in m._ENV_KEYS}
    original_pairs = drafting._template_pairs
    drafting._template_pairs = m._cached_template_pairs()
    original_connect, db.connect = m._unsynced_connect()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, m.FakeSMTP() as server:
            return work((runner_class or Runner23)(m.build_template(Path(tmp), server.port), server, Path(tmp)))
    finally:
        drafting._template_pairs = original_pairs
        db.connect = original_connect
        for key, value in saved.items():
            if value is None:
                m.os.environ.pop(key, None)
            else:
                m.os.environ[key] = value


# ---------------------------------------------------------------------------
# Judging, the generator, the sweep
# ---------------------------------------------------------------------------

def play_held(slugs, events, probe=None, draft=False, only=None, **flags):
    """``m.play`` through a ``HeldRunner23``: the violation of one sequence (or None), the case hold judged."""
    seq = {"seed": "play", "brokers": list(slugs), "events": list(events), "draft": draft, "round14": True, "round15": True,
           "round16": True, "round17": True, "round18": True, "round19": True, "round20": False, "same_second": False,
           "only": only}
    seq.update(flags)
    return with_runner23(lambda runner: runner.execute(seq, 1, probe), HeldRunner23)


def judge_seed23(runner, item: dict) -> dict:
    """Run a fixed seed or hold sequence: ``{name, invariant, seed, flip, step, got, fires, detail}``.  It fires when the
    sequence ends in a violation of ITS invariant (the one the 8c759de long run shrank it to)."""
    found = runner.execute_with_twin(seed_sequence(item), 1)
    got = None if found is None else found.invariant
    return {"name": item["name"], "invariant": item["invariant"], "seed": item.get("seed"), "flip": item.get("flip", ""),
            "step": None if found is None else found.step, "got": got, "fires": got == item["invariant"],
            "detail": "" if found is None else found.detail}


#: the classes an arriving reply is classified as itself (the generator can correct them), and the classes a person sets
CORRECTABLE = {"data_provided": "data_provided", "no_data": "no_data", "id_request": "id_request", "use_form": "use_form",
               "more_info": "more_info_request", "other": "auto_reply", "moved": "moved"}  # arrival class -> stored class
TARGETS = frozenset({"acknowledged", "data_provided", "erasure_confirmed", "extension", "id_request", "no_data", "refused",
                     "more_info_request", "auto_reply"})


def generate23(seed: int, max_steps: int = m.DEFAULT_MAX_STEPS) -> dict:
    """The round-19 generator's sequence for *seed* with class corrections spliced in (the base stream is untouched, so every
    existing seed reads as before): after a run that follows a linked reply, with probability one half, the person
    corrects that reply's class, time runs forward and a run follows; then, with probability one half, the same reply is
    corrected again (away and back with probability one half, else to a third class), with time and a run after each."""
    base = m.generate(seed, max_steps, True, True, True, True, True)
    rng = random.Random(f"round23-{seed}")
    events, out, last = list(base["events"]), [], None
    for event in events:
        out.append(event)
        if event[0] == "reply" and len(event) > 3 and event[3] == "linked" and event[2] in CORRECTABLE:
            last = event
        elif event[0] == "run_real" and last is not None:
            pick, cls = last[1], CORRECTABLE[last[2]]
            last = None
            if rng.random() < 0.5:
                to = rng.choice(sorted(TARGETS - {cls}))
                out += [("reclassify", pick, to, cls), ("time", rng.choice((3, 20, FORWARD23))), ("run_real",)]
                if rng.random() < 0.5:
                    if rng.random() < 0.5:
                        out += [("reclass_back", pick)]
                    else:
                        out += [("reclassify", pick, rng.choice(sorted(TARGETS - {to})), to)]
                    out += [("time", rng.choice((3, 20, FORWARD23))), ("run_real",)]
    return dict(base, events=out, hold=True, round23_paths=True)


def paths23_reach(sequences) -> dict:
    """How many of *sequences* (a list of ``generate23`` results) contain a correction, two, and an away-and-back: counted on
    the events alone (the runner reads the same keys from what applied), so a cheap test can see the generator reach them."""
    counts = {key: 0 for key in KEY_PATHS23}
    for seq in sequences:
        n = sum(1 for e in seq["events"] if e[0] == "reclassify" or e[0] == "reclass_back")
        counts["class_corrected"] += n >= 1
        counts["class_corrected_twice"] += n >= 2
        counts["class_away_and_back"] += any(e[0] == "reclass_back" for e in seq["events"])
    return counts


def round23_cells(classes, kinds, max_changes: int = m.ROUND22_MAX_CHANGES):
    """The sweep cells of ``m.round22_cells`` (change once, change twice, away and back, from every class), with time run
    forward after EACH change (``FORWARD23`` days and a run), and the on-arrival twin forward the same way."""
    forward = [("time", FORWARD23), ("run_real",)]
    for cell in m.round22_cells(classes, kinds, max_changes):
        head = m._cell_head22(cell["kind"], cell["cls"], cell["timing"])
        change, now = [], cell["cls"]
        for index, to in enumerate(cell["chain"]):
            change += [("review", 0, to)] if index == 0 and cell["ways"] == "review_task" else [("reclassify", 0, to, now)]
            change += forward
            now = to
        twin = m._cell_head22(cell["kind"], cell["chain"][-1], cell["timing"]) + forward * len(cell["chain"])
        yield dict(cell, events=head + change, twin_events=twin)


def judge_cell23(runner, cell: dict) -> dict:
    """A held cell (the model saw a handled message change class) is judged by the hold rules and the invariants of
    ``m.ROUND21_INVARIANTS``; an unheld cell by its on-arrival twin (``ROUND22_SWEEP_KEYS``), never masked by an open task.  A
    cell none of whose changes applied is vacuous and does not fire."""
    only = tuple(m.ROUND21_INVARIANTS) + HOLD_INVARIANTS
    seen: dict = {}

    def keep(into):
        def probe(r, step, event):
            if step == len(r.events) - 1:
                conn = r._conn()
                try:
                    into["sig"] = m.signature22(conn)
                finally:
                    conn.close()
        return probe
    seq = dict(m._round19_seq(dict(cell, invariant=only)), hold=True)
    found = runner.execute(seq, 1, keep(seen))
    held, refused = bool(runner.held), runner.refused.get("reclassify", 0) + runner.refused.get("review", 0)
    parts = [] if found is None else [f"{found.invariant}: {found.detail}"]
    diffs: list = []
    if not held and not refused and not parts:
        other: dict = {}
        runner.execute(dict(m._round19_seq(dict(cell, invariant=only), cell["twin_events"]), hold=True), 1, keep(other))
        if seen.get("sig") and other.get("sig"):
            diffs = m.diff22(seen["sig"], other["sig"], m.ROUND22_SWEEP_KEYS)
            parts += [f"end state differs from the twin: {line}" for line in diffs]
    return {"name": cell["name"], "invariant": only, "step": None if found is None else found.step, "fires": bool(parts),
            "detail": "; ".join(parts), "held": held, "vacuous": bool(refused) and not held and not parts}


def sweep23(cells, progress=None) -> list[dict]:
    def work(runner):
        bad = []
        for done, cell in enumerate(cells, 1):
            verdict = judge_cell23(runner, cell)
            if verdict["fires"]:
                bad.append(verdict)
            if progress and done % 50 == 0:
                progress(f"round 23 sweep: {done} cells, {len(bad)} fire")
        return bad
    return with_runner23(work)


def run23(first: int, count: int, max_steps: int = 12, hold24: bool = False) -> dict:
    """The round-23 random tier: *count* ``generate23`` sequences from seed *first*, judged with the hold rules.  Returns
    ``{sequences, violations: [{seed, invariant, step, detail, events}], reached: {key: n}, hold_fired}``.  With *hold24* (round
    25, N3) every sequence is also judged by H6 to H10, as the round-24 review's ``rt24.py`` did; ``hold_fired`` then names them."""
    fired_rules = HOLD_INVARIANTS + (HOLD24_INVARIANTS if hold24 else ())

    def work(runner):
        violations, reached = [], {key: 0 for key in KEY_PATHS23}
        for seed in range(first, first + count):
            seq = generate23(seed, max_steps)
            if hold24:
                seq = dict(seq, hold24=True)
            found = runner.execute_with_twin(seq, 1)
            for key in runner.paths23:
                reached[key] += 1
            if found is not None:
                violations.append({"seed": seed, "invariant": found.invariant, "step": found.step, "detail": found.detail,
                                   "events": [list(e) for e in seq["events"]]})
        return {"sequences": count, "violations": violations, "reached": reached,
                "hold_fired": sorted({v["invariant"] for v in violations} & set(fired_rules))}
    return with_runner23(work)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Round 23 of the model: fixed seeds, hold rules, class-twice sweep.")
    parser.add_argument("--seeds", type=int, default=0, help="run this many generate23 sequences")
    parser.add_argument("--base-seed", type=int, default=23001)
    parser.add_argument("--sweep23", type=int, metavar="STRIDE", default=0, help="judge every STRIDE-th sweep cell")
    parser.add_argument("--fixed", action="store_true", help="judge the fixed seeds and the hold sequences")
    args = parser.parse_args(argv)
    bad = 0
    if args.fixed:
        def work(runner):
            return [judge_seed23(runner, item) for item in ROUND23_SEEDS + ROUND23_HOLD + ROUND24_ALL] \
                + [judge_item25(runner, item) for item in ROUND25_ALL]
        for verdict in with_runner23(work):
            print(f"  {verdict['name']}: {'fires' if verdict['fires'] else 'does NOT fire'} ({verdict['got']}, step "
                  f"{verdict['step']}) {verdict['flip']}")
    if args.seeds:
        summary = run23(args.base_seed, args.seeds)
        print(f"round 23 random tier: {summary['sequences']} sequences, reach {summary['reached']}")
        for v in summary["violations"]:
            print(f"- {v['invariant']} seed {v['seed']} step {v['step']}: {v['detail'][:200]}")
        print("violations: " + (", ".join(sorted({v['invariant'] for v in summary['violations']})) or "none"))
        bad += len(summary["violations"])
    if args.sweep23 > 0:
        cells = (c for i, c in enumerate(round23_cells(classify.CLASSES, m.round19_kinds())) if i % args.sweep23 == 0)
        fired = sweep23(cells, lambda line: print(line, flush=True))
        print(f"round 23 sweep: every {args.sweep23}th cell, {len(fired)} fire")
        for verdict in fired:
            print(f"  {verdict['name']}: {verdict['detail'][:300]}")
        bad += len(fired)
    return 1 if bad else 0


def _hold(name: str, invariant: str, brokers: list, events: list) -> dict:
    return {"name": name, "invariant": invariant, "brokers": brokers, "events": events, "hold": True, "only": HOLD_INVARIANTS,
            "flip": FLIP_HOLD}


#: the hold sequences: each fires on 8c759de (its violation is of its invariant, and only the hold rules judge it) and is
#: flipped by FIX141.  The classes are the ones the sweep's heads use (arrival class, then the class stored on the message).
ROUND23_HOLD = [
    _hold("hold: a reply corrected to extension is derived into a new reminder row", "H1", ["pt-people"],
          [_RR, ["time", 6], ["reply", 0, "other", "linked"], _RR, ["reclassify", 0, "extension", "auto_reply"], ["time", 45], _RR]),
    _hold("hold: a moved reply corrected to acknowledged still gets a reminder", "H1", ["pt-people"],
          [_RR, ["time", 6], ["reply", 0, "moved", "linked"], _RR, ["reclassify", 0, "acknowledged", "moved"], ["time", 45], _RR]),
    _hold("hold: a data reply corrected to acknowledged, time run forward twice, still gets a reminder", "H1", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "data_provided", "linked"], _RR, ["reclassify", 0, "acknowledged", "data_provided"],
           ["time", 45], _RR, ["time", 45], _RR]),
    _hold("hold: an id_request corrected away and back (two corrections, time forward after each)", "H1", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "id_request", "linked"], _RR, ["reclassify", 0, "acknowledged", "id_request"],
           ["time", 45], _RR, ["reclassify", 0, "id_request", "acknowledged"], ["time", 45], _RR]),
    _hold("hold: a second correction of the same reply (stale note, new letters)", "H1", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "data_provided", "linked"], _RR, ["reclassify", 0, "extension", "data_provided"],
           ["time", 45], _RR, ["reclassify", 0, "refused", "extension"], ["time", 45], _RR]),
    _hold("hold: the task's own closing command sets the class back (more_info corrected to acknowledged)", "H3", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "more_info", "linked"], _RR, ["reclassify", 0, "acknowledged", "more_info_request"],
           ["time", 45], _RR]),
    _hold("hold: a correction of a second reply of the case opens a second task", "H3", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "data_provided", "linked"], _RR, ["reply", 0, "no_data", "linked"], _RR,
           ["reclassify", 0, "extension", "data_provided"], _RR, ["reclassify", 0, "acknowledged", "no_data"], _RR]),
    _hold("hold: the task is closed and the case is silent (closing does not hold the case)", "H4", ["pt-people"],
          [_RR, ["time", 3], ["reply", 0, "other", "linked"], _RR, ["reclassify", 0, "acknowledged", "auto_reply"], _RR,
           ["review", 0, "acknowledged"], ["time", 60], _RR]),
]

# ---------------------------------------------------------------------------
# Round 24 (FIX146, model first): the fixed seeds of b337afc, the review's repros, the rules H6 to H10
# ---------------------------------------------------------------------------

#: the three seeds of the long run at b337afc that are asserted (shrunk sequences, replayed on b337afc): I16 21393 fires at
#: the hold of FIX141 (first bad eb63f4f), I26 22845 and I28 22705 are old (also in v0.3.1).  The sequence of I26 22845 is the
#: one the long run shrinks to NOW (two time steps before the reply); the one of ``ROUND23_SEEDS`` stays and is clean.
ROUND24_SEEDS = [
    _item("I16 21393", "I16", 21393, ["pt-people"], [_RR, ["reply", 1, "extension", "linked"], ["reply", 2, "data_provided", "linked"], ["mailbox_down", 0], _RR, ["review", 0, "unknown"], _RR, ["review", 0, "erasure_confirmed"]], FLIP_HELD24),
    _item("I26 22845", "I26", 22845, ["pt-people"], [_RR, ["time", 34], _RR, ["time", 15], _RR, ["time", 2], ["reply", 1, "moved", "linked"], _RR], FLIP_OLD24),
    _item("I28 22705", "I28", 22705, ["pt-people"], [_RR, ["time", 34], ["mailbox_down", 0], _RR, ["cancel_pending", 1], ["hard_bounce", 2]], FLIP_OLD24),
]

#: the three seeds of the I5 fault of FIX142 (a use_form reply, form_done, a data reply): clean since FIX145, kept as fixed
#: regression seeds (brokers and ``draft`` as the generator made them)
ROUND24_CLEAN = [
    _item("I5 20028", "I5", 20028, ["pt-people"], [_RR, ["time", 34], _RR, ["reply", 0, "data_provided", "linked"], ["reply", 1, "use_form", "linked"], _RR, ["form_done", "submitted"]], ""),
    _item("I5 22276", "I5", 22276, ["pt-people"], [_RR, ["time", 34], ["reply", 0, "use_form", "linked"], _RR, ["form_done", "submitted"], ["reply", 0, "data_provided", "linked"], _RR], ""),
    _item("I5 22358", "I5", 22358, ["pt-people", "uk-search"], [_RR, ["time", 34], ["reply", 0, "use_form", "linked"], _RR, ["form_done", "submitted"], ["reply", 0, "data_provided", "ref"], _RR], ""),
]

_FWD24 = [["time", 20], _RR, ["time", 10], _RR, ["time", 15], _RR, ["time", 20], _RR, ["time", 30], _RR]


def _hold24(name: str, invariant: str, events: list, flip: str, brokers=("pt-people",)) -> dict:
    """A round-24 sequence: the hold rules of round 23 and round 24, judged by *invariant* alone (a violation of another rule
    is ignored, so each sequence fires its own rule even when it breaks two)."""
    return {"name": name, "invariant": invariant, "brokers": list(brokers), "events": events, "hold": True, "hold24": True,
            "only": (invariant,), "flip": flip}


#: the review's repros (``rvopus23/r23.py``; ``("fix_action",)`` is what a real crash leaves behind the send_unknown letter).
#: Each fires on b337afc and is flipped by the fix named in its tag.
_UNKNOWN_NOT_SENT = [_RR, ["reply", 0, "data_provided", "linked"], _RR, ["interrupt", 0, "erasure_objection"], ["fix_action"],
                     ["reclassify", 0, "acknowledged", "data_provided"], ["unknown_confirm", 0, "not_sent"], _RR, ["time", 10], _RR]
_DATA_ACK_UNSENT = [_RR, ["mailbox_down", 0], ["reply", 0, "data_provided", "linked"], _RR,
                    ["reclassify", 0, "acknowledged", "data_provided"], _RR] + _FWD24
_ID_ACK_UNSENT = [_RR, ["mailbox_down", 0], ["reply", 0, "id_request", "linked"], _RR,
                  ["reclassify", 0, "acknowledged", "id_request"], _RR] + _FWD24
_NODATA_ACK_RESCAN = [_RR, ["time", 6], ["reply", 0, "no_data", "linked"], _RR, ["reclassify", 0, "acknowledged", "no_data"], _RR,
                      ["time", 200], _RR, ["time", 200], _RR]
ROUND24_HOLD = [
    _hold24("F3: a letter in send_unknown at the correction, answered not_sent, is re-drafted and sent", "H6", _UNKNOWN_NOT_SENT, FLIP_HELD24),
    _hold24("F1: a data reply's unsent erasure letter is cancelled, and the note says it stays", "H7", _DATA_ACK_UNSENT, FLIP_HELD24),
    _hold24("F1: an id_request's unsent id_wall letter is cancelled, and the note says it stays", "H7", _ID_ACK_UNSENT, FLIP_HELD24),
    _hold24("F1: the id pause can never restart (no id_wall letter, no more_info task)", "H8", _ID_ACK_UNSENT, FLIP_HELD24),
    _hold24("F1: the stage stays erasure_queued with no erasure letter behind it", "H9", _DATA_ACK_UNSENT, FLIP_HELD24),
    _hold24("F4: a held closed case's re-scan row stays open past its date", "H10", _NODATA_ACK_RESCAN, FLIP_RESCAN24),
]

#: controls: the same sequences with no correction (an unheld case, as v0.3.1) end clean, now and after every fix: an unheld
#: case's re-scan opens round 2 and a letter re-drafted by ``not_sent`` is sent, so H6 and H10 are not "never"
ROUND24_CONTROLS = [
    _hold24("control: the unheld twin of F4 opens its re-scan", "H10", [_RR, ["time", 6], ["reply", 0, "no_data", "linked"], _RR, _RR,
                                                                         ["time", 200], _RR, ["time", 200], _RR], ""),
    _hold24("control: the unheld twin of F3 sends the re-drafted letter", "H6", [_RR, ["reply", 0, "data_provided", "linked"], _RR,
                                                                                 ["interrupt", 0, "erasure_objection"], ["fix_action"],
                                                                                 ["unknown_confirm", 0, "not_sent"], _RR, ["time", 10], _RR], ""),
]

#: F5 (owner ruling 2026-12-19): the review's ``held_then_more_info``.  A reply is corrected to acknowledged (the case is held),
#: its hold task is closed, then a NEW more_info reply pauses the response date and the person answers its task: the record
#: date moves, as in v0.3.1 and as on the unheld twin (the statutory date does not move).  H2 accepts exactly that move (later,
#: after a new more_info reply) and nothing else; it is judged apart from ``ROUND24_ALL`` (the counts of the fixed tier stay)
ROUND24_F5 = [
    _hold24("F5: a new more_info reply on a held case moves its record date", "H2",
            [_RR, ["time", 6], ["reply", 0, "other", "linked"], _RR, ["reclassify", 0, "acknowledged", "auto_reply"], _RR,
             ["review", 0, "acknowledged"], ["reply", 0, "more_info", "linked"], _RR, ["time", 10],
             ["more_info_done", 0, "answered_by_human"], _RR], ""),
]

#: every fixed item of round 24, in the order the test tier judges them (chunked by ``FIXED24_CHUNK`` of the test module)
ROUND24_ALL = ROUND24_SEEDS + ROUND24_CLEAN + ROUND24_HOLD + ROUND24_CONTROLS

# ---------------------------------------------------------------------------
# Round 25 (FIX151, model first): the review's N4, N1, N2 and N3, and H2 strict (N5)
# ---------------------------------------------------------------------------

#: the fix that flips each item: N4 (a held case's new id_request leaves its date paused for good), N1 (the erasure letter's own
#: reminder and silence_erasure pack depend on when the program ran), N2 and N3 (the hold note and the stage after a held case's
#: ``not_sent``; the note of a second correction)
FLIP_N4, FLIP_N1, FLIP_N23 = "FLIP-IN-FIX152", "FLIP-IN-FIX153", "FLIP-IN-FIX154"
HOLD25_INVARIANTS = ("H11",)

_EXT25 = [_RR, ["time", 6], ["reply", 0, "extension", "linked"], _RR, ["review", 0, "extension"], _RR]
_LONG25 = [["time", 60], _RR, ["time", 60], _RR, ["time", 60], _RR]
#: N4 (``rvopus24/r24.py``): a held case (an extension corrected to acknowledged) gets a NEW id_request reply; held_then_id_closed
#: closes the hold task first, id_twin is the unheld twin
_HELD_THEN_ID = _EXT25 + [["reclassify", 0, "acknowledged", "extension"], _RR, ["reply", 0, "id_request", "linked"], _RR] + _FWD24
_HELD_THEN_ID_CLOSED = _EXT25 + [["reclassify", 0, "acknowledged", "extension"], _RR, ["review", 0, "acknowledged"],
                                 ["reply", 0, "id_request", "linked"], _RR] + _FWD24
_ID_TWIN = _EXT25 + [["reply", 0, "id_request", "linked"], _RR] + _FWD24
#: N2: the erasure letter of a data reply failed (mailbox down), the model's send_unknown makes it send_unknown, the reply is
#: corrected (the case is held) and the person answers not_sent
_SU_NOT_SENT = [_RR, ["mailbox_down", 0], ["reply", 0, "data_provided", "linked"], _RR, ["send_unknown", 0],
                ["reclassify", 0, "acknowledged", "data_provided"], ["unknown_confirm", 0, "not_sent"], _RR] + _FWD24
_SU_NOT_SENT_TWIN = [_RR, ["mailbox_down", 0], ["reply", 0, "data_provided", "linked"], _RR, ["send_unknown", 0],
                     ["unknown_confirm", 0, "not_sent"], _RR] + _FWD24
#: N1: the access letter, a late-reviewed extension, the erasure letter out on its own date, then the review moves the access
#: date; one run after 90 days (gap) or one run every day (daily)
_ERASURE_HEAD25 = [_RR, ["time", 2], ["reply", 0, "extension", "domain"], _RR, ["time", 32], _RR, ["time", 15], _RR,
                   ["review", 0, "extension"], _RR]
_EXT_ERASURE_GAP2 = _ERASURE_HEAD25 + [["time", 90], _RR, ["time", 30], _RR] + _FWD24 + _LONG25
_EXT_ERASURE_DAILY = _ERASURE_HEAD25 + [["time", 1], _RR] * 55 + _FWD24


def _hold25(name: str, invariant: str, events: list, flip: str, brokers=("pt-people",), hold25: bool = False) -> dict:
    return dict(_hold24(name, invariant, events, flip, brokers), **({"hold25": True} if hold25 else {}))


def _seed25(name: str, invariant: str, seed: int, brokers: list, events: list, flip: str) -> dict:
    """A generate23 seed with hold24 forced on (the review's ``rp24.py``), as literal brokers and events."""
    return dict(_item(name, invariant, seed, brokers, events, flip), hold=True, hold24=True, only=(invariant,))


def _n1(name: str, events: list, flip: str, twin_events=None) -> dict:
    return {"name": name, "invariant": "N1", "brokers": ["pt-people"], "events": events, "twin_events": twin_events, "flip": flip}


#: N4, N2, N3 and N1: each fires on a6cf676 and is flipped by the fix named in its tag
ROUND25_N4 = [
    _hold25("N4: a new id_request on a held case pauses its date and nothing can restart it", "H8", _HELD_THEN_ID, FLIP_N4),
    _hold25("N4: the same with the hold task already closed (no open task at all)", "H8", _HELD_THEN_ID_CLOSED, FLIP_N4),
]
ROUND25_N2 = [
    _hold25("N2: not_sent on a held case leaves the stage erasure_queued with no letter", "H9", _SU_NOT_SENT, FLIP_N23),
    _hold25("N2: not_sent on a held case and the note still says the erasure letter stays", "H11", _SU_NOT_SENT, FLIP_N23, hold25=True),
    _hold25("N2: the same with the letter the correction found in send_unknown (F3 shape)", "H11", _UNKNOWN_NOT_SENT, FLIP_N23,
            hold25=True),
]
ROUND25_N3 = [
    _seed25("N3 60076", "H7", 60076, ["uk-search"], [_RR, ["time", 34], ["mailbox_down", 0], _RR, ["reply", 0, "data_provided", "linked"], _RR, ["reclassify", 0, "no_data", "data_provided"], ["time", 20], _RR, ["reclass_back", 0], ["time", 3], _RR, ["scope", 0, 0], _RR, ["resume", 0], ["reply", 0, "more_info", "linked"], _RR, ["more_info_done", 1, "declined"]], FLIP_N23),
    _seed25("N3 60235", "H7", 60235, ["pt-people"], [_RR, ["reply", 0, "moved", "linked"], _RR, ["reclassify", 0, "extension", "moved"], ["time", 3], _RR, ["reclassify", 0, "acknowledged", "extension"], ["time", 3], _RR, ["interrupt", 0, "readdress"], ["unknown_confirm", 1, "was_sent"], ["time", 1], _RR, ["more_info_done", 0, "answered_by_human"]], FLIP_N23),
]
ROUND25_N1 = [_n1("N1: the erasure letter's own date gets no reminder and no pack after a gap in runs", _EXT_ERASURE_GAP2, FLIP_N1,
                  _EXT_ERASURE_DAILY)]
#: controls: clean now and after every fix (the unheld twins, and one run a day, which already reminds and builds the pack)
ROUND25_CONTROLS = [
    _hold25("control: the unheld id_request on an extended date restarts its pause", "H8", _ID_TWIN, ""),
    _hold25("control: the unheld twin of N2 re-drafts the letter, the stage is true", "H9", _SU_NOT_SENT_TWIN, ""),
    _n1("control: one run a day reminds the erasure letter and builds its pack", _EXT_ERASURE_DAILY, ""),
]
ROUND25_ALL = ROUND25_N4 + ROUND25_N2 + ROUND25_N3 + ROUND25_N1 + ROUND25_CONTROLS


def check_n1(state: dict) -> list[str]:
    """N1.  *state* is ``{erasure_sent, erasure_reminders, erasure_packs}`` of a run at its end (the case's SENT erasure letters, the
    reminders whose parent is one of them, the ``silence_erasure`` packs): an erasure letter that went out and then met silence has
    its own reminder and its own pack, as in v0.3.1, whatever the days between the runs (I26 stays fixed: one reminder per date)."""
    out = []
    if state.get("erasure_sent") and not state.get("erasure_reminders"):
        out.append("the erasure letter's own date got no reminder")
    if state.get("erasure_sent") and not state.get("erasure_packs"):
        out.append("the erasure letter's silence got no silence_erasure pack")
    return out


def _erasure_state25(conn) -> dict:
    sent = [str(r[0]) for r in conn.execute("SELECT ref FROM requests WHERE kind = 'erasure_objection' AND state = 'sent'")]
    reminders = sum(conn.execute("SELECT COUNT(*) FROM requests WHERE kind = 'reminder' AND parent_ref = ?", (ref,)).fetchone()[0]
                    for ref in sent)
    packs = conn.execute("SELECT COUNT(*) FROM complaints WHERE reason = 'silence_erasure'").fetchone()[0]
    return {"erasure_sent": len(sent), "erasure_reminders": int(reminders), "erasure_packs": int(packs)}


def _end_state25(runner, brokers: list, events: list) -> dict:
    """The erasure state at the last step (the drain included) of a plain sequence: every other rule is ignored (``only``)."""
    seen: dict = {}

    def probe(r, step, _event):
        if step == len(r.events) - 1:
            conn = r._conn()
            try:
                seen.update(_erasure_state25(conn))
            finally:
                conn.close()
    seq = {"seed": "play", "brokers": list(brokers), "events": [tuple(e) for e in events], "draft": False, "round14": False,
           "round15": False, "round16": False, "round17": False, "round18": False, "round19": False, "round20": False,
           "same_second": False, "only": ("N1",)}
    runner.execute(seq, 1, probe)
    return seen


def judge_n1(runner, item: dict) -> dict:
    """N1 (a differential rule): the end state of *item*'s events must hold the erasure reminder and pack (``check_n1``), and must be
    the end state of the same sequence with a run every day (``twin_events``), whatever the run spacing."""
    mine = _end_state25(runner, item["brokers"], item["events"])
    parts = check_n1(mine)
    if item.get("twin_events"):
        theirs = _end_state25(runner, item["brokers"], item["twin_events"])
        if (mine.get("erasure_reminders"), mine.get("erasure_packs")) != (theirs.get("erasure_reminders"), theirs.get("erasure_packs")):
            parts.append(f"the outcome depends on the run spacing: {mine} with a gap, {theirs} with a run every day")
    return {"name": item["name"], "invariant": "N1", "seed": None, "flip": item.get("flip", ""), "step": None,
            "got": "N1" if parts else None, "fires": bool(parts), "detail": "; ".join(parts), "state": mine}


def judge_item25(runner, item: dict) -> dict:
    """A round-25 item: N1 is judged by ``judge_n1``, every other item by ``judge_seed23``."""
    return judge_n1(runner, item) if item["invariant"] == "N1" else judge_seed23(runner, item)


# ---------------------------------------------------------------------------
# Round 26 (FIX156, model first): P1 (N1 within the grace, D2), P2 (a false hold note), P3 (D3: H2 and the ID restart), LOST
# ---------------------------------------------------------------------------

#: the fix that flips each item: P1 (the erasure date gets no reminder and no pack when the access readdress date is within two
#: days of it, seed 22845's shape), P2 (the note after correcting a held case's new id_request says what the engine did not do)
FLIP_D2, FLIP_P2 = "FLIP-IN-FIX157", "FLIP-IN-FIX158"

#: seed 22845's own events (``rvopus25/n1j.py``): the erasure letter goes out on its own date (05-19), the ``moved`` reply makes a
#: readdress of the ACCESS letter with its date two days later (05-21)
_HEAD_22845 = [_RR, ["time", 34], _RR, ["time", 15], _RR, ["time", 2], ["reply", 1, "moved", "linked"], _RR]


def _spaced26(gap: int, days: int) -> list:
    """The head of 22845, then a run every *gap* days for *days* days, then the forward drain of the review's repro."""
    return _HEAD_22845 + [["time", gap], _RR] * (days // gap) + _FWD24


def _h26(name: str, invariant: str, events: list, flip: str, hold26: bool = False) -> dict:
    """A round-26 held sequence judged by EVERY rule (the review's ``--h25``), not by one alone."""
    return {"name": name, "invariant": invariant, "brokers": ["pt-people"], "events": events, "hold": True, "hold24": True,
            "hold25": True, "flip": flip, **({"hold26": True} if hold26 else {})}


#: P1: the same events judged against their daily twin.  Each of these fires at 02b6b0e that way (the build's own ``judge_n1``)
_P1_TWIN = _spaced26(1, 60)
ROUND26_P1 = [
    _n1("P1: 22845 as seeded (runs 34, 15, 2 days apart, then drained): the erasure date gets no reminder", _HEAD_22845, "", _P1_TWIN),
    _n1("P1: 22845 with a run every 7 days after the moved reply", _spaced26(7, 63), "", _P1_TWIN),
    _n1("P1: 22845 with a run every 30 days after the moved reply", _spaced26(30, 60), "", _P1_TWIN),
]
#: clean at 02b6b0e and after every fix: a run every day and every 2 days
ROUND26_P1_CLEAN = [
    _n1("P1 control: 22845 with a run every day", _P1_TWIN, "", _P1_TWIN),
    _n1("P1 control: 22845 with a run every 2 days", _spaced26(2, 60), "", _P1_TWIN),
]
#: D2: the erasure letter and the readdress two days later are TWO requests, so the model's I26 must stay quiet on their two
#: reminders (one per request and date).  The model read them as one chain and fired at 02b6b0e (``i26_g1``, ``i26_g2``).
ROUND26_I26 = [
    dict(_item(f"D2: 22845 with a run every {gap} day(s): two reminders for two requests are not an I26 duplicate", "I26", 22845,
               ["pt-people"], _spaced26(gap, 60), ""), only=("I26",)) for gap in (1, 2)
]
#: P2: correcting the new id_request of a held case to more_info_request writes a note that says what the engine did not do
_HELD_ID26 = _EXT25 + [["reclassify", 0, "acknowledged", "extension"], _RR, ["reply", 0, "id_request", "linked"], _RR]
ROUND26_P2 = [_h26("P2: the note after correcting a held case's new id_request says a letter was cancelled and no pause was taken",
                   "H12", _HELD_ID26 + [["reclassify", 0, "more_info_request", "id_request"], _RR] + _FWD24, "", hold26=True)]
#: D3: the held case's date moves when the person answers or declines the more_info task of the new ID demand, by the pause; judged
#: by every rule (``r25.py ... --h25``).  Clean after FIX156's widening of H2; the five-month move still fires (unit test)
_ANSWER26 = [["time", 10], ["more_info_done", 0, "answered_by_human"], _RR] + _FWD24 + _LONG25
ROUND26_D3 = [
    _h26("D3: a held case's new id_request, the more_info task answered", "H2", _HELD_ID26 + _ANSWER26, ""),
    _h26("D3: the same with the hold task closed first", "H2", _EXT25 + [["reclassify", 0, "acknowledged", "extension"], _RR,
         ["review", 0, "acknowledged"], ["reply", 0, "id_request", "linked"], _RR] + _ANSWER26, ""),
    _h26("D3: the more_info task declined", "H2", _HELD_ID26 + [["time", 10], ["more_info_done", 0, "declined"], _RR] + _FWD24 + _LONG25, ""),
    _h26("D3: a second id_request before the one task is answered", "H2", _HELD_ID26 + [["time", 5], ["reply", 0, "id_request", "linked"],
         _RR] + _ANSWER26, ""),
    _h26("D3: a more_info reply answered, then an id_request answered (two pauses, two replies)", "H2", _EXT25 + [
         ["reclassify", 0, "acknowledged", "extension"], _RR, ["reply", 0, "more_info", "linked"], _RR, ["time", 10],
         ["more_info_done", 0, "answered_by_human"], _RR, ["time", 5], ["reply", 0, "id_request", "linked"], _RR, ["time", 30],
         ["more_info_done", 0, "answered_by_human"], _RR] + _FWD24, ""),
    _h26("D3 control: the unheld twin of the new id_request", "H2", _EXT25 + [["reply", 0, "id_request", "linked"], _RR]
         + _FWD24 + _LONG25, ""),
]
ROUND26_ALL = ROUND26_P1 + ROUND26_P1_CLEAN + ROUND26_I26 + ROUND26_P2 + ROUND26_D3

# ---------------------------------------------------------------------------
# Round 27 (FIX161, model first): Q1 (a window left open), Q3 (equal dates), Q5 (H2 after a corrected id_request), Q6 (I25)
# ---------------------------------------------------------------------------

#: the fix that flips each item: Q1 (flipped in FIX162: the second silence of a case was deferred for good when the first could get no
#: pack, so its reminder window stayed open; its items now carry no tag), Q3 (an erasure letter and an access readdress with the SAME date get one reminder: the other date is lost)
FLIP_Q1, FLIP_Q34 = "FLIP-IN-FIX162", "FLIP-IN-FIX163"
#: W1: a reminder window may stay open this many days past its last day at the end of a sequence (one run apart is 35 days in the
#: drain, and a deferral to the next run is allowed to wait for it)
WINDOW_LIMIT27 = 40
#: the letters that are each their own request for D2 (the walk of ``parent_ref`` ends at them), and the letters that carry a response date
OWN_CHAIN27 = ("objection_dm", "erasure_objection", "withdraw_consent")
DATED27 = ("access", "readdress", "erasure_objection", "objection_dm", "withdraw_consent")
#: Q5: a reply that paused a date still explains the move of that date after the person corrected its class.  ``False`` puts the
#: model of FIX156 back (a test shows it fires on the corrected shape)
COUNT_CORRECTED_REPLIES27 = True
#: the item flags of the review's own runs (``play_held``: rounds 14 to 19), so I25 and the rest judge the sequence as the review saw it
PLAY27 = dict(round16=True, round18=True, round19=True)


def write_authorities27(home: Path, codes) -> Path:
    """A temp authorities file in the runner's temp home: the shipped entries and one made-up entry per code in *codes* (example
    domains only).  The shipped ``data/authorities.json`` is never edited."""
    entries = json.loads(authorities.AUTHORITIES_PATH.read_text(encoding="utf-8"))
    shipped = {e["code"] for e in entries}
    entries += [{"code": code, "country": f"Example country {code}", "name": f"Example data protection authority {code}",
                 "acronym": f"EDP{code}", "website": "https://authority.example/", "complaint_url": "https://authority.example/complaints",
                 "postal_address": f"1 Example Street, Example City, {code}", "email": "authority@authority.example",
                 "languages": ["pt"], "source_urls": ["https://authority.example/about"], "checked_on": "2026-12-07"}
                for code in codes if code not in shipped]
    path = Path(home) / "authorities27.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def check_w1(windows: list, today, limit: int = WINDOW_LIMIT27) -> list[str]:
    """W1 (round 27, Q1).  *windows*: dicts ``{case, due (date), status, paused}`` of the reminder windows of the open cases that are
    not held or paused.  No window stays ``open`` more than *limit* days past its last day at the end of a sequence: a window that
    ended is missed (the silence then escalates) or met, whatever the other silence of the case is waiting for."""
    return sorted(f"case {w['case']}: the reminder window due {w['due']} is still open on {today}, {(today - w['due']).days} days past "
                  f"its last day (limit {limit})"
                  for w in windows if w["status"] == "open" and not w.get("paused") and (today - w["due"]).days > limit)


def check_d2(chains: list) -> list[str]:
    """D2 (round 27, Q3 and Q4).  *chains*: dicts ``{case, chain, date, missed, reminded}`` per own chain of an open case (the erasure
    letter and a letter by hand are each their own request).  A chain whose newest response date is missed has a reminder sent on or
    after that date: two requests with two dates, even the SAME day, are two reminders, at any run spacing."""
    return sorted(f"case {c['case']}: the response date {c['date']} of chain {c['chain']} is missed and no reminder of that chain went out "
                  "on or after it" for c in chains if c["missed"] and not c["reminded"])


_SILENCE27 = [_RR] + [["time", 7], _RR] * 30
#: seed 22845's head with the ``moved`` reply on the day the erasure letter left (one run later that day sends the readdress): the
#: erasure letter and the access readdress carry ONE date (the review's ``same2``)
_SAME2_HEAD = [_RR, ["time", 34], _RR, ["time", 15], _RR, ["reply", 1, "moved", "linked"], _RR]
#: a readdress of the ERASURE letter, then the access readdress a day later (the review's ``rer2``)
_RER_HEAD = [_RR, ["time", 34], _RR, ["time", 15], _RR, ["time", 1], ["reply_erasure", 1, "moved", "linked"], _RR]


def _spaced27(head: list, gap: int, days: int) -> list:
    return head + [["time", gap], _RR] * (days // gap) + _FWD24


def _item27(name: str, invariant: str, events: list, flip: str, **extra) -> dict:
    """A round-27 sequence: judged by its own rule alone (``only``), W1 and D2 asked for (``check27``), the review's rounds on."""
    return dict(_item(name, invariant, name, ["pt-people"], events, flip), check27=True, only=(invariant,),
                flags=dict(PLAY27), **extra)


def _every27(name: str, invariant: str, events: list, flip: str = "") -> dict:
    """A round-27 sequence judged by EVERY rule (no ``only``), as the review's ``--h26`` runs: for Q5 and Q6, the rules of the model."""
    return {"name": name, "invariant": invariant, "brokers": ["pt-people"], "events": events, "hold": True, "hold24": True,
            "hold25": True, "flip": flip, "flags": dict(PLAY27)}


_SC_ES = [["set_country", "ES"]]
#: Q1: the case's country has no authority entry (only PT has one): the second silence must still escalate (window missed, a
#: ``no_authority:silence_erasure`` task), as at 02b6b0e.  Fired at 609a3fd (W1: the window stayed open for good); clean since FIX162
ROUND27_Q1 = [
    _item27("Q1: ES, no authority entry, a run every 7 days: the erasure silence's window stays open", "W1",
            _SC_ES + _SILENCE27 + _FWD24 + _LONG25, ""),
    _item27("Q1: ES, seed 22845's shape, seeded", "W1", _SC_ES + _HEAD_22845 + _FWD24 + _LONG25, ""),
    _item27("Q1: ES, seed 22845's shape, a run every 7 days", "W1", _SC_ES + _spaced27(_HEAD_22845, 7, 63) + _LONG25, ""),
]
#: controls, clean at 609a3fd and after every fix: PT (an entry exists), and ES with a temp authorities entry (the pack can be built)
ROUND27_Q1_CLEAN = [
    _item27("Q1 control: PT, a run every 7 days (both packs)", "W1", _SILENCE27 + _FWD24 + _LONG25, ""),
    _item27("Q1 control: another country with an authority entry (temp file), a run every 7 days", "W1",
            _SC_ES + _SILENCE27 + _FWD24 + _LONG25, "", authorities27=["ES"]),
    _item27("Q1 control: PT, seed 22845's shape, a run every 7 days", "W1", _spaced27(_HEAD_22845, 7, 63) + _LONG25, ""),
]
#: Q3: an erasure letter and an access readdress that leave the SAME day: two requests, two dates, two reminders at every spacing.
#: Fired at 609a3fd (D2: the access readdress's date got none); clean since FIX163
ROUND27_Q3 = [
    _item27("Q3: same-day erasure letter and access readdress, as seeded", "D2", list(_SAME2_HEAD), ""),
    _item27("Q3: same-day erasure letter and access readdress, a run every day", "D2", _spaced27(_SAME2_HEAD, 1, 60), ""),
    _item27("Q3: same-day erasure letter and access readdress, a run every 7 days", "D2", _spaced27(_SAME2_HEAD, 7, 63), ""),
]
#: controls for D2: the two dates two days apart (22845), a readdress OF the erasure letter (ONE request), a PT silence
ROUND27_Q3_CLEAN = [
    _item27("Q3 control: 22845 (dates two days apart), as seeded", "D2", list(_HEAD_22845), ""),
    _item27("Q3 control: 22845, a run every 7 days", "D2", _spaced27(_HEAD_22845, 7, 63), ""),
    _item27("Q3 control: a readdress of the erasure letter (one request), a run every day", "D2", _spaced27(_RER_HEAD, 1, 60), ""),
    _item27("Q3 control: PT silence, a run every 7 days", "D2", _SILENCE27 + _FWD24 + _LONG25, ""),
]
#: Q5: a held case's new id_request is corrected to a non-pausing class, then its more_info task is answered or declined: the pause
#: the product took stays, so the date moves by it (D3).  H2 fires on this with the model of FIX156
_HELD_ID27 = _HELD_ID26
ROUND27_Q5 = [
    _every27("Q5: the held id_request corrected to acknowledged, then the task answered", "H2",
             _HELD_ID27 + [["reclassify", 0, "acknowledged", "id_request"], _RR, ["time", 10],
                           ["more_info_done", 0, "answered_by_human"], _RR] + _FWD24 + _LONG25),
    _every27("Q5: the held id_request corrected twice (more_info_request, then refused), then the task declined", "H2",
             _HELD_ID27 + [["reclassify", 0, "more_info_request", "id_request"], _RR, ["time", 5],
                           ["reclassify", 0, "refused", "more_info_request"], _RR, ["time", 10],
                           ["more_info_done", 0, "declined"], _RR] + _FWD24 + _LONG25),
    _every27("Q5 control: the held id_request corrected to more_info_request, then answered", "H2",
             _HELD_ID27 + [["reclassify", 0, "more_info_request", "id_request"], _RR, ["time", 10],
                           ["more_info_done", 0, "answered_by_human"], _RR] + _FWD24 + _LONG25),
    _every27("Q5 control: the held id_request corrected to acknowledged and back, then answered", "H2",
             _HELD_ID27 + [["reclassify", 0, "acknowledged", "id_request"], _RR, ["time", 5],
                           ["reclassify", 0, "id_request", "acknowledged"], _RR, ["time", 10],
                           ["more_info_done", 0, "answered_by_human"], _RR] + _FWD24 + _LONG25),
]
#: Q6: the erasure letter's own reminder, sent for its own date (D2 allows it), is not a silence letter "before the access chain's
#: current response date plus grace" (I25), whatever the run spacing; judged by EVERY rule, not by I26 alone
ROUND27_Q6 = [
    _every27(f"Q6: 22845 with a run every {gap} day(s), judged by every rule", "I25", _spaced27(_HEAD_22845, gap, 60))
    for gap in (1, 2)
] + [
    _every27("Q6: the erasure date and the access readdress one day apart, a run every day", "I25",
             _spaced27([_RR, ["time", 34], _RR, ["time", 15], _RR, ["time", 1], ["reply", 1, "moved", "linked"], _RR], 1, 60)),
    _every27("Q6: the erasure date and the access readdress three days apart, a run every day", "I25",
             _spaced27([_RR, ["time", 34], _RR, ["time", 15], _RR, ["time", 3], ["reply", 1, "moved", "linked"], _RR], 1, 60)),
    _every27("Q6: a readdress of the erasure letter and then of the access letter, a run every day", "I25",
             _spaced27(_RER_HEAD + [["time", 1], ["reply", 1, "moved", "linked"], _RR], 1, 60)),
]
ROUND27_ALL = ROUND27_Q1 + ROUND27_Q1_CLEAN + ROUND27_Q3 + ROUND27_Q3_CLEAN + ROUND27_Q5 + ROUND27_Q6


if __name__ == "__main__":
    sys.exit(main())
