"""The human task queue: list, close, dismiss and turn tasks into letters (PLAN.md WP14a).

A *human task* is something the program will not do itself: a web form, a link
to check, an ID or detail demand, an unknown reply, an address change.  Other
modules open tasks (``INSERT OR IGNORE`` straight into ``human_tasks``);
:func:`open_task` is the same insert with the id returned.

``tasks done`` is the one place where a human's answer becomes a state change.
Every effect runs in one transaction together with the receipts and the task
update, so a refused outcome (``UsageError``) leaves nothing behind.  No code
path here inserts a ``requests`` row for a web form (M15): the request already
exists and only changes state.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import sqlite3
from pathlib import Path

from . import (brokers, classify, clock, db, drafting, followup, health, inbound, mailer, receipts, replysafety,
               routine, safety, util)
from .errors import UsageError

logger = logging.getLogger(__name__)

#: File extensions a ``--proof`` file keeps; anything else is stored as ``bin``.
PROOF_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "pdf", "html", "txt", "eml"})

#: Letter kinds a human may order with ``tasks letter`` (the only route, WP07).
LETTER_KINDS = ("objection_dm", "withdraw_consent")

_RESPONSE_KINDS = ("statutory_response", "extended_response")
_TEXT_LIMIT = 300

#: Outcomes a task kind accepts; ``None`` in the value means the outcome is optional.
_OUTCOMES = {
    "web_form": ("submitted", "not_possible"),
    "verify_link": ("clicked",),
    "more_info": ("answered_by_human", "declined"),
    "erasure_draft": ("discarded",),
    "new_address": ("readdress", "written_by_hand"),  # R45: written_by_hand records a letter the person wrote
    "unknown_outcome": ("was_sent", "not_sent"),
    "confirm_date": ("confirmed", "corrected"),  # R44: corrected needs --date YYYY-MM-DD
}
_OUTCOME_OPTIONAL = frozenset({"verify_link"})
_BOUNCE_OUTCOMES = ("bounce_confirmed", "not_a_bounce")


# ---------------------------------------------------------------------------
# open_task
# ---------------------------------------------------------------------------


def open_task(conn, kind, *, case_id=None, broker_id=None, key: str = "", payload: dict) -> int | None:
    """Insert one open task and return its id; an identical open task is returned instead."""
    try:
        cursor = conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, 'open', ?)",
            (kind, case_id, broker_id, str(key), util.canonical_json(payload),
             util.utcnow_iso()))
    except sqlite3.IntegrityError as exc:
        if "human_tasks" not in str(exc) and "one_open_task" not in str(exc):
            raise
        row = conn.execute(
            "SELECT id FROM human_tasks WHERE kind = ? AND IFNULL(case_id, -1) = ? "
            "AND IFNULL(broker_id, '') = ? AND task_key = ? AND status = 'open'",
            (kind, -1 if case_id is None else case_id, broker_id or "", str(key))).fetchone()
        return None if row is None else int(row["id"])
    return int(cursor.lastrowid)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def _payload(task) -> dict:
    try:
        data = json.loads(task["payload_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _open_row(conn, task_id: int):
    task = conn.execute("SELECT * FROM human_tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise UsageError(f"no task {task_id}")
    if task["status"] != "open":
        raise UsageError(f"task {task_id} is already {task['status']}")
    return task


def _case(conn, case_id):
    if case_id is None:
        return None
    return conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


_MARKED_RE = re.compile(r"\A(<<UNTRUSTED[^>]*>> )(.*)( <<END UNTRUSTED>>)\Z", re.S)


def _cut(text: str) -> str:
    """Cut *text* to the limit without ending inside a ``<<...>>`` marker."""
    if len(text) <= _TEXT_LIMIT:
        return text
    cut = text[:_TEXT_LIMIT]
    open_at = cut.rfind("<<")
    if open_at != -1 and ">>" not in cut[open_at:]:
        cut = cut[:open_at]
    return cut + "..."


def _defang(value, subjects=()):
    """Show a payload for an agent: URLs defanged, long text cut, nothing else changed.

    Text wrapped in the untrusted-text markers keeps both markers whole: the limit
    applies to the payload between them, and marker text inside it is broken up.
    """
    if isinstance(value, str):
        text = replysafety.redact_urls(value, subjects)
        marked = _MARKED_RE.match(text)
        if marked:
            head, payload, tail = marked.groups()
            payload = payload.replace("<<", "< <").replace(">>", "> >")
            return head + _cut(payload) + tail
        return _cut(text)
    if isinstance(value, list):
        return [_defang(item, subjects) for item in value]
    if isinstance(value, dict):
        return {str(key): _defang(item, subjects) for key, item in value.items()}
    return value


def _age_days(created_at, today: _dt.date) -> int:
    day = routine._local_date(created_at)
    return 0 if day is None else max((today - day).days, 0)


def done_command(task_id: int, kind: str, case_ref: str | None = None, by_hand: bool = False) -> str:
    """The exact command a human runs to close a task (shown by the pages).  R45 (rule 1): *by_hand* is a ``new_address``
    task of a letter that exists because of silence (``_by_hand_letter``): the program does not re-send it, so the command
    records the letter the person wrote, and ``--outcome readdress`` is not offered (it is refused)."""
    if kind == "new_address" and by_hand:
        return (f"python -m brokerrights tasks done {task_id} --outcome written_by_hand  # once you have checked the new "
                f"address and written the letter to it yourself (`python -m brokerrights cases show "
                f"{case_ref or '<case-ref>'} --reply` shows the broker's replies); if you will not write: "
                f"python -m brokerrights tasks dismiss {task_id} --reason TEXT (health then names the case, H026)")
    if kind == "erasure_draft":
        release = f"python -m brokerrights cases release-erasure {case_ref or '<case-ref>'}"
        return (f"{release}  # sends the draft; to discard it instead: "
                f"python -m brokerrights tasks done {task_id} --outcome discarded")
    if kind == "confirm_date":  # R44
        return (f"python -m brokerrights tasks done {task_id} --outcome confirmed  # or, with the right date: "
                f"python -m brokerrights tasks done {task_id} --outcome corrected --date YYYY-MM-DD")
    outcomes = _OUTCOMES.get(kind)
    suffix = f" --outcome {outcomes[0]}" if outcomes else ""
    command = f"python -m brokerrights tasks done {task_id}{suffix}"
    if outcomes and len(outcomes) > 1:
        command += "  # other outcomes: " + ", ".join(outcomes[1:])
    return command


def _agent_payload(conn, task, payload: dict) -> dict:
    """The payload as an agent may see it: links reduced to host and a clean path.

    The real address (``url_full``) and any query string or fragment are dropped; the
    person reads them through ``tasks show --full-links``.
    """
    out = dict(payload)
    case = _case(conn, task["case_id"])
    subjects = [] if case is None else classify._subject_values(conn, case["id"])
    for key in ("links", "unsafe_links"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        shown = []
        for item in items:
            if not isinstance(item, dict):
                continue
            source = str(item.get("url_full") or item.get("url_defanged") or item.get("text") or "")
            view, hidden = replysafety.agent_view(
                source, subjects, bool(item.get("injection") or item.get("path_hidden")))
            if key == "links":
                shown.append({"url_defanged": view, "host": item.get("host"), "path_hidden": hidden})
            else:
                shown.append({"text": view, "warning": item.get("warning")})
        out[key] = shown
    return out


#: Payload keys that hold text a broker wrote; an agent never sees them (D2).
_BROKER_TEXT_KEYS = ("excerpt", "attachments", "transcript", "domain", "links", "unsafe_links",
                     "new_address")  # R45: an address a broker's reply named is broker text


def _no_broker_text(payload: dict, case_ref) -> dict:
    """The payload as an agent sees it: counts and flags only, no text a broker wrote (D2)."""
    out = {key: value for key, value in payload.items() if key not in _BROKER_TEXT_KEYS}
    if "links" in payload or "unsafe_links" in payload:
        safe = [item for item in payload.get("links") or [] if isinstance(item, dict)]
        out["own_domain"] = "yes" if safe else "no"
        out["links_count"] = len(safe)
        out["unsafe_links_count"] = len(payload.get("unsafe_links") or [])
    if "attachments" in payload:
        out["attachments_count"] = len(payload.get("attachments") or [])
    if any(key in payload for key in _BROKER_TEXT_KEYS):
        out["read_reply"] = replysafety.read_reply_note(case_ref)
    return out


_PERSON_DATA_PATH = re.compile(
    r"(?:outbox|samples|pages|complaints|receipts|reports|inbox-drop)[\\/]|\.eml\b", re.IGNORECASE)


def _hide_person_data_paths(value, case_ref):
    """Drop paths to files that hold the person's name and email from an agent's view."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in ("draft_path", "pack_dir") or (isinstance(item, str) and _PERSON_DATA_PATH.search(item)):
                out["draft"] = f"for the person only: ask them to open the draft of case {case_ref or '-'}"
            else:
                out[key] = _hide_person_data_paths(item, case_ref)
        return out
    if isinstance(value, list):
        return [_hide_person_data_paths(item, case_ref) for item in value]
    return value


