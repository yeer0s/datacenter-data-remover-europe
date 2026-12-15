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

from . import (brokers, classify, clock, db, drafting, followup, inbound, mailer, receipts, replysafety,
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
    "new_address": ("readdress",),
    "unknown_outcome": ("was_sent", "not_sent"),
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


def done_command(task_id: int, kind: str, case_ref: str | None = None) -> str:
    """The exact command a human runs to close a task (shown by the pages)."""
    if kind == "erasure_draft":
        release = f"python -m brokerrights cases release-erasure {case_ref or '<case-ref>'}"
        return (f"{release}  # sends the draft; to discard it instead: "
                f"python -m brokerrights tasks done {task_id} --outcome discarded")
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
_BROKER_TEXT_KEYS = ("excerpt", "attachments", "transcript", "domain", "links", "unsafe_links")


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
        "done_command": done_command(int(task["id"]), task["kind"],
                                     None if case is None else str(case["ref"])),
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
        # A date still ahead is replaced; one already past is a fact and stays missed (FIX71).
        conn.execute("UPDATE deadlines SET status = ?, updated_at = ? WHERE id = ?",
                     ("missed" if old_due < today else "cancelled", now, int(old["id"])))
    _insert_deadline(conn, int(request["case_id"]), int(request["id"]), "statutory_response",
                     today, due, mailer.DEADLINE_BASIS)
    reason = str(request["state_reason"] or "")
    conn.execute("UPDATE requests SET state_reason = ?, updated_at = ? WHERE id = ?",
                 (f"{reason}; resubmitted by form, human:{task_id}", now, int(request["id"])))
    return {"request": request["ref"], "request_state": request["state"],
            "new_due_date": due.isoformat()}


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


def _fx_new_address(conn, task, payload, outcome, today) -> dict:
    case = _case(conn, task["case_id"])
    if case is None:
        raise UsageError(f"task {task['id']} has no case to readdress")
    if not drafting.case_is_open(case):
        raise UsageError(f"case {case['ref']} is closed; dismiss the task instead")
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
        closed = not drafting.case_id_is_open(conn, request["case_id"])
        conn.execute(
            "UPDATE requests SET state = ?, state_reason = ?, updated_at = ? WHERE id = ?",
            ("cancelled" if closed else "drafted",
             f"human:{task_id} confirmed not sent" + ("; case closed" if closed else ""),
             now, int(request["id"])))
        if action is not None:
            conn.execute("UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                         "WHERE action_key = ?",
                         (f"human:{task_id} confirmed not sent", now, action["action_key"]))
        return {"request": ref, "request_state": "cancelled" if closed else "drafted"}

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


def done(conn, task_id: int, *, outcome=None, proof=None, confirmation=None, today=None) -> dict:
    """Close one open task and apply its effect; the caller has passed the human gate."""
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
        payload = _payload(task)
        _check_outcome(task, payload, outcome)
        now = util.utcnow_iso()
        # Close first: the more_info resume looks at which tasks are still open.
        _close(conn, task_id, {"outcome": outcome}, now)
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
    conn = _connect()
    try:
        data = done(conn, int(args.id), outcome=args.outcome, proof=args.proof,
                    confirmation=args.confirmation)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"task {data['id']} ({data['kind']}) done")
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