def _letter_is_stuck(row) -> bool:
    """Will the program never send this letter (R29 T3, R30 U2)?  Failed on a ``tempfail`` with every attempt used, or
    ``bounced`` with a ``smtp 5xx`` reason (the mail server rejected the send, mailer.py).  A letter bounced by MAIL has the
    reason ``hard bounce (...)`` and is not stuck here."""
    reason = str(row["state_reason"] or "")
    if row["state"] == "failed":
        return reason.startswith("tempfail") and int(row["attempts"] or 0) >= mailer.MAX_TEMPFAIL_ATTEMPTS
    if row["state"] == "bounced":
        return reason.startswith("smtp 5")
    return False


def _stuck_letter(conn, task):
    """The letter row a ``dead_address`` task is about when that letter is stuck, else ``None`` (R29, T3; FIX172, U1).

    Stuck means all of: the task is a ``dead_address`` task keyed on a letter reference (mailer.py; the
    hard-bounce tasks of heal.py are keyed on a contact); that letter of the task's case is ``failed`` with
    every allowed attempt used and a ``tempfail`` reason; the case is open and not held; and nothing else of
    the program's follows the case (``_something_follows``).  While another letter of the case waits to go,
    an open date whose passing still makes the program act is there (R31), a resumed case still owes its held
    reminder or a complaint pack is ready, the case is live and the task closes as in v0.3.1.  Read from the
    rows, never from the payload text.
    """
    if task["kind"] != "dead_address" or task["case_id"] is None:
        return None
    row = conn.execute("SELECT ref, kind, state, state_reason, attempts FROM requests "
                       "WHERE case_id = ? AND ref = ?", (int(task["case_id"]), str(task["task_key"]))).fetchone()
    if row is None or not _letter_is_stuck(row):
        return None
    if not drafting.case_id_is_open(conn, task["case_id"]) or followup.case_is_held(conn, task["case_id"]):
        return None
    if _something_follows(conn, task["case_id"], row["ref"]):
        return None
    return row


#: R31: the outcomes of an open date whose passing still makes the program act: not yet passed, or passed unanswered.
#: A met, answered-late, extended, paused or cancelled date changes nothing when it passes (``followup.deadline_outcome``).
_LIVE_OUTCOMES = ("open", "missed")
#: The reason ``followup.silence_verdict`` gives when a paused response date holds a silence letter (R23, I2).
_HELD_BY_PAUSE = "the response date is paused"
#: R42b: the reason it gives when an open ``more_info`` task of the request's own pause holds it (``followup._HELD_BY_INFO``;
#: a literal here, as above, and a test keeps the two equal).
_HELD_BY_INFO = "a more_info task of this request's pause is open"
#: R44: the reason it gives while a date a pause or a web form changed waits for a person (``followup.AWAITS_CONFIRMATION``;
#: a literal here too, and a test keeps the two equal).
_HELD_FOR_CONFIRMATION = "the response date was changed by a pause or a web form and waits for a person to confirm it"
#: The states of a letter that is still on its way (point (a) of ``_something_follows``, besides a tempfail with tries left).
_ON_ITS_WAY = ("planned", "drafted", "sending", "send_unknown", "form_pending")


def _letter_waits(row) -> bool:
    """A letter row the program will still try to send: the rows point (a) of ``_something_follows`` counts (R31)."""
    if row["state"] in _ON_ITS_WAY:
        return True
    return (row["state"] == "failed" and str(row["state_reason"] or "").startswith("tempfail")
            and int(row["attempts"] or 0) < mailer.MAX_TEMPFAIL_ATTEMPTS)


def _reminder_acts(conn, case, request, deadline) -> bool:
    """Can a reminder for this current response date still go out, or its silence still reach a complaint pack (R31)?

    The rules of ``followup._remind`` and ``followup._chase_missed_dates``, read now instead of when the date has passed.
    One reminder exists per letter (the request key), so with none yet the run plans it once the date has passed, unless a
    reminder of another letter of the chain chases this very date (``followup._date_reminded``, R23).  A reminder still on
    its way follows.  One that never goes out (stuck: ``_letter_is_stuck``; bounced by mail; cancelled by a person) leaves
    the date with nothing: no second reminder is planned and no window opens.  A reminder that went out after the date
    covers it: its own reminder_window follows the silence, not this row.  A reminder that went out before the date (a date
    opened after it, R18-A) gets a window for this date from ``_chase_missed_dates`` unless a window of it has already run;
    an open window of it is moved to the date or ended and replaced by the next run (``_end_or_move_window``).
    """
    reminders = conn.execute(
        "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? "
        "AND NOT (state = 'cancelled' AND state_reason LIKE 'send gate:%') ORDER BY id",
        (int(case["id"]), str(request["ref"]))).fetchall()  # a reminder the send gate cancelled is planned again
    if not reminders:
        return not followup._date_reminded(conn, case, request, deadline)  # R31: none yet, and no other letter's reminder
    unsent = [row for row in reminders if row["state"] != "sent"]
    if unsent:
        return all(_letter_waits(row) for row in unsent)  # R31: stuck, rejected, bounced or cancelled: it never goes out
    due = followup._date(deadline["due_date"])
    if due is None or any(followup._date(row["receipt_date"]) is None or followup._date(row["receipt_date"]) > due
                          for row in reminders):
        return False  # R31: the reminder went out after this date; its own window follows the silence
    windows = [str(row[0]) for row in conn.execute(
        "SELECT status FROM deadlines WHERE kind = 'reminder_window' AND status != 'cancelled' AND request_id IN ("
        + ", ".join("?" for _ in reminders) + ")", [int(row["id"]) for row in reminders])]
    return not windows or "open" in windows  # R31: a window opens for this date, or the open one is moved to it


def _response_date_follows(conn, case, deadline, today=None) -> bool:
    """A response date follows the case only as the current response row of its chain whose reminder can still act (R31).

    R47: not while the R44 gate holds the date behind a chain whose date cannot be confirmed now
    (``followup._confirm_blocked``: paused, or held by an open ``more_info`` task).  No reminder goes and no
    ``confirm_date`` task opens until that pause's own way out restarts it (an ID answer sent, the task worked); when that
    way out is gone (the ID answer bounced), nothing of this date ever acts.
    """
    request = None if deadline["request_id"] is None else conn.execute(
        "SELECT * FROM requests WHERE id = ?", (int(deadline["request_id"]),)).fetchone()
    if request is None:
        return False
    current = followup.chain_current_response(conn, request)
    if current is None or int(current["id"]) != int(deadline["id"]):
        return False  # R31 (R17-1): another row holds the chain's date; this one is never reminded
    if any(followup._confirm_blocked(conn, root) for root in followup.awaiting_confirmation(conn, request, today)):
        return False  # R47: held behind a paused date; only the pause's own way out restarts it
    return _reminder_acts(conn, case, request, deadline)


def _held_by_another_chain(conn, request, root, today) -> bool:
    """R47b: does a chain other than *root*'s still hold the silence of *request* with a date that cannot be confirmed now
    (``followup._confirm_blocked``: paused, or held by an open ``more_info`` task)?  For an erasure letter the gate also
    waits for the access chain (``followup._confirmation_roots``), so confirming the erasure date alone frees nothing:
    only that pause's own way out restarts it (an ID answer sent, the task worked), as in point (b)."""
    return any(int(other["id"]) != int(root["id"]) and followup._confirm_blocked(conn, other)
               for other in followup.awaiting_confirmation(conn, request, today))


def _pack_requests(conn, case) -> list:
    """R47b: the requests named by the silence incidents of the case's pack reason (what ``silence_pack_awaits`` reads)."""
    found = []
    for row in conn.execute("SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence' ORDER BY id",
                            (int(case["id"]),)).fetchall():
        detail = json.loads(row["detail_json"] or "{}")
        if detail.get("reason") != str(case["stage_reason"] or ""):
            continue
        silent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (str(detail.get("request_ref") or ""), int(case["id"]))).fetchone()
        if silent is not None:
            found.append(silent)
    return found


def _confirmation_acts(conn, case, root, today) -> bool:
    """R47: does confirming *root*'s changed date make the program act?  Its current response row must still get its
    reminder (``_reminder_acts``), or an open reminder_window wait for this very confirmation (its silence is held for
    it), or the ``escalation_ready`` case's silence pack wait for it.  A chain whose only reminder bounced has none of
    these: confirmed, the date goes missed with no window and no pack, so the wait alone does not follow the case.
    R47b: none of the three counts while another chain the same silence waits for cannot be confirmed now
    (``_held_by_another_chain``: the erasure date of a case whose access date is paused for good)."""
    current = followup.chain_current_response(conn, root)
    request = None if current is None or current["request_id"] is None else conn.execute(
        "SELECT * FROM requests WHERE id = ?", (int(current["request_id"]),)).fetchone()
    if request is not None and _held_by_another_chain(conn, request, root, today):
        request = None  # R47b: confirmed, its reminder is still held behind the other chain's paused date
    if request is not None and _reminder_acts(conn, case, request, current):
        return True
    for window in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND kind = 'reminder_window'"
                               " AND status = 'open' ORDER BY id", (int(case["id"]),)).fetchall():
        reminder = None if window["request_id"] is None else conn.execute(
            "SELECT * FROM requests WHERE id = ?", (int(window["request_id"]),)).fetchone()
        reminded = None if reminder is None else conn.execute(
            "SELECT * FROM requests WHERE ref = ? AND case_id = ?",
            (str(reminder["parent_ref"]), int(case["id"]))).fetchone()
        if reminded is None or int(root["id"]) not in [int(row["id"]) for row in
                                                       followup._confirmation_roots(conn, reminded)]:
            continue  # the window of another chain (an erasure letter's window also waits for the access chain)
        if (followup.silence_verdict(conn, reminded, today)[1] == _HELD_FOR_CONFIRMATION
                and not _held_by_another_chain(conn, reminded, root, today)):
            return True  # R47: the window's silence waits for this confirmation, then escalates
    return case["stage"] == "escalation_ready" and followup.silence_pack_awaits(conn, case, today) and any(
        not _held_by_another_chain(conn, silent, root, today) for silent in _pack_requests(conn, case))


def _window_follows(conn, case, window, today) -> bool:
    """A reminder_window follows the case while the silence of the letter its reminder reminded can still escalate (R31).

    ``followup._escalate`` reads ``silence_verdict`` of that letter: ``ok`` escalates; ``early`` because a date has not
    passed yet waits and then escalates; ``early`` because a paused date holds it never ends while the pause stands;
    ``obsolete`` because the request was answered ends the window missed.  ``obsolete`` because the response date moved
    (extended or superseded) moves or ends the window: that date's own row decides, as a response date of the case.
    """
    reminder = None if window["request_id"] is None else conn.execute(
        "SELECT * FROM requests WHERE id = ?", (int(window["request_id"]),)).fetchone()
    reminded = None if reminder is None else conn.execute(
        "SELECT * FROM requests WHERE ref = ? AND case_id = ?", (str(reminder["parent_ref"]), int(case["id"]))).fetchone()
    if reminded is None:
        return True  # R31: no reminded letter to read (the program writes no such window): counted as before, never refused
    verdict, why = followup.silence_verdict(conn, reminded, today)
    if verdict == "early":
        # R31: not over yet follows; held by a pause it never ends while the pause stands.  R42b: held by an open more_info
        # task of the request's pause (a date v0.3.1 to v0.4.1 restarted) is the same: the window waits for the person,
        # and the refusal names that task first
        # R44: held for a person's confirmation is the same: it waits for the person, and point (d) of
        # ``_something_follows`` counts that wait
        return why not in (_HELD_BY_PAUSE, _HELD_BY_INFO, _HELD_FOR_CONFIRMATION)
    return verdict == "ok"  # R31: answered, it stays missed; moved, the moved date's own row decides


def _date_follows(conn, case, deadline, today) -> bool:
    """Does the passing of this open date still make the program act (R31)?

    Its outcome must be open or missed (``_LIVE_OUTCOMES``: not met, answered late, extended, paused or cancelled); then a
    response date must be the current row of its chain with a reminder that can still act (``_response_date_follows``),
    and a reminder_window a silence that can still escalate (``_window_follows``).
    """
    if followup.deadline_outcome(conn, deadline, today)[0] not in _LIVE_OUTCOMES:
        return False
    if deadline["kind"] == "reminder_window":
        return _window_follows(conn, case, deadline, today)
    return _response_date_follows(conn, case, deadline, today)


def _resume_owes_reminder(conn, case_id) -> bool:
    """R36 (review 35, finding 2): what ``followup._resume_case`` will still mark when this paused case resumes.  A scope or
    disable pause holds ``_remind``, and a response date that passes during the pause is written ``missed`` on its date; when
    the broker is back in scope the run resumes the case by itself (``followup._scope_pauses``), marks each missed response
    date (not paused by a ``more_info`` task) for which ``followup._held_reminder_due`` holds, and the reminder, then its
    window and a complaint pack, follow.  The same rows and the same rule, read now."""
    return any(followup._held_reminder_due(conn, row) for row in conn.execute(
        "SELECT * FROM deadlines WHERE deadlines.case_id = ? AND deadlines.status = 'missed'"
        " AND deadlines.paused_from IS NULL AND deadlines.kind IN ('statutory_response', 'extended_response')"
        " ORDER BY deadlines.id", (int(case_id),)).fetchall())


def _something_follows(conn, case_id, letter_ref) -> bool:
    """Whether anything else of the program's still follows the case of a stuck letter (FIX172, U1; R31).

    Follows means any of: (a) another letter of the case (a ref other than *letter_ref*) still waiting to go:
    planned, drafted, sending, send_unknown or form_pending, or failed on a ``tempfail`` with attempts left
    (fewer than ``mailer.MAX_TEMPFAIL_ATTEMPTS``); (b) an open date of the case whose passing still makes the
    program act (R31, ``_date_follows``): a statutory_response or extended_response date that is not paused, not
    answered and not extended, is the current response row of its chain, and can still get its reminder or reach
    a complaint pack through the window of a sent reminder; a reminder_window whose silence can still escalate
    (not held by a pause, not answered; when the response date moved, that date's own row decides); or a resumed
    case whose held reminder is still owed (the rule of health's H023, ``health._held_reminder_owed``); or (R36) a case
    paused now (``paused_at``: its broker is out of scope or disabled) with a date that passed and will owe its reminder
    when the case resumes (``_resume_owes_reminder``); (c) a ready complaint pack of the case; (d) (R44) a response date
    of the case that a pause or a web form changed and that waits for a person's confirmation
    (``followup.pending_confirmations``) and is not paused now (R44b: ``followup._confirm_blocked``): its reminder,
    erasure letter and pack follow once it is confirmed, and the ``confirm_date`` task (or health H025) shows the wait;
    (e) (R44d) an ``escalation_ready`` case whose silence pack waits for a date a person confirmed or corrected to a later
    one (``followup.confirmed_date_ahead``): the pack is built once that date and its grace have passed.
    Other open tasks do not count.  Read from the rows, never from payload text.  The dates are read on today's local
    date (``util.today_local``).
    """
    case_id, letter_ref = int(case_id), str(letter_ref)
    today = util.today_local()
    waiting = conn.execute(
        "SELECT 1 FROM requests WHERE requests.case_id = ? AND requests.ref <> ? AND ("
        "requests.state IN ('planned', 'drafted', 'sending', 'send_unknown', 'form_pending')"
        " OR (requests.state = 'failed'"
        " AND requests.state_reason LIKE 'tempfail%'"
        " AND COALESCE(requests.attempts, 0) < ?)"
        ") LIMIT 1",
        (case_id, letter_ref, mailer.MAX_TEMPFAIL_ATTEMPTS)).fetchone()
    if waiting is not None:
        return True
    case = _case(conn, case_id)
    # R31: a paused date reads "paused" in deadline_outcome, so _date_follows leaves it out (no separate SQL filter)
    dated = next((row for row in conn.execute(
        "SELECT * FROM deadlines WHERE deadlines.case_id = ?"
        " AND deadlines.status = 'open'"
        " AND deadlines.kind IN ('statutory_response', 'extended_response', 'reminder_window')"
        " ORDER BY deadlines.id",
        (case_id,)).fetchall() if case is not None and _date_follows(conn, case, row, today)), None)
    if dated is not None:
        return True
    if health._held_reminder_owed(conn, case_id):  # R31: the next run plans the reminder a resumed case still owes
        return True
    if case is not None and case["paused_at"] is not None and _resume_owes_reminder(conn, case_id):
        return True  # R36: the resume will owe that reminder (and its pack); the case is not left
    if case is not None and any(not followup._confirm_blocked(conn, root)
                                and _confirmation_acts(conn, case, root, today)
                                for root in followup.pending_confirmations(conn, case_id, today)):
        # R44 (d): a date waits for the person's confirmation; once given, its silence letters follow.  R44b: a date
        # paused now is not followed by the confirmation (none is asked while it is paused): only the pause's own rule
        # (an open task, an ID answer on its way, H024) can restart it, and (b) reads a paused date as not acting.
        # R47: only when the confirmation makes something act (``_confirmation_acts``); a bounced only reminder does not.
        # R47b: nor a confirmation whose silence another chain still holds with a date paused now (``_held_by_another_chain``)
        return True
    if (case is not None and case["stage"] == "escalation_ready" and case["held_at"] is None
            and any(followup.confirmed_date_ahead(conn, root, today) for root in followup._case_roots(conn, case_id))
            and followup.silence_pack_awaits(conn, case, today)):
        # R44d (4): a person entered a later date: the silence pack waits for that date and its grace, then follows
        return True
    pack = conn.execute(
        "SELECT 1 FROM complaints WHERE complaints.case_id = ?"
        " AND complaints.status = 'ready'"
        " LIMIT 1",
        (case_id,)).fetchone()
    return pack is not None


#: R32 (F1): said with every advice to close the case; a closed case never moves (``followup._set_case``).
_NO_REOPEN = "a closed case cannot be opened again"

#: R33: closing the case is never advised before one more real run.  A task worked just now (a declined ``more_info``, a
#: ``review_reply`` answered ``refused`` or ``data_provided``) can leave work only the next real run does: it builds the
#: complaint pack of an ``escalation_ready`` case (``complaints.build_ready``) or queues the erasure letter.  Then something
#: follows the case and this task closes.  Closed before that run, the case never gets that pack or letter.
#: R35 (probe 34): the program itself decides when that run has happened (``_run_reached_followup``), instead of the person
#: reading exit codes.  Until then the refusal names no closing at all; it asks for the next real run, after fixing what
#: ``health`` shows stops a run before ``followup``: KILL (H014) stops ``preflight``; no valid consent (H004), no mail password
#: (H005, ``password_from_env`` in the send gate), templates changed since the last sample review (H015, a warn: the send
#: gate raises ``NotReady`` when no sample review matches the current templates; R36, review 35 finding 3) and no scheduler
#: proof (H022) stop a ``--send`` run in ``preflight``/``send_gate``; an error finding (H001 to H003) stops ``preflight``
#: too.  A run without ``--send`` is a dry run on a throwaway copy and does not count.
#: R37 (review 36, finding 2): a step that fails AFTER ``preflight`` on every run (``classify``, or ``followup`` through an
#: uncaught error of the complaint hook) also keeps a case from counting, and none of those findings names it; the run
#: report names the failed step (H010 warns once no run has succeeded for some days), so the person is told to read it.
_NEXT_RUN = ("let the next real run of the program happen (`python -m brokerrights auto --send`, or the scheduled daily run) "
             "after fixing what `python -m brokerrights health` shows stops a run before the follow-up step (H014: KILL is "
             "present; H004: no valid consent; H005: the mail password is not set for the run; H015: the templates changed "
             "since the last sample review; H022: no scheduler proof; or an error finding), and check that the latest run "
             "report names no failed step (H010 also warns when runs keep failing), then try this task again")

#: R35: said before the closing advice, which is given only when ``_run_reached_followup`` holds and no other task is named
#: (R34, F2: a task a run opened, for example an ``erasure_draft`` or a ``no_authority`` task, is worked first).
_RUN_SEEN = ("a real run of the program reached the follow-up step after this case last changed, and nothing of the "
             "program's follows the case any more; ")

#: R36 (review 35, finding 1): said in place of the closing advice while the case still owes its complaint pack
#: (``complaints.pack_owed``) although a real run reached the follow-up step after the case last changed: that run tried to
#: build the pack and could not (``complaints.build_ready`` logs and reports it; no health finding covers it).  The words
#: quoted are those of the run report's warning and of the log line, which gives the cause after them.
#: R37 (review 36, finding 1): it must not contain the opening of ``_RUN_SEEN`` ("a real run of the program reached the
#: follow-up step after this case last changed"): the only signal to close the case is that the refusal names ``cases
#: close``, and a person reading for that older sentence would close a case still owed its pack (``build_ready`` then never
#: builds it, and a closed case cannot be opened again).
_PACK_NOT_BUILT = ("after this case last changed, a real run of the program could not build the complaint pack this case "
                   "is owed (the report of that run warns \"complaint pack for {case} failed\", and the program's log line "
                   "\"complaint pack for {case} failed: ...\" gives the cause); fix that cause, then ")


def _instant(text):
    """An ISO-8601 stamp as an aware UTC datetime (a stamp with no zone is read as UTC), or ``None`` if it cannot be read."""
    try:
        value = _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value.replace(tzinfo=_dt.timezone.utc) if value.tzinfo is None else value.astimezone(_dt.timezone.utc)


def _last_change(conn, case_id):
    """R35: the instant the case last changed, read from its own rows: the latest of the case row's ``updated_at`` (every
    stage move, stage note, pause and resume, ``followup._set_case``), the ``done_at`` of every task of the case that is no
    longer open (the declined ``more_info`` task, the answered ``review_reply`` task: whatever a person worked), and the
    ``updated_at`` of every letter of the case (a letter queued, sent, failed or cancelled, the stuck letter's last attempt
    included).  ``None`` when a stamp cannot be read: then no run counts (``_run_reached_followup``)."""
    case_id = int(case_id)
    stamps = [row[0] for row in conn.execute(
        "SELECT updated_at FROM cases WHERE id = ?"
        " UNION ALL SELECT done_at FROM human_tasks WHERE case_id = ? AND status <> 'open' AND done_at IS NOT NULL"
        " UNION ALL SELECT updated_at FROM requests WHERE case_id = ?", (case_id, case_id, case_id)).fetchall()]
    instants = [_instant(stamp) for stamp in stamps]
    if not instants or any(value is None for value in instants):
        return None
    return max(instants)


def _run_reached_followup(conn, case_id) -> bool:
    """R35: has a real run reached the follow-up step, without failing there, after the case last changed?

    True when a ``runs`` row with ``mode = 'send'`` and ``followup_ok = 1`` (set by ``routine._mark_followup`` only when its
    followup step and its complaint hook returned without an error; R36: a pack that could not be built is judged per case,
    ``complaints.pack_owed`` in ``_stuck_advice``, not per run) has a ``started_at`` strictly
    after ``_last_change``.  A run that started after the last change read the case in its followup as it is now: whatever a
    worked task left for the program (a pack to build, an erasure letter to queue) was done in that run, so if nothing follows
    the case now, the program will do nothing more for it on its own.  A change the run made itself is stamped after its
    start, so that run does not count and the next one decides; a stamp in the same second as the start does not count
    either.  A run stopped in ``preflight`` or the send gate (KILL, consent, password, templates, scheduler proof), a run whose
    followup failed, and a dry run (``mode = 'dry'``, on a throwaway copy) never count.  R36b: nor does any run while a reply
    of the case is stored that the next run will apply (``_reply_to_apply``): no run has applied it yet."""
    last = _last_change(conn, case_id)
    if last is None:
        return False
    for (started,) in conn.execute("SELECT started_at FROM runs WHERE mode = 'send' AND followup_ok = 1").fetchall():
        value = _instant(started)
        if value is not None and value > last:
            return not _reply_to_apply(conn, case_id)  # R36b: the run that applies that reply decides
    return False


def _reply_to_apply(conn, case_id) -> bool:
    """R36b: is a reply of the case stored that no run has applied yet and that does not wait for a person's review?

    The selection of ``followup.handle_messages`` (an inbound reply of the case with no ``handled_at``), with the replies
    still to be classified (``classification IS NULL``: the next ``classify`` step reads them first) and without the replies
    waiting for review (``needs_review = 1``: they keep a ``review_reply`` task open, reopened by every run, and
    ``_other_open_tasks`` names it).  Health's H023 reads the classified ones the same way.  Such a reply can be there while
    a run counts: the ``ingest`` step stores it and stamps no row ``_last_change`` reads, so an earlier run still counts; when
    the ``classify`` step of that run fails with an error that does not stop the run (only a ``BrError`` or a failed
    ``preflight`` stops it), its follow-up step still ends without failing (``followup_ok = 1``) but skips the unclassified
    reply, and ``classify set`` on that reply stamps nothing either.  The next run that applies it may build a complaint pack
    (a refusal) or queue the erasure letter (data in answer to the access letter), so closing the case before is wrong.  Read
    per case, like ``complaints.pack_owed``: one case's reply never holds back another case."""
    return conn.execute(
        "SELECT 1 FROM messages WHERE messages.case_id = ? AND messages.direction = 'in' AND messages.handled_at IS NULL"
        " AND (messages.classification IS NULL OR messages.needs_review = 0) LIMIT 1", (int(case_id),)).fetchone() is not None


def _other_open_tasks(conn, task) -> list:
    """The other open human tasks of the case of a refused ``dead_address`` task, as ``(id, kind)`` in id order (R32, F1).

    Read from the rows only (``human_tasks``: open, the same case, another id), never from payload text, and read-only.  A
    ``dead_address`` task keyed on a letter that is itself stuck (``_letter_is_stuck`` on its own letter row, no call of
    ``_stuck_letter``) is left out: it would send the person round in a circle.  Working one of the others may make the program
    act on the case again (an answered ``more_info`` task lets its paused date run again, ``_resume_after_more_info``), and then
    this task closes as in v0.3.1.
    """
    out = []
    for other in conn.execute(
            "SELECT id, kind, task_key FROM human_tasks WHERE human_tasks.case_id = ?"
            " AND human_tasks.status = 'open'"
            " AND human_tasks.id <> ? ORDER BY human_tasks.id",
            (int(task["case_id"]), int(task["id"]))).fetchall():
        if other["kind"] == "dead_address":
            letter = conn.execute("SELECT state, state_reason, attempts FROM requests WHERE case_id = ? AND ref = ?",
                                  (int(task["case_id"]), str(other["task_key"]))).fetchone()
            if letter is not None and _letter_is_stuck(letter):
                continue  # R32 (F1): a stuck twin is no way out
        out.append((int(other["id"]), str(other["kind"])))
    return out


def _stuck_sentence(row, case_ref, others=(), run_seen=False, pack_owed=False) -> str:
    """The refusal of a task of a stuck letter (R29 T3), in the program's own words only: letter ref and kind, task ids and kinds,
    the case ref, health codes.  The program decides, from its own rows, whether closing the case is safe (R35):

    * with *others* (``_other_open_tasks``) those tasks come first (R32, F1), then the next real run (``_NEXT_RUN``), then this
      task again; closing is never named, because working another task changes the case and needs a run after it (R34, F2);
    * with no other task and *run_seen* false (``_run_reached_followup``: no real run has reached the follow-up step since the
      case last changed) the next real run, then this task again (R33); closing is not named;
    * with no other task, *run_seen* true and *pack_owed* true (``complaints.pack_owed``: that run could not build the
      case's complaint pack), what stops it (``_PACK_NOT_BUILT``: the report warning and the log line), then the next real
      run, then this task again (R36); closing is not named;
    * with no other task, *run_seen* true and no pack owed, closing the case is advised (``_RUN_SEEN``), with the warning that
      a closed case cannot be opened again (R32)."""
    why = ""
    if row["state"] == "bounced":  # R30 U2: whose server answered is not known (the person's own can answer 5xx too)
        why = f"the mail server rejected it ({row['state_reason']}); "
    if others:
        named = ", ".join(f"task {task_id} ({kind})" for task_id, kind in others)
        advice = (f"first work the other open task(s) of case {case_ref}, each as you decide "
                  f"(`python -m brokerrights tasks show ID` says what it asks): {named}; then " + _NEXT_RUN)
    elif run_seen and pack_owed:
        advice = _PACK_NOT_BUILT.format(case=case_ref) + _NEXT_RUN  # R36: the pack is owed to this case, not lost
    elif run_seen:
        advice = (_RUN_SEEN + f"write to the broker yourself, then `python -m brokerrights cases close {case_ref} "
                  f"--reason TEXT` ({_NO_REOPEN}); after that this task can be closed")
    else:
        advice = _NEXT_RUN  # R35: no closing until a real run has reached the follow-up step after the last change
    return f"letter {row['ref']} ({row['kind']}) was NOT sent and the program will not send it; {why}" + advice


def _stuck_advice(conn, task, row) -> str:
    """The refusal sentence of a stuck letter's task, with what it is computed from read here (R32 others, R35 run, R36 the
    case's own owed pack)."""
    from . import complaints  # here, not at the top: complaints imports routine and followup, which tasks' importers load
    others = _other_open_tasks(conn, task)
    run_seen = _run_reached_followup(conn, task["case_id"])  # read also with others: _stuck_sentence puts others first
    pack_owed = complaints.pack_owed(conn, task["case_id"])  # R36: per case, never another case's failed pack
    return _stuck_sentence(row, _case(conn, task["case_id"])["ref"], others, run_seen, pack_owed)


def _refuse_stuck(conn, task) -> None:
    """Refuse ``done`` and ``dismiss`` while the task is the only trace of a letter that never left (R29, T3)."""
    row = _stuck_letter(conn, task)
    if row is not None:
        raise UsageError(f"task {task['id']} stays open: " + _stuck_advice(conn, task, row))


def _task_summary(conn, task, today: _dt.date) -> dict:
    case = _case(conn, task["case_id"])
    agent = replysafety.agent_mode()
    case_ref = None if case is None else case["ref"]
    key = task["task_key"]
    if agent:
        raw = _payload(task)
        shown = _hide_person_data_paths(_no_broker_text(raw, case_ref), case_ref)
        if "message_id" in raw:  # the header is broker text: show our own row id only
            internal = _internal_message_id(conn, raw["message_id"])
            if internal is None:
                shown.pop("message_id", None)
            else:
                shown["message_id"] = internal
            if str(key) == str(raw["message_id"]):
                key = "" if internal is None else str(internal)
    else:
        shown = _agent_payload(conn, task, _payload(task))
    letter = _by_hand_letter(conn, task)  # R45 (rule 1): a silence letter the program does not re-send
    command = done_command(int(task["id"]), task["kind"], None if case is None else str(case["ref"]),
                           by_hand=letter is not None)
    if letter is not None:
        shown = dict(shown)
        shown.update({"by_hand": True, "letter_ref": str(letter["ref"]), "letter_kind": str(letter["kind"])})
        if not agent and not shown.get("new_address"):
            contact = brokers.pick_contact(conn, str(task["broker_id"] or (case["broker_id"] if case else "")))
            shown["new_address"] = (str(contact["value"]) if contact is not None else
                                    "none on record: run brokers set-contact first, then check it")
    stuck = _stuck_letter(conn, task)
    if stuck is not None:
        others = _other_open_tasks(conn, task)  # R32 (F1): while the person can still act, the first step is not cases close
        # R33: nor without other tasks: the first step is then this task's own retry; R35: also when closing is advised
        # (a real run reached the follow-up step after the case last changed), the line never starts with cases close
        first = (f"python -m brokerrights tasks show {others[0][0]}" if others else
                 f"python -m brokerrights tasks done {task['id']}")
        command = (f"{first}  # "
                   f"{_stuck_advice(conn, task, stuck)}: python -m brokerrights tasks done {task['id']}")
    return {
        "id": int(task["id"]),
        "kind": task["kind"],
        "case": None if case is None else case["ref"],
        "broker_id": task["broker_id"],
        "key": None if agent and task["kind"] == "named_controller" else key,
        "status": task["status"],
        "created_at": task["created_at"],
        "age_days": _age_days(task["created_at"], today),
        "payload": _defang(shown, [] if case is None else classify._subject_values(conn, case["id"])),
        "done_command": command,
    }


def _proof_extension(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    return suffix if suffix in PROOF_EXTENSIONS else "bin"


def _insert_deadline(conn, case_id, request_id, kind, start, due, basis) -> None:
    now = util.utcnow_iso()
    conn.execute(
        "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
        "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (case_id, request_id, kind, start.isoformat(), due.isoformat(), basis, now, now))


def _cancel_open_deadlines(conn, case_id) -> None:
    conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? "
                 "WHERE case_id = ? AND status = 'open'", (util.utcnow_iso(), case_id))


# ---------------------------------------------------------------------------
# Effects of ``tasks done``: one function per task kind
# ---------------------------------------------------------------------------


def _fx_web_form(conn, task, payload, outcome, today) -> dict:
    request_id = payload.get("request_id")
    origin = payload.get("origin")
    if request_id is None or not payload.get("kind") or origin not in ("first_contact", "reply_redirect"):
        raise UsageError(
            f"task {task['id']} names no request (needs request_id, kind and origin in its payload)")
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(request_id),)).fetchone()
    if request is None:
        raise UsageError(f"task {task['id']} names request {request_id}, which does not exist")
    case = _case(conn, request["case_id"])
    task_id = int(task["id"])
    now = util.utcnow_iso()

    if outcome == "not_possible":
        if origin == "reply_redirect":
            return {"note": "form not possible; the original deadline keeps running"}
        conn.execute(
            "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? WHERE id = ?",
            (f"human:{task_id} form not possible", now, int(request["id"])))
        if case is not None and drafting.case_is_open(case):
            followup.close_case(conn, case, stage="closed_by_human",
                                reason=f"form not possible (human:{task_id})")
            _cancel_open_deadlines(conn, int(case["id"]))
        return {"request": request["ref"], "request_state": "cancelled"}

    if case is not None and not drafting.case_is_open(case):
        raise UsageError(f"case {case['ref']} is closed; dismiss the task instead")

    if origin == "first_contact":
        if request["state"] != "form_pending":
            raise UsageError(f"request {request['ref']} is {request['state']}, not form_pending")
        conn.execute(
            "UPDATE requests SET state = 'sent', sent_at = ?, receipt_date = ?, state_reason = ?, "
            "updated_at = ? WHERE id = ?",
            (now, today.isoformat(), f"human:{task_id}", now, int(request["id"])))
        sent = conn.execute("SELECT * FROM requests WHERE id = ?", (int(request["id"]),)).fetchone()
        mailer._open_deadline(conn, sent, today)
        mailer._move_stage(conn, sent, now)
        return {"request": request["ref"], "request_state": "sent",
                "receipt_date": today.isoformat()}

    # origin == "reply_redirect": the request was already sent by email.
    olds = conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND status = 'open' "
        "AND kind IN (?, ?)", (int(request["id"]), *_RESPONSE_KINDS)).fetchall()
    due = clock.response_due(today)
    # A statutory date that passed stays missed (a fact the complaint pack cites); the new
    # open deadline supersedes it, so no held reminder is owed for it (_held_reminder_due).
    for old in olds:
        old_due = _dt.date.fromisoformat(str(old["due_date"])[:10])
        due = max(due, old_due)
        if old["paused_from"] is not None:
            # R43d: a date paused now is worth what it would be had its pause ended today (followup._resumed, the rule of a
            # restart): the days that pause lasted before the form are kept too.  Before R43d only its stored date was
            # kept, so those days were lost.  _kept_date reads the same worth from this row later (its paused_from stays)
            due = max(due, clock.roll_weekend(followup._replaced_value(conn, old, today)))
        # A date still ahead is replaced; one already past is a fact and stays missed (FIX71).  R42f (H2): a PAUSED date
        # neither ended nor was missed, whatever its stored date: it is replaced too (v0.3.1 to R42e wrote it missed)
        conn.execute("UPDATE deadlines SET status = ?, updated_at = ? WHERE id = ?",
                     ("missed" if old_due < today and old["paused_from"] is None else "cancelled", now, int(old["id"])))
    _insert_deadline(conn, int(request["case_id"]), int(request["id"]), "statutory_response",
                     today, due, mailer.DEADLINE_BASIS)
    new = conn.execute("SELECT * FROM deadlines WHERE request_id = ? AND status = 'open' AND kind = 'statutory_response' "
                       "ORDER BY id DESC LIMIT 1", (int(request["id"]),)).fetchone()
    # R42e (G1): while a demand about this request is unanswered (an open more_info task about it, or its ID answer still
    # on its way), the new date is paused from today, as the date it replaces was
    held = followup.hold_form_date(conn, new, today)
    reason = str(request["state_reason"] or "")
    conn.execute("UPDATE requests SET state_reason = ?, updated_at = ? WHERE id = ?",
                 (f"{reason}; resubmitted by form, human:{task_id}", now, int(request["id"])))
    result = {"request": request["ref"], "request_state": request["state"],
              "new_due_date": due.isoformat()}
    if held:
        result["paused_from"] = today.isoformat()  # R42e (G1): the new date waits for that answer
    return result


def _fx_note(conn, task, payload, outcome, today) -> dict:
    return {"note": "recorded; no other change"}


def _fx_more_info(conn, task, payload, outcome, today) -> dict:
    case = _case(conn, task["case_id"])
    if outcome == "declined":
        if case is not None and drafting.case_is_open(case):
            followup._set_case(conn, case, stage="escalation_ready", reason="other")
        # Report the stage the case really has (a refused move leaves it where it was).
        now_case = _case(conn, task["case_id"])
        return {"case_stage": None if now_case is None else now_case["stage"], "reason": "other"}
    return {"deadline": "resumes from today", "resume_on": today.isoformat()}


def _fx_erasure_draft(conn, task, payload, outcome, today) -> dict:
    return {"draft": "discarded; no erasure letter was queued"}


def _resume_after_more_info(conn, task) -> int:
    """Resume the case's paused response deadlines once the task row is ``done``."""
    if task["case_id"] is None or not drafting.case_id_is_open(conn, task["case_id"]):
        return 0  # a closed case moves no deadline (FIX83)
    marks =", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE case_id = ? AND status = 'open' "
        "AND paused_from IS NOT NULL AND kind IN (" + marks + ") ORDER BY id",
        (int(task["case_id"]), *_RESPONSE_KINDS)).fetchall()
    count = 0
    for deadline in rows:
        on = followup._resume_date(conn, deadline)
        if on is not None:
            followup._resume_one(conn, deadline, on)
            count += 1
    return count


def _by_hand_letter(conn, task):
    """R45 (rule 1): the letter a ``new_address`` task is about when that letter exists only because of silence (a
    reminder, or an erasure letter planned on silence; ``followup.silence_letter``), else ``None``.  Read from the letter's
    row each time, so a task an older version opened (a bounce of a reminder, a "moved" reply) is read the same way."""
    if task["kind"] != "new_address" or task["case_id"] is None:
        return None
    ref = str(_payload(task).get("request_ref") or "")
    row = conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?", (int(task["case_id"]), ref)).fetchone()
    if row is None or not followup.silence_letter(conn, row):
        return None
    return followup.resent_letter(conn, row)


def _fx_new_address(conn, task, payload, outcome, today) -> dict:
    case = _case(conn, task["case_id"])
    if case is None:
        raise UsageError(f"task {task['id']} has no case to readdress")
    if outcome == "written_by_hand":  # R45 (rule 1): the person wrote the letter; the program sends nothing
        return {"note": "recorded: you wrote the letter yourself; the program sent nothing and planned nothing"}
    if not drafting.case_is_open(case):
        raise UsageError(f"case {case['ref']} is closed; dismiss the task instead")
    letter = _by_hand_letter(conn, task)
    if letter is not None:
        raise UsageError(
            f"{letter['ref']} ({letter['kind']}) exists only because the broker was silent, so the program does not "
            f"re-send it to a new address. Check the address, write to it yourself, then run: python -m brokerrights "
            f"tasks done {task['id']} --outcome written_by_hand (or python -m brokerrights tasks dismiss {task['id']} "
            "--reason TEXT; health then names the case, H026)")
    broker_id = str(task["broker_id"] or case["broker_id"])
    contact = brokers.pick_contact(conn, broker_id)
    if contact is None:
        raise UsageError(f"{broker_id} has no usable email address; run brokers set-contact first")
    broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (broker_id,)).fetchone()
    request_id = routine.insert_planned(
        conn, case_row=case, broker_row=broker, kind="readdress",
        parent_ref=str(payload.get("request_ref") or ""), contact_id=int(contact["id"]),
        dry=False, state_reason=f"human:{task['id']}")
    if request_id is None:
        return {"note": "a readdress letter for this request was already planned"}
    return {"planned": "readdress", "request_id": request_id}


def _action_for(conn, request_id: int):
    return conn.execute(
        "SELECT action_key FROM actions WHERE request_id = ? AND state IN ('unknown', 'claimed') "
        "ORDER BY created_at DESC LIMIT 1", (request_id,)).fetchone()


def _fx_unknown_outcome(conn, task, payload, outcome, today) -> dict:
    ref = str(payload.get("request_ref") or "")
    request = conn.execute("SELECT * FROM requests WHERE ref = ?", (ref,)).fetchone()
    if request is None:
        raise UsageError(f"task {task['id']} names no request")
    if request["state"] != "send_unknown":
        raise UsageError(f"request {ref} is {request['state']}, not send_unknown")
    task_id = int(task["id"])
    now = util.utcnow_iso()
    action = _action_for(conn, int(request["id"]))

    if outcome == "not_sent":
        # On a closed case the letter is cancelled, never put back in the send queue (FIX83).
        # A held case sends no letter of its own accord either (R24, F3): it is cancelled too.
        held = followup.case_is_held(conn, request["case_id"])
        closed = not drafting.case_id_is_open(conn, request["case_id"])
        stop = closed or held
        conn.execute(
            "UPDATE requests SET state = ?, state_reason = ?, updated_at = ? WHERE id = ?",
            ("cancelled" if stop else "drafted",
             f"human:{task_id} confirmed not sent" + ("; case closed" if closed else "; case on hold" if held else ""),
             now, int(request["id"])))
        if action is not None:
            conn.execute("UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                         "WHERE action_key = ?",
                         (f"human:{task_id} confirmed not sent", now, action["action_key"]))
        result = {"request": ref, "request_state": "cancelled" if stop else "drafted"}
        if held and not closed:
            followup.note_letter_not_sent(conn, request["case_id"])
            result["note"] = (f"{ref} was not sent and is cancelled, because case {_case(conn, request['case_id'])['ref']} is on hold "
                              "(a person corrected a reply class): no letter of this case goes out by itself. "
                              "tasks letter orders an objection_dm or withdraw_consent letter by hand, on an open task of this case "
                              "(its hold task while that is open; when none is open, classify set on a reply of this case opens a "
                              "new hold task). It orders no other kind of letter.")
        return result

    sent_at = str(payload.get("claim_time") or now)
    receipt_date = routine._local_date(sent_at) or today
    case = _case(conn, request["case_id"])
    conn.execute(
        "UPDATE requests SET state = 'sent', sent_at = ?, receipt_date = ?, state_reason = ?, "
        "updated_at = ? WHERE id = ?",
        (sent_at, receipt_date.isoformat(), f"human:{task_id} confirmed sent", now,
         int(request["id"])))
    if action is not None:
        conn.execute("UPDATE actions SET state = 'done', note = ?, updated_at = ? "
                     "WHERE action_key = ?",
                     (f"human:{task_id} confirmed sent", now, action["action_key"]))
    sent = conn.execute("SELECT * FROM requests WHERE id = ?", (int(request["id"]),)).fetchone()
    if case is None or drafting.case_is_open(case):
        mailer._open_deadline(conn, sent, receipt_date)
        mailer._move_stage(conn, sent, now)
    return {"request": ref, "request_state": "sent", "receipt_date": receipt_date.isoformat()}


def _message_row_id(conn, value):
    """The ``messages.id`` a ``review_reply`` payload names (a row id or a Message-ID header)."""
    if isinstance(value, int):
        return value
    row = conn.execute(
        "SELECT id FROM messages WHERE direction = 'in' AND message_id_hdr = ?",
        (str(value),)).fetchone()
    return None if row is None else int(row["id"])


def _internal_message_id(conn, value):
    """The numeric ``messages.id`` for a stored message reference, else ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    # A string is always a Message-ID header (broker text), never a row id: a spoofed
    # ``Message-ID: 2`` must not point at another message's row.
    return _message_row_id(conn, value)


def _is_unauth_bounce(payload) -> bool:
    return payload.get("note") == inbound.UNAUTH_BOUNCE_NOTE


def _fx_review_reply(conn, task, payload, outcome, today) -> dict:
    if outcome == "not_a_bounce":
        return {"note": "not a bounce; nothing applied"}
    if outcome == "bounce_confirmed":
        request = None
        if payload.get("request_id") is not None:
            request = conn.execute("SELECT * FROM requests WHERE id = ?",
                                   (int(payload["request_id"]),)).fetchone()
        if request is None:
            raise UsageError(f"task {task['id']} names no request to mark as bounced")
        inbound.apply_bounce(conn, request, hard=True, source="human")
        return {"request": request["ref"], "request_state": "bounced"}
    message_id = _message_row_id(conn, payload.get("message_id"))
    if message_id is None:
        raise UsageError(f"task {task['id']} names no stored message")
    previous = classify.set_class(conn, message_id, outcome)
    followup.settle_response_rows(conn, today or util.today_local())  # R20-B: the rows read the class just set
    return {"message_id": message_id, "class": outcome, "previous": previous}


_EFFECTS = {
    "web_form": _fx_web_form,
    "verify_link": _fx_note,
    "more_info": _fx_more_info,
    "erasure_draft": _fx_erasure_draft,
    "new_address": _fx_new_address,
    "unknown_outcome": _fx_unknown_outcome,
    "review_reply": _fx_review_reply,
}


def _check_outcome(task, payload, outcome) -> None:
    """Refuse an outcome the task kind does not accept, before anything is written."""
    kind = task["kind"]
    if kind == "review_reply":
        if outcome in _BOUNCE_OUTCOMES:
            if not _is_unauth_bounce(payload):
                raise UsageError(f"--outcome {outcome} only applies to an unauthenticated bounce task")
            return
        if outcome not in classify.CLASSES:
            choices = ", ".join(classify.CLASSES)
            if _is_unauth_bounce(payload):
                choices += ", " + ", ".join(_BOUNCE_OUTCOMES)
            raise UsageError(f"review_reply needs --outcome with a class: {choices}")
        return
    if outcome in _BOUNCE_OUTCOMES:
        raise UsageError(f"--outcome {outcome} only applies to an unauthenticated bounce task")
    allowed = _OUTCOMES.get(kind)
    if allowed is None:
        return
    if outcome is None and kind in _OUTCOME_OPTIONAL:
        return
    if outcome not in allowed:
        raise UsageError(f"{kind} needs --outcome {'|'.join(allowed)}")


def _close(conn, task_id: int, decision: dict, now: str) -> None:
    conn.execute(
        "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? WHERE id = ?",
        (util.canonical_json(decision), now, task_id))


def done(conn, task_id: int, *, outcome=None, proof=None, confirmation=None, today=None, date=None) -> dict:
    """Close one open task and apply its effect; the caller has passed the human gate.

    R44: *date* (``--date YYYY-MM-DD``) is the response date a person enters on a ``confirm_date`` task with ``--outcome
    corrected``; any other task kind refuses it.  This function is the only route that confirms a date
    (``followup.confirm_date``), and ``cmd_tasks_done`` reaches it only after ``safety.require_human``."""
    today = today or util.today_local()
    outcome = (outcome or "").strip() or None
    confirmation = (confirmation or "").strip() or None
    proof_path = None if not proof else Path(proof)
    proof_bytes = None
    if proof_path is not None:
        try:
            proof_bytes = proof_path.read_bytes()
        except OSError as exc:
            raise UsageError(f"cannot read the proof file: {exc.strerror or exc}") from exc

    with db.transaction(conn):
        task = _open_row(conn, task_id)
        _refuse_stuck(conn, task)  # R29 T3: done
        payload = _payload(task)
        _check_outcome(task, payload, outcome)
        if date is not None and task["kind"] != "confirm_date":
            raise UsageError("--date only applies to a confirm_date task")
        now = util.utcnow_iso()
        # R42b: a date v0.3.1 to v0.4.1 restarted under this task is paused again first, so it restarts from today
        followup.repause_early_restart(conn, task)
        # Close first: the more_info resume looks at which tasks are still open.
        _close(conn, task_id, {"outcome": outcome}, now)
        if task["kind"] == "confirm_date":  # R44: the person confirms or corrects a date a pause or a web form changed
            effect = followup.confirm_date(conn, task, outcome, date, today)
        else:
            effect = _EFFECTS.get(task["kind"], _fx_note)(conn, task, payload, outcome, today)
        if task["kind"] == "more_info" and outcome == "answered_by_human":
            effect["deadlines_resumed"] = _resume_after_more_info(conn, task)

        decision = {"outcome": outcome, "effect": effect}
        if proof_bytes is not None or confirmation:
            seq = receipts.store(
                conn, "form_proof", proof_bytes,
                {"task_id": task_id, "kind": task["kind"], "broker_id": task["broker_id"],
                 "outcome": outcome, "confirmation": confirmation},
                ref_table="human_tasks", ref_id=task_id,
                ext="bin" if proof_path is None else _proof_extension(proof_path))
            decision["proof_receipt"] = seq
        if confirmation:
            decision["confirmation"] = confirmation
        receipts.store(
            conn, "human_decision", None,
            {"decision": "tasks_done", "task_id": task_id, "kind": task["kind"],
             "outcome": outcome},
            ref_table="human_tasks", ref_id=task_id)
        _close(conn, task_id, decision, now)
    return {"id": task_id, "kind": task["kind"], "status": "done", "outcome": outcome,
            "effect": effect}


def dismiss(conn, task_id: int, reason: str) -> dict:
    """Close one open task without an effect; the caller has passed the human gate."""
    reason = (reason or "").strip()
    if not reason:
        raise UsageError("tasks dismiss needs --reason TEXT")
    with db.transaction(conn):
        task = _open_row(conn, task_id)
        _refuse_stuck(conn, task)  # R29 T3: dismiss
        # R42b: a date v0.3.1 to v0.4.1 restarted under this task is paused again first, as in any home (H024 names it)
        followup.repause_early_restart(conn, task)
        conn.execute(
            "UPDATE human_tasks SET status = 'dismissed', decision_json = ?, done_at = ? "
            "WHERE id = ?",
            (util.canonical_json({"reason": reason}), util.utcnow_iso(), task_id))
        receipts.store(
            conn, "human_decision", None,
            {"decision": "tasks_dismiss", "task_id": task_id, "kind": task["kind"],
             "reason": reason},
            ref_table="human_tasks", ref_id=task_id)
    return {"id": task_id, "kind": task["kind"], "status": "dismissed", "reason": reason}


def letter(conn, task_id: int, kind: str) -> dict:
    """Plan an ``objection_dm`` or ``withdraw_consent`` letter for a task's case."""
    if kind not in LETTER_KINDS:
        raise UsageError(f"tasks letter --kind must be one of: {', '.join(LETTER_KINDS)}")
    with db.transaction(conn):
        task = _open_row(conn, task_id)
        case = _case(conn, task["case_id"])
        if case is None:
            raise UsageError(f"task {task_id} has no case to write to")
        if not drafting.case_is_open(case):
            raise UsageError(f"case {case['ref']} is closed; no {kind} letter will be sent. "
                             "Dismiss the task instead")
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)).fetchone()
        contact = brokers.pick_contact(conn, str(case["broker_id"]))
        if contact is None:
            raise UsageError(f"{case['broker_id']} has no usable email address; "
                             "run brokers set-contact first")
        request_id = routine.insert_planned(
            conn, case_row=case, broker_row=broker, kind=kind,
            parent_ref=str(_payload(task).get("request_ref") or ""),
            contact_id=int(contact["id"]), dry=False, state_reason=f"human:{task_id}")
        if request_id is None:
            raise UsageError(f"a {kind} letter for case {case['ref']} is already planned")
        ref = conn.execute("SELECT ref FROM requests WHERE id = ?", (request_id,)).fetchone()["ref"]
        receipts.store(
            conn, "human_decision", None,
            {"decision": "tasks_letter", "task_id": task_id, "kind": kind, "request_ref": ref},
            ref_table="human_tasks", ref_id=task_id)
    return {"id": task_id, "letter": kind, "request_ref": ref, "case": case["ref"]}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_tasks_list(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        sql, params = "SELECT * FROM human_tasks WHERE status = 'open'", ()
        if getattr(args, "kind", None):
            sql, params = sql + " AND kind = ?", (args.kind,)
        today = util.today_local()
        tasks = [_task_summary(conn, row, today)
                 for row in conn.execute(sql + " ORDER BY id", params).fetchall()]
    finally:
        conn.close()
    data = {"tasks": tasks, "open": len(tasks)}
    if not cli._wants_json(args):
        for item in tasks:
            print(f"{item['id']}  {item['kind']}  {item['case'] or '-'}  "
                  f"{item['broker_id'] or '-'}  {item['age_days']}d")
            print(f"    close: {item['done_command']}")
    return data


def cmd_tasks_show(args) -> dict:
    from . import cli

    full = bool(getattr(args, "full_links", False))
    if full:
        safety.require_human(f"tasks show {args.id} --full-links", f"SHOW {args.id}")
    conn = _connect()
    try:
        task = conn.execute("SELECT * FROM human_tasks WHERE id = ?", (int(args.id),)).fetchone()
        if task is None:
            raise UsageError(f"no task {args.id}")
        data = _task_summary(conn, task, util.today_local())
        if full:
            data["full_links"] = [str(link["url_full"]) for link in _payload(task).get("links", [])
                                  if isinstance(link, dict) and link.get("url_full")]
        message_id = _payload(task).get("message_id")
        if (full or not replysafety.agent_mode()) and message_id is not None:
            data["reply"] = followup.reply_view(conn, _internal_message_id(conn, message_id))
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"{data['id']}  {data['kind']}  {data['case'] or '-'}  {data['status']}")
        print(json.dumps(data["payload"], indent=2, sort_keys=True))
        for url in data.get("full_links", []):
            print(f"full link: {url}")
        view = data.get("reply")
        if view:
            for key in ("from", "subject", "text"):
                print(f"reply {key}: {view[key]}")
            for link in view["links"]:
                print(f"reply link ({link['verdict']}): {link['url']}")
            for att in view["attachments"]:
                print(f"reply attachment: {att['filename']} {att['content_type']} {att['size']} bytes")
        print(f"close: {data['done_command']}")
    return data


def cmd_tasks_done(args) -> dict:
    from . import cli

    safety.require_human(f"tasks done {args.id}", f"DONE {args.id}")
    day = None
    if getattr(args, "date", None):  # R44: the response date a person enters on a confirm_date task
        try:
            day = _dt.date.fromisoformat(str(args.date))
        except ValueError as exc:
            raise UsageError(f"--date needs a date as YYYY-MM-DD, not {args.date!r}") from exc
    conn = _connect()
    try:
        data = done(conn, int(args.id), outcome=args.outcome, proof=args.proof,
                    confirmation=args.confirmation, date=day)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"task {data['id']} ({data['kind']}) done")
        note = (data.get("effect") or {}).get("note")
        if note:  # R25, N6: what a person must know is not only in --json
            print(note)
    return data


def cmd_tasks_dismiss(args) -> dict:
    from . import cli

    safety.require_human(f"tasks dismiss {args.id}", f"DISMISS {args.id}")
    conn = _connect()
    try:
        data = dismiss(conn, int(args.id), args.reason)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"task {data['id']} ({data['kind']}) dismissed")
    return data


def cmd_tasks_letter(args) -> dict:
    from . import cli

    safety.require_human(f"tasks letter {args.id}", f"LETTER {args.id}")
    conn = _connect()
    try:
        data = letter(conn, int(args.id), args.kind)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"task {data['id']}: {data['letter']} planned as {data['request_ref']}")
        print(f"close the task when you are done: tasks done {data['id']} or tasks dismiss {data['id']}")
    return data


def register(subparsers) -> None:
    """Register the ``tasks`` command group (PLAN.md WP14a)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser("tasks", help="the human task queue", parents=[common])
    sub = parser.add_subparsers(dest="tasks_command", metavar="SUBCOMMAND")

    leaf = sub.add_parser("list", help="list open tasks", parents=[common])
    leaf.add_argument("--kind", metavar="K", default=None)
    leaf.set_defaults(func=cmd_tasks_list, command="tasks list")

    leaf = sub.add_parser("show", help="show one task; --full-links is human only",
                          parents=[common])
    leaf.add_argument("id", type=int, metavar="ID")
    leaf.add_argument("--full-links", action="store_true", dest="full_links",
                      help="same as the person's terminal view of the real reply; asks for the typed phrase")
    leaf.set_defaults(func=cmd_tasks_show, command="tasks show")

    leaf = sub.add_parser("done", help="close a task and apply its effect (human only)",
                          parents=[common])
    leaf.add_argument("id", type=int, metavar="ID")
    leaf.add_argument("--proof", metavar="FILE", default=None)
    leaf.add_argument("--confirmation", metavar="TEXT", default=None)
    leaf.add_argument("--outcome", metavar="OUTCOME", default=None)
    leaf.add_argument("--date", metavar="YYYY-MM-DD", default=None,
                      help="confirm_date with --outcome corrected: the right response date")  # R44
    leaf.set_defaults(func=cmd_tasks_done, command="tasks done")

    leaf = sub.add_parser("dismiss", help="close a task without effect (human only)",
                          parents=[common])
    leaf.add_argument("id", type=int, metavar="ID")
    leaf.add_argument("--reason", metavar="TEXT", required=True)
    leaf.set_defaults(func=cmd_tasks_dismiss, command="tasks dismiss")

    leaf = sub.add_parser("letter", help="plan an objection or consent-withdrawal letter (human only)",
                          parents=[common])
    leaf.add_argument("id", type=int, metavar="ID")
    leaf.add_argument("--kind", choices=LETTER_KINDS, required=True)
    leaf.set_defaults(func=cmd_tasks_letter, command="tasks letter")


__all__ = ["LETTER_KINDS", "PROOF_EXTENSIONS", "done", "done_command", "dismiss", "letter",
           "open_task", "register"]
