"""The follow-up engine: replies and passing time become cases, letters and tasks.

The first half (PLAN.md WP13a) is :func:`handle_messages` and the effect table
:data:`EFFECTS`.  The second half (WP13b) is :func:`handle_time` (resume,
reminder, escalation, re-scan), :func:`step`, the post hooks, the ``status``
provider and the ``cases`` / ``incidents`` commands.

``handle_messages`` takes every inbound message that has a class, a linked case
and no ``handled_at`` and applies the effect of its class.  Each message is one
transaction: the case change, the incident, the deadline change, the human task
and the planned request either all happen or none does.

Two rules shape everything here:

* **A message under review has no effect** (M11).  It only opens a
  ``review_reply`` task and keeps ``handled_at`` NULL.  The human resolves it
  with ``classify set``, which clears ``needs_review``; the next run then sees
  ``handled_at IS NULL AND needs_review = 0`` and applies the effect.
* **Clock decisions use our own ingest date** (N22): the *message date* is the
  local date of ``messages.received_at``; the broker-controlled ``Date`` header
  is never read.

Letters are created only through :func:`brokerrights.routine.insert_planned`,
always with a string constant for ``kind``.
"""

from __future__ import annotations

import datetime as _dt
import importlib
import json
import logging
import re
from pathlib import Path

from . import (authorities, brokers, classify, clock, config, db, drafting, normalise, paths, receipts,
               replysafety, routine, safety, util)
from .errors import UsageError

logger = logging.getLogger(__name__)

#: ``task_key`` prefix of the human task that holds a drafted, unreleased erasure letter.
_DRAFT_KEY = "erasure_draft:"
_DISCARD_NOTE = "setting turned off; draft discarded"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_HOST_RE = re.compile(r"\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}\b")
#: Names that look like hosts but are file names ("export.csv").
_FILE_SUFFIXES = {
    "csv", "pdf", "zip", "json", "txt", "doc", "docx", "xls", "xlsx", "xml", "html", "htm",
    "png", "jpg", "jpeg", "gif", "gz", "tar", "rtf", "odt", "ods", "eml", "log", "md",
}
_RESPONSE_KINDS = ("statutory_response", "extended_response")
_ANSWERED = "the request was answered"  # the reason ``silence_verdict`` gives for a met or late-answered date
_CASE_WIDE = ("refused", "no_data", "erasure_confirmed")  # replies that settle the whole case, on whichever letter (R18-B)

MORE_INFO_NOTE = (
    "The broker asks for more details. You may consider sending only what it needs to find "
    "your records. Do not send more data than needed: a broker may not ask for extra data "
    "beyond what is necessary to identify you (E09)."
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _date(value) -> _dt.date | None:
    if not value:
        return None
    try:
        return _dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _instant(value) -> _dt.datetime | None:
    """R43c (2): a stored ISO-8601 stamp as an aware UTC datetime (a stamp with no zone is read as UTC), or ``None`` if
    it cannot be read (as ``tasks._instant``, which this module cannot import)."""
    try:
        when = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=_dt.timezone.utc) if when.tzinfo is None else when.astimezone(_dt.timezone.utc)


def _json_list(value) -> list:
    try:
        data = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _broker_domains(broker) -> set[str]:
    if broker is None:
        return set()
    return {str(d).lower().rstrip(".") for d in _json_list(broker["domains_json"]) if d}


def _set_case(conn, case, *, stage=None, reason=None, human_filed=False, human_closed=False) -> bool:
    """The one writer of ``cases.stage`` and ``stage_reason`` (FIX69); a closed stage stamps ``closed_at``.

    Refuses every move of a case that is already closed (``closed_*`` or ``complaint_filed``,
    the one :func:`drafting.case_is_open` predicate), read from the database and not from the
    caller's possibly stale row: a closed case never moves.  A note on a closed case (reason
    only, e.g. a re-scan skip) is still written.  Returns whether it wrote.

    The one exception: ``human_filed=True``, passed only by ``complaint mark-filed``, lets a
    person's recorded filing move a closed case to ``complaint_filed`` (a true fact the person
    states; the guard stops the engine, never the person).  It allows no other stage.
    ``human_closed=True``, passed only by ``cases close``, lets the person close a filed case
    (``complaint_filed`` to ``closed_by_human``); a ``closed_*`` case never moves.
    """
    current = conn.execute("SELECT stage FROM cases WHERE id = ?", (int(case["id"]),)).fetchone()
    if current is None:
        return False
    if stage is None and current["stage"] == "escalation_ready":
        reason = None  # a note never overwrites the escalation reason, so it never makes a pack (FIX87)
    if stage is not None and not drafting.case_is_open(current):
        if not ((human_filed and stage == "complaint_filed")
                or (human_closed and stage == "closed_by_human"
                    and current["stage"] == "complaint_filed")):
            return False
    now = util.utcnow_iso()
    sets, args = ["updated_at = ?"], [now]
    if stage is not None:
        sets.append("stage = ?")
        args.append(stage)
        if stage.startswith("closed"):
            sets.append("closed_at = ?")
            args.append(now)
    if reason is not None:
        sets.append("stage_reason = ?")
        args.append(reason)
    args.append(int(case["id"]))
    conn.execute("UPDATE cases SET " + ", ".join(sets) + " WHERE id = ?", args)
    return True


#: Request states that are still waiting to go out; closing a case cancels them (FIX63).
PENDING_STATES = ("planned", "drafted", "failed")


def close_case(conn, case, *, stage, reason, cancel_reason=None, human_filed=False,
               human_closed=False) -> int:
    """The one routine every path that ends a case runs (FIX63): set the stage, then cancel
    every request still waiting to go out (planned, drafted, failed, and a released erasure
    draft, which is a drafted request).  ``complaint_filed`` counts as closed for sending:
    nothing automatic goes to a broker once a complaint is filed.  Returns how many requests
    were cancelled.  Deadlines stay with the caller, which knows whether they were met or not.
    """
    if not _set_case(conn, case, stage=stage, reason=reason, human_filed=human_filed,
                     human_closed=human_closed):
        return 0  # already closed: a closed case never moves, and its letters were cancelled then
    return conn.execute(
        "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? "
        "WHERE case_id = ? AND state IN ('planned', 'drafted', 'failed')",
        (cancel_reason or f"cancelled: case closed ({stage})", util.utcnow_iso(),
         int(case["id"]))).rowcount


def _incident(conn, case, kind, message_id, detail, source="reply") -> None:
    conn.execute(
        "INSERT INTO incidents (subject_id, broker_id, case_id, kind, source, message_id, "
        "detail_json, opened_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (int(case["subject_id"]), str(case["broker_id"]), int(case["id"]), kind, source,
         message_id, util.canonical_json(detail), util.utcnow_iso()),
    )


def _erasure_not_silence_driven(conn, case, parent_ref) -> None:
    """Mark the silence behind an erasure letter as no longer its only ground (FIX82).

    A reply that holds data, or a person releasing the letter, justifies it on its own, so the
    send gate must not cancel it as a silence letter.
    """
    for row in conn.execute(
            "SELECT id, detail_json FROM incidents WHERE case_id = ? AND kind = 'silence'",
            (int(case["id"]),)).fetchall():
        detail = json.loads(row["detail_json"] or "{}")
        if detail.get("request_ref") == parent_ref and not detail.get("data_driven"):
            detail["data_driven"] = True
            conn.execute("UPDATE incidents SET detail_json = ? WHERE id = ?",
                         (util.canonical_json(detail), int(row["id"])))


def _open_task(conn, kind, case, key, payload) -> None:
    """Insert one open human task; a second open task with the same key is ignored."""
    conn.execute(
        "INSERT OR IGNORE INTO human_tasks "
        "(kind, case_id, broker_id, task_key, payload_json, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (kind, int(case["id"]), str(case["broker_id"]), str(key),
         util.canonical_json(payload), util.utcnow_iso()),
    )


def _deadline_met(conn, deadline) -> None:
    conn.execute(
        "UPDATE deadlines SET status = 'met', updated_at = ? WHERE id = ?",
        (util.utcnow_iso(), int(deadline["id"])),
    )


def _pause(conn, deadline, on: _dt.date) -> None:
    row = dict(deadline)
    clock.pause(row, on)
    conn.execute(
        "UPDATE deadlines SET paused_from = ?, updated_at = ? WHERE id = ?",
        (row["paused_from"], util.utcnow_iso(), int(deadline["id"])),
    )


def _insert_deadline(conn, case, request, kind, start, due, basis, *, paused_from=None,
                     paused_days=0) -> None:
    now = util.utcnow_iso()
    conn.execute(
        "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
        "paused_from, paused_days, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (int(case["id"]), None if request is None else int(request["id"]), kind,
         start.isoformat(), due.isoformat(), basis, paused_from, paused_days, now, now),
    )


def _rescan_deadline(ctx, case, request) -> None:
    """Open the ``rescan_due`` deadline after a closed case (D26)."""
    months = int((ctx.cfg.get("routine") or {}).get("rescan_after_months", 0) or 0)
    if months <= 0:
        return
    due = clock.add_months(ctx.today, months)
    _insert_deadline(ctx.conn, case, request, "rescan_due", ctx.today, due, "D26")


def _contact_or_task(conn, case, broker, parent_ref):
    """The contact a letter goes to, or ``None`` after marking the case ``needs_address``.

    ``None`` too, and nothing marked, for a HELD case: it sends no letter by itself (R23)."""
    if case_is_held(conn, case["id"]):
        return None
    contact = brokers.pick_contact(conn, str(broker["id"]))
    if contact is None:
        _set_case(conn, case, stage="needs_address", reason="no usable address for a letter")
        _open_task(conn, "new_address", case, parent_ref,
                   {"request_ref": parent_ref, "reason": "no active address on the broker's domains"})
    return contact


def _links(row, subject_values=()) -> tuple[list, list]:
    """Split a message's links into ``same_site`` ones and defanged unsafe ones.

    The agent sees scheme, host and a clean path only (no query, no fragment, no name or
    email).  The real address rides in ``url_full`` for the person's own view.
    """
    safe, unsafe = [], []
    for link in _json_list(row["links_json"]):
        if not isinstance(link, dict):
            continue
        source = str(link.get("url") or link.get("url_defanged") or "")
        view, hidden = replysafety.agent_view(
            source, subject_values, bool(link.get("injection") or link.get("path_hidden")))
        if link.get("verdict") == "same_site":
            entry = {"url_defanged": view, "host": link.get("host"), "path_hidden": hidden}
            if link.get("url"):
                entry["url_full"] = str(link["url"])
            safe.append(entry)
        else:
            unsafe.append({"text": view, "warning": "unsafe link: shown as text, never opened"})
    return safe, unsafe


def _request_by_date(conn, case_id, received_at):
    """The request an unlinked reply answers: the latest one sent before it arrived (FIX81).

    The same rule as ``_substantive_replies``: a reply cannot answer a request sent after it was
    received. Requests with no ``sent_at`` (never sent) are used only when none was sent at all.
    A reply stamped in the same second a letter left does not answer that letter (F3); it belongs to
    the latest letter sent strictly before (m1, as on 9a48e5a), or to nobody when there is none.
    """
    row = conn.execute(
        "SELECT * FROM requests WHERE case_id = ? AND sent_at IS NOT NULL AND sent_at < ? "
        "ORDER BY sent_at DESC, id DESC LIMIT 1", (case_id, str(received_at))).fetchone()
    if row is None and conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND sent_at IS NOT NULL",
            (case_id,)).fetchone() is None:
        row = conn.execute(
            "SELECT * FROM requests WHERE case_id = ? "
            "ORDER BY (state = 'sent') DESC, id DESC LIMIT 1", (case_id,)).fetchone()
    return row


def _reply_request(conn, case_id, row):
    """The request a reply answers: the one its In-Reply-To chain names, else the latest sent before it (E2).

    The one attribution rule: the effects (``_Msg``) and the deadline outcome behind the complaint
    text (``_substantive_replies``) both call it, so they never credit a reply to different letters.
    A link made by reference or domain is a guess of the matcher, so it is attributed by date.
    """
    if row["request_id"] is not None and row["match_method"] == "in_reply_to":
        linked = conn.execute("SELECT * FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
        if linked is not None:
            return linked
    return _request_by_date(conn, int(case_id), row["received_at"])


class _Msg:
    """One message being handled, with the rows around it."""

    def __init__(self, ctx, row, case):
        self.ctx = ctx
        self.conn = ctx.conn
        self.row = row
        self.id = int(row["id"])
        self.cls = row["classification"]
        self.case = case
        self.broker = self.conn.execute(
            "SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)
        ).fetchone()
        self.date = routine._local_date(row["received_at"]) or ctx.today
        self.request = self._request()
        self.ref = "" if self.request is None else str(self.request["ref"])
        self._text = None

    def _request(self):
        return _reply_request(self.conn, int(self.case["id"]), self.row)

    @property
    def text(self) -> str:
        """The stripped reply text (untrusted: only parsed for addresses and domains)."""
        if self._text is None:
            prepared = classify._prepare_message(self.conn, self.row)
            self._text = "" if prepared is None else prepared.text
        return self._text

    def deadline(self, kinds=_RESPONSE_KINDS):
        """The open response deadline of the request this message replies to."""
        marks = ", ".join("?" for _ in kinds)
        sql = ("SELECT * FROM deadlines WHERE case_id = ? AND status = 'open' AND kind IN ("
               + marks + ")")
        args = [int(self.case["id"]), *kinds]
        if self.request is not None:
            return self.conn.execute(
                sql + " AND request_id = ? ORDER BY id DESC LIMIT 1",
                (*args, int(self.request["id"]))).fetchone()
        if self.conn.execute("SELECT 1 FROM requests WHERE case_id = ?",
                             (int(self.case["id"]),)).fetchone() is not None:
            return None  # a reply that arrived before any request left answers none of them
        return self.conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()


# ---------------------------------------------------------------------------
# Effects, one per class (PLAN.md WP13 table)
# ---------------------------------------------------------------------------


def _fx_note(ctx, m) -> None:
    _set_case(m.conn, m.case, reason=f"reply: {m.cls} (message {m.id})")


def _fx_extension(ctx, m) -> None:
    deadline = m.deadline(("statutory_response",))
    receipt = None if m.request is None else _date(m.request["receipt_date"])
    # A notice received in time but reviewed after the date was recorded missed still counts
    # (FIX68): the missed row stays missed on its own date, the extension stands beside it.
    missed = None
    if deadline is None and m.request is not None:
        missed = m.conn.execute(
            "SELECT * FROM deadlines WHERE request_id = ? AND kind = 'statutory_response' "
            "AND status = 'missed' ORDER BY id DESC LIMIT 1", (int(m.request["id"]),)).fetchone()
        deadline = missed
    if deadline is None or receipt is None:
        _set_case(m.conn, m.case, reason="extension notice not applied: no open statutory deadline")
        return
    paused = int(deadline["paused_days"] or 0)
    if not clock.extension_valid(receipt, m.date, paused):
        _set_case(m.conn, m.case, reason="extension notice late")
        return
    if missed is None:
        m.conn.execute(
            "UPDATE deadlines SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (util.utcnow_iso(), int(deadline["id"])))
    extended_due = clock.extended_due(receipt, paused)
    _insert_deadline(
        m.conn, m.case, m.request, "extended_response", receipt,
        extended_due, "L03;E05",
        paused_from=deadline["paused_from"], paused_days=paused)
    _cancel_reminders(m.conn, m.case, m.request, extended_due)
    _supersede_silence(m.conn, m.case, m.request, extended_due)
    _set_case(m.conn, m.case, reason="extension notice accepted")


def _supersede_silence(conn, case, request, extended_due) -> None:
    """Replay a silence escalation that an extension notice, reviewed late, answers (FIX98).

    A late review equals a timely review: the case ends in the state it would have had if the
    notice had been reviewed the day it arrived, except that what was already SENT and what a
    PERSON did (released, filed, closed) stays.  It applies only to the request whose silence was
    escalated (an access extension never withdraws an erasure silence).  The unsent silence
    erasure and its draft task are withdrawn together; the sent reminder's window is open again,
    dated from the extended date; a ready pack is closed and its filing task dismissed.
    """
    case_id = int(case["id"])
    row = conn.execute("SELECT stage, stage_reason FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None or request is None or not _case_open(_case_row(conn, case_id)):
        return
    root_ref = _chain_root_ref(conn, request)
    silences = [json.loads(r["detail_json"] or "{}") for r in conn.execute(
        "SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence'",
        (case_id,)).fetchall()]
    mine = [d for d in silences if d.get("request_ref") == root_ref
            and d.get("reason") in ("silence_access", "silence_erasure")]
    if not mine:
        return  # the extension belongs to another request than the one whose silence escalated
    reasons = sorted({d["reason"] for d in mine})
    now = util.utcnow_iso()
    for reason in reasons:  # only the ready pack: a pack the person filed stays
        conn.execute("UPDATE complaints SET status = 'closed' WHERE case_id = ? AND reason = ? "
                     "AND status = 'ready'", (case_id, reason))
        conn.execute("UPDATE human_tasks SET status = 'dismissed', done_at = ? WHERE kind = "
                     "'complaint_filing' AND case_id = ? AND task_key = ? AND status = 'open'",
                     (now, case_id, reason))
    if any(not d.get("data_driven") for d in mine):  # silence is still the only ground
        conn.execute(
            "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? "
            "WHERE case_id = ? AND kind = 'erasure_objection' "
            "AND state IN ('planned', 'drafted', 'failed')",
            (f"send gate: an extension notice moved the response date to "
             f"{extended_due.isoformat()}", now, case_id))
        decision = util.canonical_json({
            "decision": "draft_discarded",
            "note": "an extension notice withdrew the silence; draft discarded"})
        conn.execute(
            "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
            "WHERE case_id = ? AND kind = 'erasure_draft' AND status = 'open' "
            "AND task_key LIKE ?", (decision, now, case_id, _DRAFT_KEY + "%"))
    due = (extended_due + _dt.timedelta(days=_REMINDER_GRACE_DAYS)).isoformat()
    for reminder in conn.execute(
            "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' AND state = 'sent'",
            (case_id,)).fetchall():
        if _chain_root_ref(conn, reminder) == root_ref:
            conn.execute(
                "UPDATE deadlines SET status = 'open', due_date = ?, updated_at = ? "
                "WHERE request_id = ? AND kind = 'reminder_window' AND status = 'missed'",
                (due, now, int(reminder["id"])))
    if row["stage"] != "escalation_ready" or row["stage_reason"] not in reasons:
        return  # another silence still holds the case
    erased = conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                          "AND state = 'sent'", (case_id,)).fetchone() is not None
    _set_case(conn, case, stage="erasure_sent" if erased or "silence_erasure" in reasons
              else "access_sent")


def _chain_end(conn, root):
    """The last day any live date of *root*'s chain reaches (a response date or a reminder window), or None.

    R44d (2): once a person confirmed or corrected the chain's date (``confirmed_row``), that row alone is the chain's
    response date: a later row of another letter of the chain (a readdress letter's own date) does not stretch it."""
    rows = _chain_response_rows(conn, root)
    pinned = [row for row in rows if confirmed_row(conn, row)]
    dates = [_date(row["due_date"]) for row in (pinned or rows)]
    for reminder in conn.execute("SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder'",
                                 (int(root["case_id"]),)).fetchall():
        if _chain_root(conn, reminder)["id"] == root["id"]:
            dates += [_date(row["due_date"]) for row in conn.execute(
                "SELECT due_date FROM deadlines WHERE request_id = ? AND kind = 'reminder_window' "
                "AND status != 'cancelled'", (int(reminder["id"]),))]
    dates = [day for day in dates if day is not None]
    return max(dates) if dates else None


def _arrived_before(at, left) -> bool:
    """The one boundary of a reply and a letter (R19, 4a): a reply recorded at or before the second *left* was in hand
    when the letter went, so the tie belongs to the earlier request; *left* None is a letter that has not left, and
    every reply so far is before it.  "After" is its complement (``not _arrived_before``) wherever it is read."""
    return left is None or str(at) <= str(left)


def _after_first_letter(root, at) -> bool:
    """The one ground of a reply against a silence (R19-3): it came after the chain's first letter left (*root*)."""
    return bool(root["sent_at"]) and not _arrived_before(at, root["sent_at"])


def _case_wide_reply_in_time(conn, case_id, root, also=()) -> bool:
    """True when a reply that settles the whole case reached it after *root* was sent, by the chain's last day (R18-B).

    A refusal, a "we hold nothing" and an "erased" answer the matter, whichever letter of the case they are threaded
    on, so the silence of a chain they came in time for is no silence: this is the one ground that the arrival
    (``silence_verdict``) and the late review (``_withdraw_silence_pack``) both read.  *also* adds the reply being
    reviewed now (its ``received_at`` values).
    """
    end, sent = _chain_end(conn, root), root["sent_at"]
    if end is None or not sent:
        return False
    marks = ", ".join("?" for _ in _CASE_WIDE)
    received = [row["received_at"] for row in conn.execute(
        "SELECT received_at FROM messages WHERE direction = 'in' AND case_id = ? AND needs_review = 0 "
        "AND classification IN (" + marks + ")", (case_id, *_CASE_WIDE))] + list(also)
    return any(_after_first_letter(root, at) and routine._local_date(at) is not None and routine._local_date(at) <= end
               for at in received)


def _withdraw_silence_pack(conn, case, access, received_at, across=False) -> None:
    """A reply that was in time, reviewed after the silence escalated, withdraws that silence's ready pack (FIX97, FIX114).

    The pack says "no substantive reply by the date"; a reply received on or before a response date of the
    chain (statutory or extended) or before the end of the window after its reminder (R15-A) makes that untrue,
    so it is closed and its filing task dismissed, as a review on arrival would have left it.  Each date is read
    by ``deadline_outcome``, the one attribution.  A pack the person filed, and any letter already sent, stay.
    *access* is the chain root: an access letter's silence is ``silence_access``, any other root's ``silence_erasure``
    (as ``_escalate`` names it), so a reply to the erasure letter withdraws the erasure silence (R17-2).  With *across*
    (R18-B) a reply that settles the whole case also withdraws the pack of a chain it was not threaded on; and a reply
    that reached the case on or before the day the silence escalated withdraws it however late it came (R18-C2): the
    escalation run on arrival would have read it and made no pack.
    """
    case_id = int(case["id"])
    reason = "silence_access" if access["kind"] == "access" else "silence_erasure"
    ref = str(access["ref"])
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    dates = conn.execute("SELECT * FROM deadlines WHERE request_id = ? AND kind IN (" + marks + ")",
                         (int(access["id"]), *_RESPONSE_KINDS)).fetchall()
    for reminder in conn.execute("SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder'",
                                 (case_id,)).fetchall():
        if _chain_root(conn, reminder)["id"] == access["id"]:
            dates += conn.execute("SELECT * FROM deadlines WHERE request_id = ? AND kind = 'reminder_window'",
                                  (int(reminder["id"]),)).fetchall()
    escalated = [routine._local_date(r["opened_at"]) for r in conn.execute(
        "SELECT detail_json, opened_at FROM incidents WHERE case_id = ? AND kind = 'silence'", (case_id,))
        if json.loads(r["detail_json"] or "{}").get("request_ref") == ref
        and json.loads(r["detail_json"] or "{}").get("reason") == reason]
    if not escalated:
        return
    seen = routine._local_date(received_at)
    if not (any(deadline_outcome(conn, d)[0] == "met" for d in dates)
            or (across and _case_wide_reply_in_time(conn, case_id, access, (received_at,)))
            or (seen is not None and _after_first_letter(access, received_at)
                and any(day is not None and seen <= day for day in escalated))):
        return  # not in time: the pack's sentence is true
    now = util.utcnow_iso()
    for window in dates:  # the window the escalation closed missed reads met, as the run on arrival leaves it
        if (window["kind"] == "reminder_window" and window["status"] == "missed"
                and deadline_outcome(conn, window)[0] == "met"):
            _deadline_met(conn, window)
    conn.execute("UPDATE complaints SET status = 'closed' WHERE case_id = ? AND reason = ? "
                 "AND status = 'ready'", (case_id, reason))
    conn.execute("UPDATE human_tasks SET status = 'dismissed', done_at = ? WHERE kind = 'complaint_filing' "
                 "AND case_id = ? AND task_key = ? AND status = 'open'", (now, case_id, reason))
    row = conn.execute("SELECT stage, stage_reason FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is not None and row["stage"] == "escalation_ready" and row["stage_reason"] == reason:
        other = conn.execute("SELECT reason FROM complaints WHERE case_id = ? AND reason != ? AND status = 'ready' "
                             "ORDER BY id DESC", (case_id, reason)).fetchone()
        if other is not None:  # the other silence still has its pack: the case stays escalated on that ground (I5)
            _set_case(conn, case, stage="escalation_ready", reason=str(other["reason"]))
            return
        erased = conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                              "AND state = 'sent'", (case_id,)).fetchone() is not None
        _set_case(conn, case, stage="erasure_sent" if erased else "access_sent")


def _withdraw_silence_pack_for_reply(m):
    """The one withdrawal for every reviewed substantive reply class (R16-2, 16b-3); returns the reply's chain root.

    data_provided, refused, no_data and erasure_confirmed all call it first in their effect, so a reply that was in
    time and is reviewed after the silence escalated leaves what a review on arrival leaves: no silence pack.
    """
    root = None if m.request is None else _chain_root(m.conn, m.request)
    if root is not None:
        _withdraw_silence_pack(m.conn, m.case, root, m.row["received_at"])
    if m.cls in _CASE_WIDE:  # R18-B: each pack by its own ground, whichever chain the reply is threaded on
        seen = set()
        for incident in m.conn.execute("SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence' "
                                       "ORDER BY id", (int(m.case["id"]),)).fetchall():
            ref = json.loads(incident["detail_json"] or "{}").get("request_ref")
            other = None if ref is None or ref in seen else m.conn.execute(
                "SELECT * FROM requests WHERE ref = ? AND case_id = ?", (ref, int(m.case["id"]))).fetchone()
            seen.add(ref)
            if other is not None and (root is None or int(other["id"]) != int(root["id"])):
                _withdraw_silence_pack(m.conn, m.case, other, m.row["received_at"], across=True)
    return root


#: R47b (rule 1): the address a revived letter goes to.  A letter the mailer already tried (``attempts`` > 0, kept through
#: every cancel and revival) keeps the address it was tried at; only ``mailer._recipient_check`` may point it elsewhere,
#: and it hands the retry of a silence letter to the person instead.  A letter never tried takes the active address.
_REVIVED_CONTACT = "contact_id = CASE WHEN COALESCE(attempts, 0) > 0 THEN contact_id ELSE ? END, "


def _replan_gate_cancelled_erasure(conn, case, contact) -> None:
    """Queue again the silence erasure that the send gate cancelled; its one-row key keeps it.  R47b: a letter already
    tried keeps its address (``_REVIVED_CONTACT``)."""
    conn.execute(
        "UPDATE requests SET state = 'planned', state_reason = NULL, "
        + _REVIVED_CONTACT + "body_sha256 = NULL, updated_at = ? WHERE case_id = ? "
        "AND kind = 'erasure_objection' AND state = 'cancelled' "
        "AND state_reason LIKE 'send gate:%'",
        (int(contact["id"]), util.utcnow_iso(), int(case["id"])))


def _cancel_reminders(conn, case, request, extended_due) -> None:
    """An accepted extension ends the silence the reminders were for (FIX71).

    The reminders of that request that have not gone out are cancelled with the send-gate
    marker (so a reminder for the extended date can still be planned), and the open reminder
    window of each of those is cancelled.  A reminder that already went out keeps its one
    window (I6: one reminder per request), re-dated to the extended date plus the grace, so
    the silence after the extended date still escalates.
    """
    now = util.utcnow_iso()
    parent = str(request["ref"])
    conn.execute(
        "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? "
        "WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? "
        "AND state IN ('planned', 'drafted', 'failed')",
        (f"send gate: an extension notice moved the response date to {extended_due.isoformat()}",
         now, int(case["id"]), parent))
    conn.execute(
        "UPDATE deadlines SET status = 'cancelled', updated_at = ? WHERE status = 'open' "
        "AND kind = 'reminder_window' AND request_id IN (SELECT id FROM requests "
        "WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? AND state != 'sent')",
        (now, int(case["id"]), parent))
    conn.execute(
        "UPDATE deadlines SET due_date = ?, updated_at = ? WHERE status = 'open' "
        "AND kind = 'reminder_window' AND request_id IN (SELECT id FROM requests "
        "WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? AND state = 'sent')",
        ((extended_due + _dt.timedelta(days=_REMINDER_GRACE_DAYS)).isoformat(), now,
         int(case["id"]), parent))


def _fx_id_request(ctx, m) -> None:
    conn = m.conn
    _incident(conn, m.case, "id_demand", m.id, {"excerpt": m.row["excerpt"]})
    deadline = m.deadline()
    earlier = conn.execute(
        "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply'",
        (int(m.case["id"]),)).fetchone()
    if earlier is not None:
        _open_task(conn, "id_request", m.case, "",
                   {"message_id": m.id, "excerpt": m.row["excerpt"],
                    "note": "the broker asked for ID again after our reply"})
        _set_case(conn, m.case, stage="escalation_ready", reason="id_wall")
        return
    if case_is_held(conn, m.case["id"]):
        # a held case sends no letter by itself, so nothing else could restart the pause: a person answers the demand (R25, N4)
        if deadline is not None:
            _pause(conn, deadline, m.date)
            row = dict(deadline)
            clock.pause(row, m.date)
        _open_task(conn, "more_info", m.case, "", {
            "message_id": m.id, "excerpt": m.row["excerpt"],
            "paused_from": None if deadline is None else row["paused_from"],
            "note": "the broker asked for ID and this case is on hold, so no id_wall letter is planned: answer the broker by hand, "
                    "then tasks done this task --outcome answered_by_human so the paused response date restarts"})
        return
    contact = _contact_or_task(conn, m.case, m.broker, m.ref)
    if contact is not None:
        routine.insert_planned(
            conn, case_row=m.case, broker_row=m.broker, kind="id_wall_reply",
            parent_ref=m.ref, contact_id=int(contact["id"]), dry=not ctx.send)
    if deadline is not None:
        _pause(conn, deadline, m.date)


def _fx_more_info(ctx, m) -> None:
    conn = m.conn
    _incident(conn, m.case, "detail_demand", m.id, {"excerpt": m.row["excerpt"]})
    deadline = m.deadline()
    payload = {"message_id": m.id, "excerpt": m.row["excerpt"], "note": MORE_INFO_NOTE}
    if deadline is not None:
        _pause(conn, deadline, m.date)
        row = dict(deadline)
        clock.pause(row, m.date)
        payload["paused_from"] = row["paused_from"]  # the pause this task answers (FIX74)
    _open_task(conn, "more_info", m.case, "", payload)


def _fx_use_form(ctx, m) -> None:
    safe, unsafe = _links(m.row, classify._subject_values(m.conn, None if m.case is None else m.case["id"]))
    request = m.request
    _open_task(m.conn, "web_form", m.case, m.ref, {
        "broker_id": str(m.case["broker_id"]),
        "request_id": None if request is None else int(request["id"]),
        "request_ref": m.ref,
        "kind": None if request is None else str(request["kind"]),
        "origin": "reply_redirect",
        "links": safe,
        "unsafe_links": unsafe,
        "message_id": m.id,
    })


def _fx_verify_link(ctx, m) -> None:
    safe, unsafe = _links(m.row, classify._subject_values(m.conn, None if m.case is None else m.case["id"]))
    _open_task(m.conn, "verify_link", m.case, "", {
        "message_id": m.id, "request_ref": m.ref, "excerpt": m.row["excerpt"],
        "links": safe, "unsafe_links": unsafe,
        "note": "the code never opens this link; check it yourself first",
    })


def _fx_moved(ctx, m) -> None:
    conn = m.conn
    old = None
    if m.request is not None and m.request["contact_id"] is not None:
        old = conn.execute("SELECT * FROM broker_contacts WHERE id = ?",
                           (m.request["contact_id"],)).fetchone()
    skip = {str(m.row["from_addr"] or "").lower()}
    if old is not None:
        skip.add(str(old["value"]).lower())
    found = {a.lower().rstrip(".") for a in _EMAIL_RE.findall(m.text)} - skip
    domains = _broker_domains(m.broker)
    same = sorted(a for a in found if normalise.domain_of_email(a) in domains)
    if len(same) != 1:
        _open_task(conn, "new_address", m.case, m.ref,
                   {"message_id": m.id, "request_ref": m.ref, "excerpt": m.row["excerpt"],
                    "reason": "the reply names a new address, but not one safe to use automatically"})
        return
    new_value = same[0]
    now = util.utcnow_iso()
    existing = conn.execute(
        "SELECT id FROM broker_contacts WHERE broker_id = ? AND kind = 'privacy_email' "
        "AND value = ?", (str(m.case["broker_id"]), new_value)).fetchone()
    if existing is not None:
        new_id = int(existing["id"])
        conn.execute("UPDATE broker_contacts SET status = 'active', source = 'reply:moved', "
                     "offdomain = 0, updated_at = ? WHERE id = ?", (now, new_id))
    else:
        new_id = int(conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, "
            "created_at, updated_at) VALUES (?, 'privacy_email', ?, 'active', 'reply:moved', "
            "'own', ?, ?)", (str(m.case["broker_id"]), new_value, now, now)).lastrowid)
    if old is not None and int(old["id"]) != new_id:
        conn.execute("UPDATE broker_contacts SET status = 'replaced', updated_at = ? WHERE id = ?",
                     (now, int(old["id"])))
    conn.execute(
        "INSERT INTO list_health_events (broker_id, contact_id, kind, detail_json, source, "
        "created_at) VALUES (?, ?, 'moved', ?, 'reply:moved', ?)",
        (str(m.case["broker_id"]), new_id,
         util.canonical_json({"message_id": m.id, "new": new_value,
                              "old": None if old is None else str(old["value"])}), now))
    if silence_letter(conn, m.request):
        # R45 (rule 1): a reminder or an erasure letter planned on silence is never re-sent to a new address by the
        # program itself: the person gets the new_address task, with the address as data to check (a held case too,
        # so the letter is not forgotten when the hold ends)
        by_hand_task(conn, m.case, m.request, new_value)
    elif not case_is_held(conn, m.case["id"]):  # a held case sends no letter by itself (R23)
        routine.insert_planned(
                conn, case_row=m.case, broker_row=m.broker, kind="readdress",
                parent_ref=m.ref, contact_id=new_id, dry=not ctx.send)


def _close_after_claim(ctx, m, incident_kind, stage) -> None:
    detail = {"excerpt": m.row["excerpt"]}
    _incident(m.conn, m.case, incident_kind, m.id, detail)
    _withdraw_silence_pack_for_reply(m)
    for deadline in _open_response_deadlines(m):
        _deadline_met(m.conn, deadline)
    day, marks = routine._local_date(m.row["received_at"]), ", ".join("?" for _ in _RESPONSE_KINDS)
    for other in m.conn.execute(  # R18-B: the claim answers every other date of the case still running, as the late review finds it
            "SELECT d.*, r.sent_at AS letter_sent_at FROM deadlines d JOIN requests r ON r.id = d.request_id "
            "WHERE d.case_id = ? AND d.status = 'open' AND d.kind IN (" + marks + ")",
            (int(m.case["id"]), *_RESPONSE_KINDS)).fetchall():
        due = _date(other["due_date"])
        if (day is not None and due is not None and day <= due and other["letter_sent_at"]
                and not _arrived_before(m.row["received_at"], other["letter_sent_at"])):
            _deadline_met(m.conn, other)
    close_case(m.conn, m.case, stage=stage, reason=f"reply: {m.cls} (message {m.id})")
    _rescan_deadline(ctx, m.case, m.request)


def _open_response_deadlines(m) -> list:
    deadline = m.deadline()
    return [] if deadline is None else [deadline]


def _fx_no_data(ctx, m) -> None:
    _close_after_claim(ctx, m, "no_data_claimed", "closed_no_data")


def _fx_erasure_confirmed(ctx, m) -> None:
    _close_after_claim(ctx, m, "claimed_erased", "closed_claimed_erased")


def named_controllers(text: str, *, exclude: set[str]) -> list[str]:
    """Registrable domains mentioned in *text* that are not in *exclude*, sorted."""
    names = {normalise.domain_of_email(a) for a in _EMAIL_RE.findall(text)}
    for host in _HOST_RE.findall(text.lower()):
        if host.rsplit(".", 1)[1] in _FILE_SUFFIXES:
            continue
        names.add(normalise.registrable(host) or "")
    names.discard("")
    return sorted(names - exclude)


def _our_domains(ctx, case) -> set[str]:
    own = {normalise.domain_of_email(str((ctx.cfg.get("mail") or {}).get("from_address", "")))}
    for row in ctx.conn.execute(
            "SELECT value FROM subject_identifiers WHERE subject_id = ? AND kind = 'email'",
            (int(case["subject_id"]),)):
        own.add(normalise.domain_of_email(str(row["value"])))
    own.discard("")
    return own


def _fx_data_provided(ctx, m) -> None:
    conn = m.conn
    detail = {"attachments": _json_list(m.row["attachments_json"]), "excerpt": m.row["excerpt"]}
    _incident(conn, m.case, "data_held", m.id, detail)
    for deadline in _open_response_deadlines(m):
        _deadline_met(conn, deadline)
    _set_case(conn, m.case, reason=f"reply: {m.cls} (message {m.id})")
    root = _withdraw_silence_pack_for_reply(m)
    if root is not None and root["kind"] == "access":  # a reply to the reminder answers the access
        ref = str(root["ref"])
        _erasure_not_silence_driven(conn, m.case, ref)
        contact = _contact_or_task(conn, m.case, m.broker, ref)
        if contact is not None and (ctx.cfg.get("routine") or {}).get(
                "draft_erasure_on_silence", False):
            if not _erasure_letter_exists(conn, m.case["id"]):
                _draft_erasure(conn, m.case, m.broker, contact, ref)
                _set_case(conn, m.case, stage="erasure_queued")  # the held letter of a data reply: its task follows the case up (I5)
        elif contact is not None:
            if not _erasure_letter_exists(conn, m.case["id"]):
                if routine.insert_planned(
                        conn, case_row=m.case, broker_row=m.broker, kind="erasure_objection",
                        parent_ref=ref, contact_id=int(contact["id"]), dry=not ctx.send) is None:
                    # The send gate cancelled the silence erasure; the one-row key keeps that
                    # row, so the data reply plans it again (data-driven, FIX82; as _remind).
                    _replan_gate_cancelled_erasure(conn, m.case, contact)
            states = {r["state"] for r in conn.execute(
                "SELECT state FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                "AND state != 'cancelled'", (int(m.case["id"]),))}
            stage = conn.execute("SELECT stage FROM cases WHERE id = ?",
                                 (int(m.case["id"]),)).fetchone()["stage"]
            # the stage claims a queued erasure only when a letter exists, and never moves
            # back once the letter went out
            if states and states <= {"planned", "drafted"} and stage != "erasure_sent":
                _set_case(conn, m.case, stage="erasure_queued")
    elif root is not None and root["kind"] == "erasure_objection":
        # data in answer to the erasure request is neither an erasure nor a refusal: no deadline is
        # left, so a person decides, or nothing would ever follow the case up (model test, I5); the
        # key differs from the message id, which _handle_one closes once the effect is applied
        _open_task(conn, "review_reply", m.case, f"{m.id}:erasure_data", {
            "message_id": m.id, "excerpt": m.row["excerpt"], "class": m.cls,
            "confidence": m.row["confidence"]})
    exclude = _broker_domains(m.broker) | _our_domains(ctx, m.case)
    for domain in named_controllers(m.text, exclude=exclude):
        known = conn.execute(
            "SELECT id FROM brokers WHERE domains_json LIKE ? ORDER BY id",
            ('%"' + domain + '"%',)).fetchone()
        info = {"domain": domain, "message_id": m.id,
                "known_broker_id": None if known is None else str(known["id"])}
        _incident(conn, m.case, "named_controller", m.id, info)
        _open_task(conn, "named_controller", m.case, domain, info)


def _fx_refused(ctx, m) -> None:
    replied = routine._local_date(m.row["received_at"])
    _withdraw_silence_pack_for_reply(m)
    for deadline in _open_response_deadlines(m):
        due = _date(deadline["due_date"])
        if replied is not None and due is not None and replied <= due:
            _deadline_met(m.conn, deadline)  # refused in time: the broker answered (FIX62)
    _incident(m.conn, m.case, "refusal", m.id, {"excerpt": m.row["excerpt"]})
    _set_case(m.conn, m.case, stage="escalation_ready", reason="refusal")


def _fx_unknown(ctx, m) -> None:
    _review_task(m)


def _fx_nothing(ctx, m) -> None:
    return None


def _review_task(m) -> None:
    _open_task(m.conn, "review_reply", m.case, str(m.id), {
        "message_id": m.id,
        "excerpt": m.row["excerpt"],
        "class": m.cls,
        "confidence": m.row["confidence"],
    })


#: Class -> effect (PLAN.md WP13 table).
EFFECTS = {
    "auto_reply": _fx_note,
    "acknowledged": _fx_note,
    "extension": _fx_extension,
    "id_request": _fx_id_request,
    "more_info_request": _fx_more_info,
    "use_form": _fx_use_form,
    "verify_link": _fx_verify_link,
    "moved": _fx_moved,
    "no_data": _fx_no_data,
    "data_provided": _fx_data_provided,
    "erasure_confirmed": _fx_erasure_confirmed,
    "refused": _fx_refused,
    "unknown": _fx_unknown,
    "stranger": _fx_nothing,
    "self_copy": _fx_nothing,
    "bounce": _fx_nothing,
    "oversize": _fx_nothing,
}

#: What a class does that a correction to it does NOT do (R22); the other classes only record the reply.
_NOT_APPLIED = {
    "refused": "no refusal incident and no complaint pack were made",
    "extension": "no extended response date was opened",
    "more_info_request": "no pause was taken and no more_info task was opened",
    "id_request": "no id_wall letter was planned and no pause was taken",
    "data_provided": "no erasure letter was planned and no deadline was met by it",
    "no_data": "the case was not closed and no deadline was met by it",
    "erasure_confirmed": "the case was not closed and no deadline was met by it",
    "use_form": "no web_form task was opened",
    "verify_link": "no verify_link task was opened",
    "moved": "no new address was read",
    "unknown": "a review task was not opened",
}
#: What a class left standing that a correction away from it does NOT undo (R22).
_STANDS = {
    "refused": "the refusal incident and its complaint pack stay",
    "more_info_request": "the pause it took stays until its more_info task is answered",
    "id_request": "the pause it took and the id_wall letter stay",
    "data_provided": "the erasure letter it planned stays",
    "no_data": "the case it closed stays closed",
    "erasure_confirmed": "the case it closed stays closed",
    "extension": "the extended response date it opened stays",
}
_HOLD_TASK_KEY = "hold"


def case_is_held(conn, case_id) -> bool:
    """True when a person corrected the class of a handled reply of this case (R23): the case is held for good."""
    row = conn.execute("SELECT held_at FROM cases WHERE id = ?", (int(case_id),)).fetchone()
    return row is not None and row["held_at"] is not None


def task_if_stalled_after_bounce(conn, request) -> None:
    """A hard bounce while another address exists must not leave the case with nothing to do (R24, I28).

    The reminder of a missed date may be gone already (a person cancelled it), so no letter, no open date, no window,
    no pack and no task is left, and the next run has nothing to follow up.  The person's cancel stays respected: a
    ``new_address`` task asks what to do, and ``tasks done --outcome readdress`` plans the letter to the other address.
    """
    case = _case_row(conn, request["case_id"])
    if case is None or not _case_open(case) or case["paused_at"] is not None or case_is_held(conn, case["id"]):
        return
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    dates = [str(row["status"]) for row in conn.execute(
        "SELECT status FROM deadlines WHERE case_id = ? AND status != 'cancelled' AND kind IN (" + marks + ")",
        (int(case["id"]), *_RESPONSE_KINDS))]
    if not dates or any(status != "missed" for status in dates):
        return
    if (conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND (state IN ('planned', 'drafted', 'sending', 'send_unknown') "
            "OR (state = 'failed' AND state_reason LIKE 'tempfail%' AND attempts < 3) "
            "OR (kind = 'reminder' AND state = 'sent'))", (int(case["id"]),)).fetchone() is not None
            or conn.execute("SELECT 1 FROM deadlines WHERE case_id = ? AND kind = 'reminder_window' "
                            "AND status IN ('open', 'met')", (int(case["id"]),)).fetchone() is not None
            or conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND status = 'open'",
                            (int(case["id"]),)).fetchone() is not None
            or conn.execute("SELECT 1 FROM complaints WHERE case_id = ? AND status != 'withdrawn'",
                            (int(case["id"]),)).fetchone() is not None):
        return
    if silence_letter(conn, request):  # R45 (rule 1): the program does not re-send it; the person does, by hand
        by_hand_task(conn, case, request, None)
        return
    _open_task(conn, "new_address", case, str(request["ref"]),
               {"request_ref": str(request["ref"]), "broker_id": str(request["broker_id"]),
                "reason": "hard bounce: every response date is missed and nothing is planned; another address exists, "
                          "order the letter to it with tasks done --outcome readdress, or close the case"})


#: R45 (rule 1, the owner's choice): the program never re-sends a reminder or an erasure letter planned on silence to a new
#: address by itself.  This is the reason it cancels such a readdress letter that an older version planned or drafted
#: (``hand_over_silence_readdresses``; the send gate, ``mailer.silence_gate``, gives it too).  The case is never lost: the
#: same moment opens the ``new_address`` task that hands the re-send to the person (``by_hand_task``).
READDRESS_BY_HAND = ("the program no longer re-sends a reminder or an erasure letter planned on silence to a new address "
                     "by itself; the new_address task of this case says what to do by hand")
#: R45 (rule 1): the note of that task (its exact commands are in ``tasks list`` / ``tasks show``, ``tasks.done_command``).
BY_HAND_NOTE = ("the program does not re-send this letter to a new address by itself, because it exists only because the "
                "broker was silent. Check the new address first: `python -m brokerrights cases show CASE --reply` shows "
                "the broker's replies. If it is right, write to it yourself from your own mailbox, quoting the letter's "
                "reference (`python -m brokerrights cases show CASE` lists the letter and when it was sent); then close "
                "this task with --outcome written_by_hand. If you do not write, dismiss the task: health then names the "
                "case (H026) until it is closed")


def resent_letter(conn, request):
    """R45: the letter a ``readdress`` letter re-sends: its parent, through every readdress of a readdress.  ``None`` when a
    parent is missing or the walk loops; any other letter is returned as it is."""
    if request is None:
        return None
    seen, row = {int(request["id"])}, request
    while row["kind"] == "readdress":
        parent_ref = str(row["parent_ref"] or "")
        if not parent_ref:
            return None
        row = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                           (parent_ref, int(request["case_id"]))).fetchone()
        if row is None or int(row["id"]) in seen:
            return None
        seen.add(int(row["id"]))
    return row


def silence_letter(conn, request) -> bool:
    """R45 (rule 1): does *request* exist only because the broker was silent?  A reminder; an erasure letter whose parent's
    chain has a silence incident that is not data-driven (the send gate's own reading, FIX82 and FIX92); a readdress letter
    is read as the letter it re-sends (``resent_letter``).  The first request, an ID answer, an erasure letter a data reply
    justified and a letter ordered by hand (objection_dm, withdraw_consent) are not: their readdresses work as before."""
    letter = resent_letter(conn, request)
    if letter is None or not str(letter["parent_ref"] or ""):
        return False
    if letter["kind"] == "reminder":
        return True
    if letter["kind"] != "erasure_objection":
        return False
    case_id, parent_ref = int(letter["case_id"]), str(letter["parent_ref"])

    def _root_of(ref):
        row = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?", (str(ref or ""), case_id)).fetchone()
        return None if row is None else int(_chain_root(conn, row)["id"])

    root_id = _root_of(parent_ref)
    for row in conn.execute("SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence'", (case_id,)).fetchall():
        detail = json.loads(row["detail_json"] or "{}")
        if detail.get("data_driven"):
            continue
        if detail.get("request_ref") == parent_ref or (root_id is not None and _root_of(detail.get("request_ref")) == root_id):
            return True
    return False


def by_hand_task(conn, case, letter, address) -> None:
    """R45 (rule 1): open the ``new_address`` task that hands the re-send of a silence letter to the person.  Keyed on the
    letter to re-send (a readdress letter is read as the letter it re-sends), with *address* (the new address a reply named,
    or the one an older version's readdress letter had) as data to check.  None on a closed case, which sends nothing.  A
    held case gets the task too: the letter it cancels must not vanish when the hold ends.  ``tasks done --outcome
    readdress`` refuses such a task (``tasks._fx_new_address``); ``--outcome written_by_hand`` closes it."""
    letter = resent_letter(conn, letter)
    if letter is None or case is None or not drafting.case_id_is_open(conn, case["id"]):
        return
    payload = {"request_ref": str(letter["ref"]), "letter_kind": str(letter["kind"]), "by_hand": True,
               "reason": "a letter that exists because of silence is not re-sent to a new address by the program",
               "note": BY_HAND_NOTE.replace("CASE", str(case["ref"]))}
    if address:
        payload["new_address"] = str(address)
    _open_task(conn, "new_address", case, str(letter["ref"]), payload)


def hand_over_silence_readdresses(conn) -> int:
    """R45 (rule 1): cancel every readdress letter an older version planned or drafted (or left failed and waiting for a
    retry) that would re-send a silence letter, before this run drafts or sends anything, and open its ``by_hand_task``.
    A cancelled readdress letter is never planned again: only a ``moved`` reply (which now opens the task instead) and
    ``tasks done --outcome readdress`` (which now refuses a silence letter) plan one.  Letters already handed to the
    mailbox (``sending``, ``send_unknown``) and closed cases are left alone.  Returns how many were cancelled."""
    rows = conn.execute(
        "SELECT * FROM requests WHERE kind = 'readdress' AND (state IN ('planned', 'drafted') "
        "OR (state = 'failed' AND state_reason LIKE 'tempfail%')) ORDER BY id").fetchall()
    count = 0
    for row in rows:
        if not drafting.case_id_is_open(conn, row["case_id"]) or not silence_letter(conn, row):
            continue
        contact = None if row["contact_id"] is None else conn.execute(
            "SELECT value FROM broker_contacts WHERE id = ?", (int(row["contact_id"]),)).fetchone()
        with db.transaction(conn):
            conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? WHERE id = ?",
                         (READDRESS_BY_HAND, util.utcnow_iso(), int(row["id"])))
            by_hand_task(conn, _case_row(conn, row["case_id"]), row, None if contact is None else contact["value"])
        count += 1
    return count


def held_case_ids(conn) -> set:
    return {int(r["id"]) for r in conn.execute("SELECT id FROM cases WHERE held_at IS NOT NULL")}


def _cancel_unsent_letters(conn, case_id) -> list:
    """Cancel the letters of a case that have not gone out: planned, drafted, or failed and waiting for a retry.

    ``sending`` and ``send_unknown`` are left alone: the letter may already have left."""
    rows = conn.execute(
        "SELECT id, ref FROM requests WHERE case_id = ? AND (state IN ('planned', 'drafted') "
        "OR (state = 'failed' AND attempts < 3 AND state_reason LIKE 'tempfail%')) ORDER BY id",
        (int(case_id),)).fetchall()
    now = util.utcnow_iso()
    for letter in rows:
        conn.execute("UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? WHERE id = ?",
                     ("held: a person corrected the class of a reply", now, int(letter["id"])))
    return [str(r["ref"]) for r in rows]


_LIVE_SQL = ("(state IN ('planned', 'drafted', 'sending', 'send_unknown', 'sent') "
             "OR (state = 'failed' AND attempts < 3 AND state_reason LIKE 'tempfail%'))")


def _live_letter(conn, case_id, kind) -> bool:
    return conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = ? AND " + _LIVE_SQL,
                        (int(case_id), kind)).fetchone() is not None


def _open_more_info(conn, case_id) -> bool:
    return conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'",
                        (int(case_id),)).fetchone() is not None


def _answers_a_pause(conn, case_id) -> bool:
    """An open more_info task of the case that answers a pause: its payload keeps the ``paused_from`` it was opened for."""
    return any(json.loads(r["payload_json"] or "{}").get("paused_from") for r in conn.execute(
        "SELECT payload_json FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'", (int(case_id),)))


# R30, U5: said when a response date really stands paused but no open more_info task is there to restart it
_PAUSE_NO_TASK = "the pause it took stays; no open more_info task restarts it"


def _date_paused(conn, case_id) -> bool:
    """R30, U5: a response date of the case really stands paused: an open deadline of a kind in ``_RESPONSE_KINDS``
    (statutory_response, extended_response) that keeps its ``paused_from``. A pause sentence rests only on this fact. The
    payload of a more_info task does not count: the task may be dismissed, may have been opened before the pause with no
    ``paused_from``, or may keep a ``paused_from`` while the date already runs again."""
    paused_kinds = tuple(_RESPONSE_KINDS)
    marks = ", ".join("?" for _ in paused_kinds)
    return conn.execute("SELECT 1 FROM deadlines WHERE case_id = ? AND kind IN (" + marks + ") AND status = 'open' "
                        "AND paused_from IS NOT NULL", (int(case_id),) + paused_kinds).fetchone() is not None


def _stands(conn, case, previous, cancelled) -> str:
    """What the earlier handling left, said only if it is still there (R24, F1): a letter the hold just cancelled is not
    said to stay."""
    text = _STANDS.get(previous, "")
    cid = int(case["id"])
    # R29, T1: each sentence is said only when the database holds what it claims (see logs/round29-stands.md)
    if previous == "refused":
        if conn.execute("SELECT 1 FROM incidents WHERE case_id = ? AND kind = 'refusal'", (cid,)).fetchone() is None:
            return ""
        if conn.execute("SELECT 1 FROM complaints WHERE case_id = ? AND reason = 'refusal' AND status != 'withdrawn'",
                        (cid,)).fetchone() is None:
            return "the refusal incident stays"
    # R30, U5: a pause is said only when an open response date of the case stands paused (_date_paused), and then always,
    # whether or not a more_info task is open; with no open task no task is claimed
    if previous == "more_info_request" and not _date_paused(conn, cid):
        return "its more_info task stays open until it is answered" if _open_more_info(conn, cid) else ""
    if previous == "more_info_request" and not _open_more_info(conn, cid):
        return _PAUSE_NO_TASK
    if previous == "extension" and conn.execute("SELECT 1 FROM deadlines WHERE case_id = ? AND kind = 'extended_response' "
                                                "AND status != 'cancelled'", (cid,)).fetchone() is None:
        return ""
    if previous in ("no_data", "erasure_confirmed") and _case_open(case):
        return ""
    if previous == "data_provided" and not _live_letter(conn, cid, "erasure_objection"):
        made = [str(r["ref"]) for r in conn.execute("SELECT ref FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                                                    "AND state = 'cancelled'", (cid,))]
        return ("the erasure letter it planned was cancelled above; write one outside the tool if it is still wanted"
                if any(ref in cancelled for ref in made) else "")
    if previous == "id_request":
        open_task = conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'",
                                 (cid,)).fetchone() is not None
        paused_date = _date_paused(conn, cid)
        if _live_letter(conn, cid, "id_wall_reply"):
            # R30, U3: the pause is said only with a paused date (the program may have answered the ID demand at once, so the
            # date runs again); a letter whose sending is unknown keeps the full sentence, because note_letter_not_sent
            # rewrites exactly that sentence when the person answers not_sent
            unknown = conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND state = 'send_unknown'",
                                   (cid,)).fetchone() is not None
            return text if paused_date or unknown else "its id_wall letter stays"
        # R26, P2 and R28, S3: say a letter was cancelled only when an id_wall letter of this case is among the letters cancelled
        # above (the new ID demand of a held case plans none; a later correction may cancel only a letter by hand)
        walls = [str(r["ref"]) for r in conn.execute("SELECT ref FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' "
                                                     "AND state = 'cancelled'", (cid,))]
        gone = any(ref in cancelled for ref in walls)
        if open_task:
            pause = ("the pause it took stays until its more_info task is answered" if paused_date
                     else "its more_info task stays open until it is answered")
            return (("its id_wall letter was cancelled above; " if gone else "") + pause
                    + " (tasks done on it, once you have answered the broker's ID demand)")
        if paused_date:
            return ("its id_wall letter was cancelled above; " if gone else "") + _PAUSE_NO_TASK
        return "its id_wall letter was cancelled above" if gone else ""
    return text


def _unfreeze_pause(conn, case) -> None:
    """After the hold cancelled a letter: a response date paused for an ID demand that nothing can restart gets an open
    more_info task, so the pause can be answered by a person (health H024; R24, F1).  The date itself does not move."""
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    for deadline in conn.execute("SELECT * FROM deadlines WHERE case_id = ? AND status = 'open' AND paused_from IS NOT NULL "
                                 "AND kind IN (" + marks + ") ORDER BY id", (int(case["id"]), *_RESPONSE_KINDS)).fetchall():
        if _resume_date(conn, deadline) is None:
            _open_task(conn, "more_info", case, "", {
                "paused_from": deadline["paused_from"],
                "note": "the letter that answered the broker's request was cancelled when the case was put on hold: answer the "
                        "broker by hand, then tasks done this task so the paused response date restarts"})
            return


def _unqueue_stage(conn, case) -> None:
    """The stage must not claim a queued erasure after the hold cancelled its only letter (I16, as cases cancel-pending)."""
    current = conn.execute("SELECT * FROM cases WHERE id = ?", (int(case["id"]),)).fetchone()
    if current["stage"] == "erasure_queued" and conn.execute(
            "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' AND status = 'open'",
            (int(case["id"]),)).fetchone() is None and not _live_letter(conn, case["id"], "erasure_objection"):
        _set_case(conn, current, stage="access_sent", reason="the queued erasure letter was cancelled: the case is on hold")


#: Per message, the class the ENGINE handled it under, from the first correction on (R25, N3): a later correction finds the
#: stored class already set by the person, which the hold never applied.  Read from every hold task of the case, open or not.
def _handled_classes(conn, case_id) -> dict:
    handled: dict = {}
    for task in conn.execute("SELECT payload_json FROM human_tasks WHERE kind = 'review_reply' AND case_id = ? AND task_key = ? "
                             "ORDER BY id", (int(case_id), _HOLD_TASK_KEY)):
        for message_id, cls in (json.loads(task["payload_json"] or "{}").get("handled") or {}).items():
            handled.setdefault(str(message_id), str(cls))
    return handled


def _hold_note(conn, case, task_id, row, previous, cls, cancelled) -> str:
    ref = str(case["ref"])
    again = previous == cls  # the person set back the class the engine handled: it was applied, not "not applied"
    lines = [f"Case {ref} is on hold: message {int(row['id'])} was handled as {previous}; you set {cls}"
             + (" again" if again else "") + ". "
             "Nothing is applied a second time, and this case sends no letter and builds no complaint pack by itself."]
    if cancelled:
        lines.append(f"Letters not yet sent were cancelled: {', '.join(cancelled)}.")
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    dates = [f"{r['due_date']} ({r['status']})" for r in conn.execute(
        "SELECT due_date, status FROM deadlines WHERE case_id = ? AND status != 'cancelled' AND kind IN ("
        + marks + ") ORDER BY id", (int(case["id"]), *_RESPONSE_KINDS))]
    lines.append("Response dates keep their dates: " + (", ".join(dates) if dates else "none is open") + ".")
    sent = [str(r["ref"]) for r in conn.execute(
        "SELECT ref FROM requests WHERE case_id = ? AND state = 'sent' ORDER BY id", (int(case["id"]),))]
    if sent:
        lines.append(f"Already sent: {', '.join(sent)}.")
    if not _case_open(case):
        lines.append(f"The case is {case['stage']}: it stays as it is and the new class only records the reply.")
    else:
        stands = _stands(conn, case, previous, cancelled)
        if stands:
            lines.append("What the earlier handling left: " + stands + ".")
    if _case_open(case) and not again and EFFECTS.get(cls) not in (_fx_note, _fx_nothing):
        not_applied = _NOT_APPLIED.get(cls, "its effect")
        if conn.execute("SELECT 1 FROM deadlines WHERE case_id = ? AND status = 'open' AND paused_from IS NOT NULL AND kind IN ("
                        + marks + ")", (int(case["id"]), *_RESPONSE_KINDS)).fetchone() is not None:
            not_applied = (not_applied.replace("no pause was taken", "no new pause was taken")  # R26, P2: a date IS paused
                           .replace("no more_info task was opened", "no new more_info task was opened"))
        lines.append(f"Not applied for {cls}: {not_applied}. Do it by hand if it is needed.")
    if _case_open(case):
        lines.append(f"By hand you can use: cases show {ref}, tasks letter {task_id} --kind objection_dm, "
                     f"cases close {ref} --reason TEXT.")
    lines.append(f"To close this task: tasks done {task_id} --outcome {cls}, or tasks dismiss {task_id} --reason TEXT. "
                 "Closing it does not resume the automatic follow-up: the case stays on hold.")
    return " ".join(lines)


def note_class_correction(conn, row, cls) -> None:
    """The person gave a message that was already handled a different class: HOLD the case (R23).

    The class's effect is not applied a second time (a pause taken twice, a refusal recorded twice, a pack built
    twice): ``set_class`` calls this instead.  The case gets ``held_at`` (never cleared): no automatic letter of any
    kind and no complaint pack from then on, the unsent letters are cancelled here, and the response dates keep their
    dates (the statutory date never moves; a missed one stays missed).  ONE open task per case says what stands and which
    commands work by hand; a second correction rewrites its note.  Closing it does not resume anything.
    """
    case = None if row["case_id"] is None else _case_row(conn, row["case_id"])
    if case is None:
        return
    handled = _handled_classes(conn, case["id"])
    previous = handled.setdefault(str(int(row["id"])), str(row["classification"]))  # what the engine handled (N3)
    conn.execute("UPDATE cases SET held_at = COALESCE(held_at, ?) WHERE id = ?", (util.utcnow_iso(), int(case["id"])))
    cancelled = _cancel_unsent_letters(conn, case["id"])
    if cancelled:
        _unqueue_stage(conn, case)
        _unfreeze_pause(conn, case)
    where =("SELECT id, payload_json FROM human_tasks WHERE kind = 'review_reply' AND case_id = ? AND task_key = ? "
             "AND status = 'open'")
    task = conn.execute(where, (int(case["id"]), _HOLD_TASK_KEY)).fetchone()
    if task is None:
        _open_task(conn, "review_reply", case, _HOLD_TASK_KEY, {})
        task = conn.execute(where, (int(case["id"]), _HOLD_TASK_KEY)).fetchone()
    note = _hold_note(conn, case, int(task["id"]), row, previous, cls, cancelled)
    conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (util.canonical_json({
        "message_id": int(row["id"]), "excerpt": row["excerpt"], "class": cls, "previous": previous,
        "confidence": row["confidence"], "reclass": True, "hold": True, "note": note, "handled": handled}), int(task["id"])))


#: What the hold note says stays of a letter, and what it says once the person answered ``not_sent`` for that letter (R25, N2).
_CANCELLED_BY_PERSON = (
    ("erasure_objection", "the erasure letter it planned stays",
     "the erasure letter it planned was cancelled when you confirmed it was not sent; plan one by hand if it is still wanted"),
    ("id_wall_reply", "the pause it took and the id_wall letter stay",
     "its id_wall letter was cancelled when you confirmed it was not sent; the pause it took stays until its more_info task "
     "is answered"),
)


def note_letter_not_sent(conn, case_id) -> None:
    """A person confirmed that a letter of a held case was not sent, so it is cancelled (``tasks done --outcome not_sent``).

    The stage must not go on claiming a queued erasure, a paused date must stay restartable, and the hold note must not say
    that the letter stays (R25, N2).  Only the sentences about a letter that is no longer live are rewritten."""
    case = _case_row(conn, case_id)
    if case is None:
        return
    _unqueue_stage(conn, case)
    _unfreeze_pause(conn, case)
    task = conn.execute("SELECT id, payload_json FROM human_tasks WHERE kind = 'review_reply' AND case_id = ? AND task_key = ? "
                        "AND status = 'open'", (int(case["id"]), _HOLD_TASK_KEY)).fetchone()
    if task is None:
        return
    payload = json.loads(task["payload_json"] or "{}")
    note = str(payload.get("note") or "")
    for kind, claim, said in _CANCELLED_BY_PERSON:
        if claim in note and not _live_letter(conn, case["id"], kind):
            note = note.replace(claim, said)
    if note != payload.get("note"):
        payload["note"] = note
        conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?", (util.canonical_json(payload), int(task["id"])))


# ---------------------------------------------------------------------------
# handle_messages
# ---------------------------------------------------------------------------


def _reply_proves_left(conn, row, case) -> None:
    """A reply In-Reply-To a letter that is in ``send_unknown`` proves it left: the letter is sent (R19, item 2).

    What ``tasks done --outcome was_sent`` does, done by the reply itself: the ``sent_at`` is the claim time of the open
    ``unknown_outcome`` task (else the last update of the row), its response date is opened, and that task is closed.
    A bounce proves nothing about the letter having been accepted, so it is left to its own effect.
    """
    if row["request_id"] is None or row["match_method"] != "in_reply_to" or row["classification"] == "bounce":
        return
    letter = conn.execute("SELECT * FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
    if letter is None or letter["state"] != "send_unknown":
        return
    from . import mailer  # lazy: mailer imports followup lazily too
    now = util.utcnow_iso()
    task = conn.execute("SELECT * FROM human_tasks WHERE kind = 'unknown_outcome' AND status = 'open' "
                        "AND case_id = ? AND task_key = ?",
                        (int(letter["case_id"]), str(letter["ref"]))).fetchone()
    claim = json.loads(task["payload_json"] or "{}").get("claim_time") if task is not None else None
    sent_at = str(claim or letter["updated_at"])
    if sent_at >= str(row["received_at"]):
        return  # no time order to rely on: leave it to the person
    receipt_date = routine._local_date(sent_at) or util.today_local()
    note = "reply " + str(row["id"]) + " proves it left"
    conn.execute("UPDATE requests SET state = 'sent', sent_at = ?, receipt_date = ?, state_reason = ?, updated_at = ? "
                 "WHERE id = ?", (sent_at, receipt_date.isoformat(), note, now, int(letter["id"])))
    conn.execute("UPDATE actions SET state = 'done', note = ?, updated_at = ? WHERE request_id = ? "
                 "AND state IN ('unknown', 'claimed')", (note, now, int(letter["id"])))
    if task is not None:
        conn.execute("UPDATE human_tasks SET status = 'done', done_at = ?, decision_json = ? WHERE id = ?",
                     (now, util.canonical_json({"closed_by": "followup", "outcome": "was_sent"}), int(task["id"])))
    sent = conn.execute("SELECT * FROM requests WHERE id = ?", (int(letter["id"]),)).fetchone()
    if drafting.case_is_open(case):
        mailer._open_deadline(conn, sent, receipt_date)
        mailer._move_stage(conn, sent, now)


def _handle_one(ctx, row, case) -> str:
    """Apply one message inside the caller's transaction; return what happened."""
    conn = ctx.conn
    _reply_proves_left(conn, row, case)
    m = _Msg(ctx, row, case)
    if row["needs_review"]:
        _review_task(m)
        return "review"
    if not _case_open(case):
        # Every closed stage is record-only (FIX69): the reply is stored and shown, nothing is
        # planned, nothing is sent, and the stage does not move.
        outcome = "skipped_closed"
    else:
        EFFECTS.get(m.cls, _fx_nothing)(ctx, m)
        outcome = "applied"
    now = util.utcnow_iso()
    if m.cls != "unknown":
        conn.execute(
            "UPDATE human_tasks SET status = 'done', done_at = ?, decision_json = ? "
            "WHERE kind = 'review_reply' AND case_id = ? AND task_key = ? AND status = 'open'",
            (now, util.canonical_json({"closed_by": "followup", "class": m.cls}),
             int(case["id"]), str(m.id)))
    conn.execute("UPDATE messages SET handled_at = ? WHERE id = ?", (now, m.id))
    return outcome


def handle_messages(ctx) -> dict:
    """Apply the effect of every classified, linked, not yet handled inbound message."""
    conn = ctx.conn
    rows = conn.execute(
        "SELECT * FROM messages WHERE direction = 'in' AND classification IS NOT NULL "
        "AND handled_at IS NULL AND case_id IS NOT NULL ORDER BY id").fetchall()
    result = {"messages": len(rows), "applied": 0, "review": 0, "skipped_closed": 0,
              "by_class": {}}
    for row in rows:
        case = conn.execute("SELECT * FROM cases WHERE id = ?", (row["case_id"],)).fetchone()
        if case is None:
            continue
        with db.transaction(conn):
            outcome = _handle_one(ctx, row, case)
        result[outcome] += 1
        if outcome == "applied":
            cls = str(row["classification"])
            result["by_class"][cls] = result["by_class"].get(cls, 0) + 1
    return result


# ---------------------------------------------------------------------------
# handle_time
# ---------------------------------------------------------------------------

_SUBSTANTIVE = ("data_provided", "no_data", "erasure_confirmed", "refused")
_REMINDER_GRACE_DAYS = 2
_FOLLOW_UP_KINDS = ("reminder", "id_wall_reply", "readdress")  # letters that continue their parent


def _case_row(conn, case_id):
    return conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


def _case_open(case) -> bool:
    return drafting.case_is_open(case)


def _chain_root(conn, request):
    """The first letter of the chain *request* belongs to (a reminder follows its parent)."""
    seen = set()
    while (request is not None and request["kind"] in _FOLLOW_UP_KINDS
           and str(request["parent_ref"] or "") and request["id"] not in seen):
        seen.add(request["id"])
        parent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (request["parent_ref"], request["case_id"])).fetchone()
        if parent is None:
            break
        request = parent
    return request


def _chain_root_ref(conn, request) -> str:
    """The ref an erasure letter, its draft and its silence incident are keyed on (FIX92)."""
    return str((_chain_root(conn, request) or request)["ref"])


def _erasure_letter_exists(conn, case_id) -> bool:
    """True when the case already has an erasure letter, planned, drafted or sent (FIX92).

    One case is one chain: whatever parent ref a second plan would carry, it is a second letter.
    """
    if conn.execute("SELECT 1 FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                    "AND state != 'cancelled'", (int(case_id),)).fetchone() is not None:
        return True
    return conn.execute("SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                        "AND status = 'open'", (int(case_id),)).fetchone() is not None


def _substantive_replies(conn, case_id, request) -> list:
    """The ``received_at`` of each reviewed substantive reply that answers *request* (FIX73).

    A reply is attributed to the request it answers: by reference first (the In-Reply-To chain
    matched at ingest links it to one request), else by date window: after the chain's first
    letter was sent and before the next request of the case outside that chain was sent. A late
    reply to the access request never answers the erasure request. The UTC ``received_at`` is
    compared with ``requests.sent_at``, so a reply ingested before the letter left (even on the
    same local day) never answers it (F3, PLAN.md WP13 step 2).
    """
    marks = ", ".join("?" for _ in _SUBSTANTIVE)
    rows = conn.execute(
        "SELECT received_at, request_id, match_method FROM messages WHERE direction = 'in' "
        "AND case_id = ? AND needs_review = 0 AND classification IN (" + marks + ") "
        "ORDER BY received_at, id", (case_id, *_SUBSTANTIVE)).fetchall()
    root = _chain_root(conn, request) or request
    sent_at = root["sent_at"]
    since = _date(root["receipt_date"])
    found = []
    for row in rows:
        if sent_at:
            answered = _reply_request(conn, case_id, row)
            if (answered is not None and _chain_root(conn, answered)["id"] == root["id"]
                    and not _arrived_before(row["received_at"], sent_at)):
                found.append(row["received_at"])
            continue
        when = routine._local_date(row["received_at"])
        if when is not None and (since is None or when >= since):
            found.append(row["received_at"])
    return found


def _substantive_reply(conn, case_id, request) -> bool:
    """True when a reviewed substantive reply reached the case strictly after *request* was sent."""
    return bool(_substantive_replies(conn, case_id, request))


def _answered_request(conn, deadline):
    """The request whose replies a deadline reads: its own, or for a reminder window the one the reminder follows.

    The one attribution of a reply to a date (R15-A): ``_substantive_replies`` of this request, which walks to the
    chain root, serves the deadline outcome (and so the effects, ``_remind``, ``_escalate``, the pack withdrawal
    and the complaint text) however late the reply was reviewed.
    """
    if deadline["request_id"] is None or (
            deadline["kind"] not in _RESPONSE_KINDS and deadline["kind"] != "reminder_window"):
        return None
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
    if request is None or deadline["kind"] in _RESPONSE_KINDS:
        return request
    return conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                        (request["parent_ref"], request["case_id"])).fetchone()


def _chain_response_rows(conn, request) -> list:
    """The live response rows (statutory or extended, not cancelled) of every letter in *request*'s chain."""
    root = _chain_root(conn, request) or request
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = []
    for row in conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? AND status != 'cancelled' AND kind IN (" + marks
            + ") ORDER BY id", (int(request["case_id"]), *_RESPONSE_KINDS)).fetchall():
        other = conn.execute("SELECT * FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
        if other is not None and _chain_root(conn, other)["id"] == root["id"]:
            rows.append(row)
    return rows


def chain_current_response(conn, request):
    """The chain's CURRENT response date: its newest live row, whichever letter of the chain carries it (R16-1).

    An access request and its readdress letters carry one response date; an extension notice moves it for the
    whole chain, whether it came before or after the readdress letter was made (16b-1).  The newest date wins:
    the extended row, or a later letter's own date.  The send gate, reminder planning, escalation and health read
    this one function.  ``None`` when the chain has no live response row.

    R44b (3): a row stored ``missed`` that still has ``paused_from`` is one a web form replaced (``deadline_outcome`` reads
    it ``cancelled``): it never wins, however late its stored date.  R44b (4): once a person confirmed or corrected the
    chain's date (``confirm_date``) and its history has not changed since, the row the person's date was written into
    is the current one, so an EARLIER corrected date drives the timing even when another row of the chain is later.
    """
    rows = [row for row in _chain_response_rows(conn, request)
            if not (row["status"] == "missed" and row["paused_from"] is not None)]
    if not rows:
        return None
    pinned = _confirmed_row_id(conn, _chain_root(conn, request) or request)
    for row in rows:
        if pinned is not None and int(row["id"]) == pinned:
            return row
    return max(rows, key=lambda row: (str(row["due_date"] or ""), int(row["id"])))


def _chain_extended(conn, deadline) -> bool:
    """True when a statutory row's date was moved on by an extension notice on record for its chain (m3).

    The notice belongs to the whole chain, whichever letter it answered and whenever that letter was made, so
    a statutory row reads ``extended`` when the chain holds a live extended row dated after it (a cancelled
    statutory row, which the notice itself closed, reads ``extended`` for any live extended row of the chain).

    R44d (2): the row a person's still-valid confirmation wrote its date into (``confirmed_row``) is never read
    ``extended``: the person's date owns the chain, so no other row of it may take its reminder away.  And an extended
    row stored ``missed`` that still has ``paused_from`` is one a web form replaced (``chain_current_response`` never
    lets it win): it moves no live statutory row on.
    """
    if deadline["kind"] != "statutory_response" or deadline["request_id"] is None:
        return False
    if confirmed_row(conn, deadline):
        return False  # R44d (2): the person's date is the chain's date; an extended row beside it vetoes nothing
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
    if request is None:
        return False
    due = _date(deadline["due_date"])
    cancelled = str(deadline["status"]) == "cancelled"
    for row in _chain_response_rows(conn, request):
        if row["kind"] != "extended_response":
            continue
        if not cancelled and row["status"] == "missed" and row["paused_from"] is not None:
            continue  # R44d (2): a row a web form replaced while it was paused extends no live date
        later = _date(row["due_date"])
        if cancelled or (due is not None and later is not None and later > due):
            return True
    return False


def deadline_outcome(conn, deadline, today=None):
    """The one outcome of a deadline: ``(outcome, reply_date)`` (FIX62).

    A response deadline is read from its status AND its replies, never the date alone:
    ``met`` (a substantive reply on or before the due date), ``missed`` (none by the due date),
    ``answered_late`` (a reply after the due date; the statutory date stays missed and
    *reply_date* is the first reply), ``paused`` (an ID demand suspends the clock), ``extended``
    (a valid extension notice is on record), ``open`` (not yet due), ``cancelled``. ``_remind``,
    the complaint text, the timeline and health use it. Other kinds follow their status and date.
    """
    today = today or util.today_local()
    status = str(deadline["status"])
    extension = _chain_extended(conn, deadline)
    # R42f (H2): a row stored missed that is still paused is one a form resubmission replaced (only tasks._fx_web_form of
    # v0.3.1 to R42e wrote that pair): it neither ended nor was missed, so it reads as the cancelled row R42f writes
    if status == "cancelled" or (status == "missed" and deadline["paused_from"] is not None):
        # An extension accepted in time cancels the statutory row: the same fact, and so the
        # same outcome, as one reviewed late (FIX71).
        return ("extended", None) if extension else ("cancelled", None)
    due = _date(deadline["due_date"])
    first = None
    request = _answered_request(conn, deadline)
    if request is not None:
        days = [routine._local_date(at) for at in
                _substantive_replies(conn, int(deadline["case_id"]), request)]
        days = sorted(day for day in days if day is not None)
        first = days[0] if days else None
    if first is not None and due is not None and first <= due:
        return "met", first
    if deadline["kind"] not in _RESPONSE_KINDS:
        first = None  # a reminder window is met by a reply in time; it has no "answered late" of its own
    if status == "open" and deadline["paused_from"] is not None:
        return "paused", first  # the program's own clock is suspended: not ended, not missed
    if extension and status in ("open", "missed"):
        return "extended", first  # a valid extension is on record; the date itself stays as it was
    passed = due is not None and (today > due or status == "missed")
    if first is not None and passed:
        return "answered_late", first
    if status == "met" and first is None and deadline["kind"] not in _RESPONSE_KINDS + ("reminder_window",):
        return "met", first
    if status == "met":
        # a stored ``met`` with no supporting reply to THIS request is not trusted (FIX81; a reminder window too, R21)
        status = "open"
    return ("missed", None) if passed else (status, None)


#: R42b: the reason ``silence_verdict`` gives when a ``more_info`` task of the request's own pause is open while that
#: request's response date runs.  Only a home used with v0.3.1 to v0.4.1 has such a date (``_early_restart``); the run
#: pauses it again (``_repause_early_restarts``), after which the ordinary paused reason holds the letter.
_HELD_BY_INFO = "a more_info task of this request's pause is open"


def _early_restart(conn, task):
    """R42b: the response row that v0.3.1 to v0.4.1 restarted too early under this open ``more_info`` task, or ``None``.

    Which request the task belongs to: the one the broker's message (payload ``message_id``) answers, by the one
    attribution rule (``_reply_request``), and only if the task answers a pause (payload ``paused_from``, FIX74).  A
    task opened with no open date keeps no stamp and paused nothing; a task ``_unfreeze_pause`` opens names no message.
    The row is that request's newest live response row (statutory or extended): the row the demand paused, or the
    extended row an extension notice made of it later.  The erasure letter, a letter by hand and a readdress letter
    each have their own request and rows, so a task of an older request never holds their silence
    (``_info_task_holds`` holds only the request's own date, or the chain's current date when it is that request's).
    v0.4.2 never clears a pause while a ``more_info`` task of the case is open (``_resume_date``), so such a row that
    started on or before the stamp and keeps no ``paused_from`` was restarted by the old rule.  A row a form
    resubmission opened on the very day of the demand is a new date, not the paused one (the request then has an older
    statutory row).  Returns ``(row, request, stamp)``."""
    payload = json.loads(task["payload_json"] or "{}")
    stamp = str(payload.get("paused_from") or "")[:10]
    message_id = str(payload.get("message_id") or "")
    if not stamp or not message_id.isdigit() or task["case_id"] is None:
        return None
    message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(message_id),)).fetchone()
    request = None if message is None else _reply_request(conn, int(task["case_id"]), message)
    if request is None:
        return None
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' AND kind IN (" + marks + ") ORDER BY id",
        (int(request["id"]), *_RESPONSE_KINDS)).fetchall()
    if not rows:
        return None
    row = rows[-1]
    start = str(row["start_date"] or "")[:10]
    if row["paused_from"] is not None or row["status"] not in ("open", "missed") or not start or start > stamp:
        return None
    if start == stamp and row["kind"] == "statutory_response" and conn.execute(
            "SELECT COUNT(*) FROM deadlines WHERE request_id = ? AND kind = 'statutory_response'",
            (int(request["id"]),)).fetchone()[0] > 1:
        return None  # a date a form resubmission opened on the day of the demand: a new date
    return row, request, stamp


def _info_task_holds(conn, parent, last) -> bool:
    """R42b: an open ``more_info`` task of the case answers the pause of *parent*'s own date, or of the chain's current
    date *last*, and that date runs (``_early_restart``): the silence is not one until the task is done or declined."""
    for task in conn.execute("SELECT * FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open' "
                             "ORDER BY id", (int(parent["case_id"]),)).fetchall():
        found = _early_restart(conn, task)
        if found is not None and (int(found[0]["id"]) == int(last["id"]) or int(found[1]["id"]) == int(parent["id"])):
            return True
    return False


# ---------------------------------------------------------------------------
# R44 (the owner's ruling): a date that a pause or a web form changed waits for a person
# ---------------------------------------------------------------------------

#: R44: the reason ``silence_verdict`` gives while a date a pause or a web form changed waits for a person to confirm it.
#: Every caller reads it as ``early``: the letter is held, never cancelled, and no date is written ``missed`` for it.
AWAITS_CONFIRMATION = "the response date was changed by a pause or a web form and waits for a person to confirm it"

#: R44: the ``effect.decision`` of a ``confirm_date`` task a person closed with ``tasks done``.
DATE_CONFIRMED = "date_confirmed"

#: R44: the reason of an unsent reminder cancelled when a person confirms a date that has not passed yet.  It starts with
#: the send gate's prefix, so ``_remind`` plans the reminder again once the confirmed date has passed.
_CONFIRMED_REMINDER = "send gate: a person confirmed the response date; planned again once it passes"


def _chain_requests(conn, root) -> list:
    """R44: every request of the case whose chain root is *root* (the root, its reminders, readdress and ID answers)."""
    return [row for row in conn.execute("SELECT * FROM requests WHERE case_id = ? ORDER BY id", (int(root["case_id"]),))
            if int((_chain_root(conn, row) or row)["id"]) == int(root["id"])]


def _chain_date_rows(conn, root) -> list:
    """R44: the date history of *root*'s chain: every response row (statutory or extended, cancelled and missed
    included) of every request of the chain, oldest first."""
    ids = {int(row["id"]) for row in _chain_requests(conn, root)}
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    return [row for row in conn.execute(
        "SELECT * FROM deadlines WHERE case_id = ? AND kind IN (" + marks + ") ORDER BY id",
        (int(root["case_id"]), *_RESPONSE_KINDS)).fetchall() if row["request_id"] is not None
        and int(row["request_id"]) in ids]


def _date_ran_on(conn, root, day) -> bool:
    """R44b (5): did a date of *root*'s chain still run on *day*: had a response row of the chain started, and had its
    stored date plus the grace not passed?  Only then could a demand that came that day pause it (``_remind`` writes a
    row ``missed`` only after its date plus the grace).  Every row counts, cancelled and missed included: a row a form
    replaced later ran until the form.  A pause only ever moves a stored date later, so a home where an older version
    lost the pause still counts the demand."""
    if day is None:
        return False
    grace = _dt.timedelta(days=_REMINDER_GRACE_DAYS)
    for row in _chain_date_rows(conn, root):
        start, due = _date(row["start_date"]), _date(row["due_date"])
        if start is not None and due is not None and start <= day <= due + grace:
            return True
    return False


def _id_answer_day(conn, letter) -> _dt.date | None:
    """R44b (5): the local day the ID demand that an ID answer letter answers came: the earliest ``id_demand`` incident of
    the case whose message answers the letter's parent (the one attribution rule, ``_reply_request``), else the day the
    letter was made (an older home, or rows made by hand)."""
    days = []
    for incident in conn.execute("SELECT message_id FROM incidents WHERE case_id = ? AND kind = 'id_demand' "
                                 "AND message_id IS NOT NULL ORDER BY id", (int(letter["case_id"]),)).fetchall():
        message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(incident["message_id"]),)).fetchone()
        answered = None if message is None else _reply_request(conn, int(letter["case_id"]), message)
        if answered is not None and str(answered["ref"]) == str(letter["parent_ref"] or ""):
            day = routine._local_date(message["received_at"])
            if day is not None:
                days.append(day)
    return min(days) if days else routine._local_date(letter["created_at"])


def _chain_demands(conn, root) -> list:
    """R44: the demands that paused (or could pause) a date of *root*'s chain, as ids: each ID answer letter of the chain
    (an ID demand came) and each ``more_info`` or ``id_request`` task whose payload names a pause and whose demand is
    about the chain (``_demand_root``).  A pause that ended on the day it began leaves no trace on the row; these do.
    R44b (5): a demand counts only when it came while a date of the chain still ran (``_date_ran_on``): one that came
    after the date was missed paused nothing, so ordinary silence stays automatic."""
    found = [f"r{int(row['id'])}" for row in _chain_requests(conn, root)
             if row["kind"] == "id_wall_reply" and _date_ran_on(conn, root, _id_answer_day(conn, row))]
    for task in conn.execute("SELECT * FROM human_tasks WHERE case_id = ? AND kind IN ('more_info', 'id_request') "
                             "ORDER BY id", (int(root["case_id"]),)).fetchall():
        stamp = json.loads(task["payload_json"] or "{}").get("paused_from")
        if not stamp:
            continue
        demand = _demand_root(conn, task)
        if demand is not None and int(demand[0]["id"]) == int(root["id"]) and _date_ran_on(conn, root, _date(stamp)):
            found.append(f"t{int(task['id'])}")
    return found


def date_changed(conn, root) -> bool:
    """R44 (design 1): has a pause or a web form ever changed the date of *root*'s chain?  Read from the history, never
    from the current row alone: a response row of the chain has or had a pause (``paused_from`` set, ``paused_days``
    > 0), a demand that pauses the date came (``_chain_demands``), or a request of the chain was resubmitted by a web
    form (a second statutory row of one request, or the form's mark in its ``state_reason``).  An extension notice alone,
    a readdress letter alone or a reply changes nothing here: ordinary silence stays automatic."""
    rows = _chain_date_rows(conn, root)
    if any(row["paused_from"] is not None or int(row["paused_days"] or 0) > 0 for row in rows):
        return True
    counted: dict = {}
    for row in rows:
        if row["kind"] == "statutory_response":
            counted[int(row["request_id"])] = counted.get(int(row["request_id"]), 0) + 1
    if any(number > 1 for number in counted.values()):
        return True
    if any("resubmitted by form" in str(row["state_reason"] or "") for row in _chain_requests(conn, root)):
        return True
    return bool(_chain_demands(conn, root))


def date_fingerprint(conn, root) -> str:
    """R44 (design 4): a SHA-256 of *root*'s date history: each response row's id, kind, first day, date, pause start and
    paused days, and the demands of the chain.  A new pause, form, extension, readdress date or a changed date changes
    it; a row's status does not (an ordinary ``open`` -> ``missed`` keeps a confirmation)."""
    rows = [[int(row["id"]), str(row["kind"]), str(row["start_date"] or "")[:10], str(row["due_date"] or "")[:10],
             str(row["paused_from"] or "")[:10], int(row["paused_days"] or 0)] for row in _chain_date_rows(conn, root)]
    return util.sha256_hex(util.canonical_json({"rows": rows, "demands": _chain_demands(conn, root)}).encode("utf-8"))


def _last_confirmation(conn, root) -> dict | None:
    """R44: the effect of the newest ``confirm_date`` task a person closed with ``tasks done`` for *root*, or ``None``."""
    for task in conn.execute("SELECT decision_json FROM human_tasks WHERE kind = 'confirm_date' AND case_id = ? "
                             "AND task_key = ? AND status = 'done' ORDER BY id DESC",
                             (int(root["case_id"]), str(root["ref"]))).fetchall():
        effect = (json.loads(task["decision_json"] or "{}") or {}).get("effect") or {}
        if isinstance(effect, dict) and effect.get("decision") == DATE_CONFIRMED:
            return effect
    return None


def date_confirmed(conn, root) -> bool:
    """R44 (design 3, 4): a person confirmed (or corrected) the date of *root*'s chain and its history has not changed
    since (the fingerprint the confirmation stored equals the current one)."""
    effect = _last_confirmation(conn, root)
    return effect is not None and effect.get("fingerprint") == date_fingerprint(conn, root)


def _confirmed_row_id(conn, root) -> int | None:
    """R44b (4): the id of the response row a person's still-valid confirmation of *root*'s chain wrote its date into
    (``confirm_date``'s ``deadline_id``), or ``None``: no confirmation, or the history changed since (fingerprint)."""
    effect = _last_confirmation(conn, root)
    if effect is None or not str(effect.get("deadline_id") or "").isdigit():
        return None
    if effect.get("fingerprint") != date_fingerprint(conn, root):
        return None
    return int(effect["deadline_id"])


def confirmed_row(conn, deadline) -> bool:
    """R44d (1, 2): the ONE reading of "a person's date owns this row": *deadline* is the response row a person's
    still-valid confirmation of its chain wrote its date into (``_confirmed_row_id``).  For such a chain no other row may
    veto that date: ``chain_current_response`` returns it, ``_chain_extended`` never reads it ``extended``,
    ``_later_date_in_ref_chain`` never gives its reminder to a later date of another letter, and ``_chain_end`` reads
    the chain's response date from it alone."""
    if deadline["kind"] not in _RESPONSE_KINDS or deadline["request_id"] is None:
        return False
    if conn.execute("SELECT 1 FROM human_tasks WHERE kind = 'confirm_date' AND case_id = ? AND status = 'done' LIMIT 1",
                    (int(deadline["case_id"]),)).fetchone() is None:
        return False  # no person ever closed a confirm_date task of the case (the common case: one cheap query)
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(deadline["request_id"]),)).fetchone()
    if request is None:
        return False
    return _confirmed_row_id(conn, _chain_root(conn, request) or request) == int(deadline["id"])


def unconfirmed_changed_date(conn, deadline) -> bool:
    """R44d (3): is *deadline* a response date that a pause or a web form changed and that no person has confirmed?
    True for a response row of a chain whose date was changed (``date_changed``) and is not confirmed, when the row is
    the chain's current date or carries a pause itself.  Such a date is the program's own reckoning: ``_remind`` never
    writes it ``missed`` because a reply came late, and a complaint pack says it is not confirmed instead of saying it
    ended with no reply or with a late one (``complaints._outcome``).  Nothing is held by it."""
    if deadline["kind"] not in _RESPONSE_KINDS or deadline["request_id"] is None:
        return False
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(deadline["request_id"]),)).fetchone()
    if request is None:
        return False
    root = _chain_root(conn, request) or request
    if not date_changed(conn, root) or date_confirmed(conn, root):
        return False
    if deadline["paused_from"] is not None or int(deadline["paused_days"] or 0) > 0:
        return True
    current = chain_current_response(conn, root)
    return current is not None and int(current["id"]) == int(deadline["id"])


def _silence_matters(conn, root, today=None) -> bool:
    """R44 (design 8): can a silence of *root*'s chain still make a letter or a pack?  Not when the case is closed, the
    chain has no live response row, its current date was answered (met or late) or a reply that settles the whole case
    came in time.  R44b (2): a case paused for scope (broker out of scope or disabled) still matters: the pause ends by
    itself once the broker is back, so its silence can still make a letter or a pack, and the gate keeps holding it (a
    pack ``build_ready`` would otherwise build).  Only the task waits for the resume (``_ask_confirmations``)."""
    case = _case_row(conn, root["case_id"])
    if case is None or not _case_open(case):
        return False
    current = chain_current_response(conn, root)
    if current is None or deadline_outcome(conn, current, today)[0] in ("met", "answered_late", "cancelled"):
        return False
    return not _case_wide_reply_in_time(conn, int(root["case_id"]), root)


def _awaits(conn, root, today=None) -> bool:
    """R44: *root*'s chain waits for a person: its date was changed, its silence still matters, and it is not confirmed."""
    return date_changed(conn, root) and _silence_matters(conn, root, today) and not date_confirmed(conn, root)


def _confirmation_roots(conn, request) -> list:
    """R44: the chains whose dates decide the silence of *request*: its own chain, and for an erasure letter (its own
    root) also the chain of the access letter it follows (``parent_ref``)."""
    root = _chain_root(conn, request) or request
    roots = [root]
    if root["kind"] == "erasure_objection" and str(root["parent_ref"] or ""):
        access = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (str(root["parent_ref"]), int(root["case_id"]))).fetchone()
        if access is not None:
            access = _chain_root(conn, access) or access
            if int(access["id"]) != int(root["id"]):
                roots.append(access)
    return roots


def awaiting_confirmation(conn, request, today=None) -> list:
    """R44 (design 2): the ONE predicate of the gate: the chain roots whose changed date must be confirmed by a person
    before a silence letter or pack of *request* may be made or sent (empty: the silence is ordinary, automatic).
    ``silence_verdict`` (the send gate and dry-run, ``_escalate``, the window reading of ``tasks``), ``_remind``,
    ``_chase_missed_dates``, ``_remind_held`` and the silence packs (``silence_pack_awaits``) all read it."""
    return [root for root in _confirmation_roots(conn, request) if _awaits(conn, root, today)]


def _case_roots(conn, case_id) -> list:
    """R44: the chain root of every request of the case that has a response row, once each, oldest first."""
    seen, roots = set(), []
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    for row in conn.execute("SELECT DISTINCT request_id FROM deadlines WHERE case_id = ? AND request_id IS NOT NULL "
                            "AND kind IN (" + marks + ") ORDER BY request_id", (int(case_id), *_RESPONSE_KINDS)).fetchall():
        request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
        if request is None:
            continue
        root = _chain_root(conn, request) or request
        if int(root["id"]) not in seen:
            seen.add(int(root["id"]))
            roots.append(root)
    return roots


def pending_confirmations(conn, case_id, today=None) -> list:
    """R44: the chain roots of the case whose date waits for a person (``_awaits``)."""
    return [root for root in _case_roots(conn, case_id) if _awaits(conn, root, today)]


def silence_pack_awaits(conn, case, today=None) -> bool:
    """R44: does the ``silence_access`` / ``silence_erasure`` pack of this ``escalation_ready`` case wait for a person?
    True when a silence incident of the case's reason names a request whose chain ``awaiting_confirmation`` holds.

    R44d (4): also while a date a person confirmed or corrected for one of those chains (its own, and for an erasure
    letter the access chain too, ``_confirmation_roots``) has not passed with its grace (``confirmed_date_ahead``): a
    person who entered a LATER date said that the older silence was no silence yet, so its pack waits for that date."""
    reason = str(case["stage_reason"] or "")
    if reason not in ("silence_access", "silence_erasure"):
        return False
    for row in conn.execute("SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence' ORDER BY id",
                            (int(case["id"]),)).fetchall():
        detail = json.loads(row["detail_json"] or "{}")
        if detail.get("reason") != reason:
            continue
        request = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                               (str(detail.get("request_ref") or ""), int(case["id"]))).fetchone()
        if request is None:
            continue
        if awaiting_confirmation(conn, request, today):
            return True
        if any(confirmed_date_ahead(conn, root, today) for root in _confirmation_roots(conn, request)):
            return True  # R44d (4)
    return False


def _row_confirmed(conn, row) -> bool:
    """R44 (design 3): is *row* a date of a chain a person confirmed (and whose history has not changed since)?  The
    repair passes (``_restore_kept_dates``, ``_hold_id_only_form_dates``, ``_repause_form_date``,
    ``repause_early_restart``) leave such a row alone: the confirmed date drives the timing."""
    if row["request_id"] is None:
        return False
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
    if request is None:
        return False
    root = _chain_root(conn, request) or request
    return _last_confirmation(conn, root) is not None and date_confirmed(conn, root)


def _confirm_blocked(conn, root) -> str:
    """R44 (design 4): why the date of *root*'s chain cannot be confirmed now ("" when it can): a date of the chain is
    paused, or an open ``more_info`` task of its pause holds it (``_info_task_holds``)."""
    current = chain_current_response(conn, root)
    if current is None:
        return "the request has no live response date"
    if any(row["status"] == "open" and row["paused_from"] is not None for row in _chain_response_rows(conn, root)):
        return "the response date is paused now"
    if _info_task_holds(conn, root, current):
        return _HELD_BY_INFO
    return ""


def _date_explained(conn, root) -> dict:
    """R44 (design 7): how the program worked out the date it shows for *root*'s chain, for the task and ``cases show``."""
    rows = _chain_date_rows(conn, root)
    current = chain_current_response(conn, root)
    firsts: dict = {}
    forms = []
    for row in rows:
        if row["kind"] != "statutory_response":
            continue
        if int(row["request_id"]) in firsts:
            forms.append(str(row["start_date"])[:10])
        else:
            firsts[int(row["request_id"])] = str(row["start_date"])[:10]
    extended = [row for row in rows if row["kind"] == "extended_response"]
    start = firsts.get(int(root["id"])) or (min(firsts.values()) if firsts else None)
    # R44d (5): the days paused on the dates a web form replaced (``_form_day``): their stored paused days, and for a
    # date still paused at the form the days up to the form (``_resumed``, the one rule ``_replaced_value`` follows).
    # They are carried in the date the form kept (F6), so the person needs them to get from the parts to the date shown
    before_form = 0
    for row in rows:
        if current is not None and int(row["id"]) == int(current["id"]):
            continue
        day = _form_day(conn, row)
        if day is None:
            continue
        before_form += _resumed(conn, row, day)[0] if row["paused_from"] is not None else int(row["paused_days"] or 0)
    return {"request_ref": str(root["ref"]), "shown_date": None if current is None else str(current["due_date"])[:10],
            "start_date": start, "paused_days": 0 if current is None else int(current["paused_days"] or 0),
            "paused_before_form": before_form, "form_days": forms,
            # R44d (5): the extension's start day is the request's first day; the date it set is its own date
            "extension_from": str(extended[-1]["start_date"])[:10] if extended else None,
            "extended_date": str(extended[-1]["due_date"])[:10] if extended else None,
            "missed_rows": sum(1 for row in rows if row["status"] == "missed")}


#: R44 (design 7): what the task tells the person; ``{...}`` are filled from ``_date_explained``.
_CONFIRM_NOTE = (
    "The program changed the response date of request {request_ref} because of a pause or a web form, and it will not "
    "send a reminder, an erasure letter or make a \"no reply\" complaint pack for it until you confirm the date. "
    "Date shown: {shown_date}. Worked out from: first day {start_date}; {paused_days} paused day(s) (days the broker "
    "waited for an answer from you){before_form}{forms}{extension}. This date MAY BE WRONG. Known wrong dates: (1) in a "
    "home used with an older version, a second web form over the first can show a date that is too early; (2) after an "
    "extension notice that came after a web form, the days paused before the form can be missing; (3) an extension "
    "notice that came during a pause may have been rejected as late, so no extended date is shown. Work out the right "
    "date: one month from the day the broker received the request (a weekend moves it to the Monday), plus every paused "
    "day; after a web form, never earlier than one month from the form's day plus the days paused after the form; after "
    "an extension notice the broker sent within the first month, two months more. Check it against the letters and "
    "replies in `cases show {case_ref} --reply`. Then run, yourself, at a terminal: {commands}. Already sent letters "
    "and already built packs cannot be undone.")


def _confirm_commands(task_id) -> str:
    return (f"`python -m brokerrights tasks done {task_id} --outcome confirmed` if the date is right, or "
            f"`python -m brokerrights tasks done {task_id} --outcome corrected --date YYYY-MM-DD` with the right date")


def _confirm_payload(conn, root, case, task_id, fingerprint) -> dict:
    info = _date_explained(conn, root)
    forms = "" if not info["form_days"] else "; web form(s) submitted on " + ", ".join(info["form_days"])
    # R44d (5): the extension names the date it set (its row's own date), not the request's first day it counts from
    extension = "" if not info["extended_date"] else f"; an extension notice (extended date {info['extended_date']})"
    before_form = "" if not info["paused_before_form"] else (
        f"; {info['paused_before_form']} day(s) paused before a web form, on the date(s) the form replaced (the form "
        "kept them)")
    commands = _confirm_commands(task_id)
    note = _CONFIRM_NOTE.format(request_ref=info["request_ref"], shown_date=info["shown_date"],
                                start_date=info["start_date"], paused_days=info["paused_days"],
                                before_form=before_form, forms=forms, extension=extension, case_ref=str(case["ref"]),
                                commands=commands)
    return {**info, "fingerprint": fingerprint, "date_note": note, "commands": commands}


#: R44: the states ``cases show`` gives a changed date.
_CONFIRM_STATES = {"waiting": "waits for your confirmation (no reminder, erasure letter or silence pack until then)",
                   "paused": "paused now; the program asks for your confirmation once the pause ends",
                   "confirmed": "confirmed by you", "not_needed": "changed, but its silence no longer matters",
                   # R44b (2): nothing is sent or built while the broker is out of scope; the resume asks
                   "out_of_scope": "waits for your confirmation; the broker is out of scope or disabled, so the program "
                                   "asks once the case resumes (nothing is sent or built until then)"}


def confirmation_view(conn, case_id, today=None) -> list:
    """R44 (design 7): one entry per chain of the case whose date a pause or a web form changed: its state, the date the
    program shows, the date a person confirmed (if any) and the open ``confirm_date`` task."""
    entries = []
    for root in _case_roots(conn, case_id):
        if not date_changed(conn, root):
            continue
        effect = _last_confirmation(conn, root)
        if date_confirmed(conn, root):
            state = "confirmed"
        elif not _silence_matters(conn, root, today):
            state = "not_needed"
        elif _case_row(conn, case_id)["paused_at"] is not None:
            state = "out_of_scope"
        elif _confirm_blocked(conn, root):
            state = "paused"
        else:
            state = "waiting"
        task = conn.execute("SELECT id FROM human_tasks WHERE kind = 'confirm_date' AND case_id = ? AND task_key = ? "
                            "AND status = 'open' ORDER BY id DESC LIMIT 1", (int(case_id), str(root["ref"]))).fetchone()
        current = chain_current_response(conn, root)
        entries.append({"request_ref": str(root["ref"]), "state": _CONFIRM_STATES[state],
                        "shown_date": None if current is None else str(current["due_date"])[:10],
                        "confirmed_date": (effect or {}).get("date") if state == "confirmed" else None,
                        "task_id": None if task is None else int(task["id"])})
    return entries


def _close_confirm_task(conn, task, decision: str, note: str) -> None:
    """R44: the program closes a ``confirm_date`` task it no longer needs (``done``, never ``date_confirmed``)."""
    conn.execute("UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? WHERE id = ?",
                 (util.canonical_json({"outcome": None, "effect": {"decision": decision, "note": note}}),
                  util.utcnow_iso(), int(task["id"])))


def _ask_confirmations(ctx, today, held=frozenset()) -> int:
    """R44 (design 7, 8): exactly one open ``confirm_date`` task per date that waits for a person, every run.

    A chain whose date was changed (``date_changed``), whose silence still matters and that has no valid confirmation
    gets a task (key: the chain root's ref) once its date can be confirmed (not paused, no open ``more_info`` task of
    its pause).  A task whose fingerprint no longer matches (a new pause, form, extension or date) is closed as
    ``voided`` and a new one is opened with the new date; a dismissed task that is still needed is opened again on the
    next run.  A task the chain no longer needs (answered, case closed, broker out of scope, confirmed, or the date is
    paused again) is closed by the program (``not_needed`` or ``voided``).  A held case keeps its task as it is.
    Nothing here confirms anything: only ``tasks done`` does.  Returns the number of tasks opened."""
    conn = ctx.conn
    opened = 0
    with db.transaction(conn):
        for task in conn.execute("SELECT * FROM human_tasks WHERE kind = 'confirm_date' AND status = 'open' "
                                 "ORDER BY id").fetchall():
            case = _case_row(conn, task["case_id"])
            if case is not None and int(case["id"]) in held and _case_open(case) and case["paused_at"] is None:
                continue
            root = None if case is None else conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                                                          (str(task["task_key"]), int(case["id"]))).fetchone()
            if root is None or not _awaits(conn, root, today) or case["paused_at"] is not None:
                # R44b (2): a case paused for scope still holds its letters and pack (``_awaits``), but its task waits for
                # the resume (design 8): the run that resumes the case opens it again, below
                _close_confirm_task(conn, task, "not_needed", "the date no longer waits for a person "
                                    "(confirmed, answered, case closed or the broker is out of scope)")
                continue
            payload = json.loads(task["payload_json"] or "{}")
            if _confirm_blocked(conn, root) or payload.get("fingerprint") != date_fingerprint(conn, root):
                _close_confirm_task(conn, task, "voided", "the date history changed (a pause, a web form, an "
                                    "extension or a new date): a new task shows the new date once it can be confirmed")
        for case in conn.execute("SELECT * FROM cases ORDER BY id").fetchall():
            if not _case_open(case) or case["paused_at"] is not None or int(case["id"]) in held:
                continue
            for root in pending_confirmations(conn, int(case["id"]), today):
                if _confirm_blocked(conn, root):
                    continue  # paused now: the pause and its own task hold the date; asked once it restarts
                if conn.execute("SELECT 1 FROM human_tasks WHERE kind = 'confirm_date' AND case_id = ? AND task_key = ? "
                                "AND status = 'open'", (int(case["id"]), str(root["ref"]))).fetchone() is not None:
                    continue
                fingerprint = date_fingerprint(conn, root)
                task_id = int(conn.execute(
                    "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, created_at) "
                    "VALUES ('confirm_date', ?, ?, ?, '{}', 'open', ?)",
                    (int(case["id"]), str(case["broker_id"]), str(root["ref"]), util.utcnow_iso())).lastrowid)
                conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?",
                             (util.canonical_json(_confirm_payload(conn, root, case, task_id, fingerprint)), task_id))
                opened += 1
    return opened


#: R44d (5): what a refusal of ``tasks done`` says on a held case (a person corrected the class of a handled reply): the
#: program asks nothing there and sends nothing by itself, so it promises no new task.
_HELD_NO_TASK = ("the case is on hold (you corrected the class of a reply), so the program opens no new task and sends "
                 "nothing by itself; follow the case by hand (its `hold` task says what still stands)")


def confirm_date(conn, task, outcome, date, today) -> dict:
    """R44 (design 3, 4, 5): the effect of ``tasks done`` on a ``confirm_date`` task; the caller passed the human gate
    (``safety.require_human``) and owns the transaction.  ``confirmed`` keeps the date shown, ``corrected`` writes the
    date the person entered (``--date``) into the chain's current response row.  Refused (nothing written) when the case
    is closed, the date is paused or held by an open ``more_info`` task, the history changed since the task was opened,
    or the entered date is before the request's first day.  A row stored ``missed`` (older versions wrote it when they
    planned the reminder) is ``open`` again when the confirmed date plus the grace has not passed; every unsent
    reminder of the chain is then cancelled with the send gate's prefix, so ``_remind`` plans it once that date has
    passed.  A sent letter and a built pack stay as they are."""
    case = _case_row(conn, task["case_id"])
    if case is None or not _case_open(case):
        raise UsageError("the case is closed; dismiss the task instead")
    root = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                        (str(task["task_key"]), int(case["id"]))).fetchone()
    if root is None:
        raise UsageError(f"task {task['id']} names request {task['task_key']!r}, which does not exist")
    # R44d (5): a held case is never asked (``_ask_confirmations`` skips it), so its refusal promises no new task
    held = case["held_at"] is not None
    blocked = _confirm_blocked(conn, root)
    if blocked:
        raise UsageError(f"the date of request {root['ref']} cannot be confirmed now: {blocked}; " + (
            _HELD_NO_TASK if held else "the program opens a new task once the pause has ended"))
    payload = json.loads(task["payload_json"] or "{}")
    if payload.get("fingerprint") != date_fingerprint(conn, root):
        raise UsageError(f"the dates of request {root['ref']} changed since this task was opened (a pause, a web form, "
                         "an extension or a new date); " + (
                             _HELD_NO_TASK if held else "the next run of the program opens a new task with the new date"))
    current = chain_current_response(conn, root)
    shown = _date(current["due_date"])
    if outcome == "confirmed":
        if date is not None and date != shown:
            raise UsageError("--outcome confirmed keeps the date shown; to enter another date use --outcome corrected "
                             "--date YYYY-MM-DD")
        chosen = shown
    else:
        if date is None:
            raise UsageError("--outcome corrected needs --date YYYY-MM-DD (the right response date)")
        chosen = date
    # R44b (4): the request's first day is the first day of the chain's first letter, never a later letter's (a
    # readdress letter's own row starts when it was received, after the request's right date may already be)
    start = _date(_date_explained(conn, root)["start_date"]) or _date(current["start_date"])
    if chosen is None or (start is not None and chosen < start):
        raise UsageError(f"the date {chosen} is before the request's first day {start}")
    now = util.utcnow_iso()
    reopened = False
    cancelled = 0
    still_runs = today <= chosen + _dt.timedelta(days=_REMINDER_GRACE_DAYS)
    status = str(current["status"])
    if status == "missed" and still_runs:
        status, reopened = "open", True
    conn.execute("UPDATE deadlines SET due_date = ?, status = ?, updated_at = ? WHERE id = ?",
                 (chosen.isoformat(), status, now, int(current["id"])))
    if still_runs:
        refs = [str(row["ref"]) for row in _chain_requests(conn, root) if row["kind"] != "reminder"]
        for ref in refs:
            cancelled += conn.execute(
                "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? WHERE case_id = ? "
                "AND kind = 'reminder' AND parent_ref = ? AND (state IN ('planned', 'drafted') OR (state = 'failed' "
                "AND state_reason LIKE 'tempfail%' AND attempts < 3))",
                (_CONFIRMED_REMINDER, now, int(case["id"]), ref)).rowcount
    # R44b (4): the row the date was written into stays the chain's current row while the history is unchanged
    # (``chain_current_response`` reads ``deadline_id``), so the entered date drives the timing, earlier or later
    return {"decision": DATE_CONFIRMED, "request_ref": str(root["ref"]), "date": chosen.isoformat(),
            "deadline_id": int(current["id"]),
            "computed": None if shown is None else shown.isoformat(), "fingerprint": date_fingerprint(conn, root),
            "reopened": reopened, "reminders_cancelled": cancelled,
            "note": (f"the response date of {root['ref']} is {chosen.isoformat()}, confirmed by you; the program times "
                     "the reminder, the erasure letter and the complaint pack from it")}


def silence_verdict(conn, parent, today=None, reminder=False):
    """May a letter that exists because of SILENCE go out for *parent* today? (FIX70)

    Returns ``(verdict, reason)``: ``ok`` (the CURRENT response date, an extension included, is
    missed and today is after it plus the grace), ``early`` (not yet: hold the letter) or
    ``obsolete`` (met, answered late, extended or superseded: cancel it).  A *reminder* belongs to the
    letter that holds the chain's current response row: one reminder per chain per missed date (R17-1).
    """
    today = today or util.today_local()
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' AND kind IN ("
        + marks + ") ORDER BY id", (int(parent["id"]), *_RESPONSE_KINDS)).fetchall()
    if not rows:
        return "ok", ""  # no deadline to read: nothing says the silence is not real
    if _case_wide_reply_in_time(conn, int(parent["case_id"]), _chain_root(conn, parent) or parent):
        return "obsolete", f"{_ANSWERED} (a reply that settles the case reached it in time)"  # R18-B
    # the silence is read against the chain's CURRENT response date, not the date of this letter alone (R16-1)
    last = chain_current_response(conn, parent) or rows[-1]
    moved = len(rows) > 1 or int(last["request_id"]) != int(parent["id"])
    outcome = deadline_outcome(conn, last, today)[0]
    if outcome in ("met", "answered_late"):
        return "obsolete", f"{_ANSWERED} ({outcome.replace('_', ' ')})"
    # a paused date of THIS letter holds the silence letter too, whichever date of the chain is the current one (R23, I2)
    if outcome == "paused" or any(row["status"] == "open" and row["paused_from"] for row in rows):
        return "early", "the response date is paused"
    # R42b: a date v0.3.1 to v0.4.1 restarted while a more_info task of its own pause is open: held, never cancelled
    if _info_task_holds(conn, parent, last):
        return "early", _HELD_BY_INFO
    # R44 (the owner's ruling): a date a pause or a web form changed is not read until a person confirmed it.  Held,
    # before the moved/obsolete and grace readings below: no caller turns it into cancelled, obsolete or missed
    if awaiting_confirmation(conn, parent, today):
        return "early", AWAITS_CONFIRMATION
    if outcome != "missed":
        if moved:
            return "obsolete", f"the response date moved to {last['due_date']} (extended or superseded)"
        return "early", f"the response date {last['due_date']} has not passed"
    due = _date(last["due_date"])
    if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
        return "early", f"today is not after the response date {last['due_date']} plus the grace"
    if reminder and int(last["request_id"]) != int(parent["id"]):
        return "obsolete", f"the response date {last['due_date']} belongs to another letter of the chain"
    return "ok", ""


def confirmed_date_ahead(conn, parent, today=None) -> str:
    """R44b: why a silence letter of *parent* is held rather than cancelled when ``silence_verdict`` reads its date as
    moved (``obsolete``): the chain's current row is the one a person's still-valid confirmation wrote its
    date into (``_confirmed_row_id``), and that date has not passed.  The send gate (``mailer.silence_gate``) holds an
    erasure letter an older version queued on the earlier silence until then; cancelling it would lose it, as its
    window already ended.  "" when it does not apply.

    R44d (4): the same reading holds the "no reply" pack of an older silence (``silence_pack_awaits``) and refuses
    ``cases release-erasure`` while the confirmed date, plus the two days of grace, is ahead: a silence counts only after
    the date plus the grace, as everywhere else (``silence_verdict``)."""
    today = today or util.today_local()
    current = chain_current_response(conn, parent)
    if current is None or _confirmed_row_id(conn, _chain_root(conn, parent) or parent) != int(current["id"]):
        return ""
    if deadline_outcome(conn, current, today)[0] not in ("open", "missed"):
        return ""  # answered (in time or late) or cancelled: no silence waits for this date
    due = _date(current["due_date"])
    if due is None or today > due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
        return ""
    return (f"the response date {str(current['due_date'])[:10]} a person confirmed has not passed "
            f"(with its {_REMINDER_GRACE_DAYS} days of grace)")


def _due_after_pause(deadline, paused_days: int) -> _dt.date:
    start = _date(deadline["start_date"])
    if deadline["kind"] == "extended_response":
        return clock.extended_due(start, paused_days)
    return clock.response_due(start, paused_days)


def _form_day(conn, old) -> _dt.date | None:
    """R43d: the day a form resubmission replaced the response row *old*, or ``None`` when no form replaced it.

    ``tasks._fx_web_form`` opens its statutory row right after it writes the rows it replaces ``cancelled`` or ``missed``,
    so the row that replaced *old* is the next response row of the same request, and the form's day is that row's first
    day.  An extension notice also cancels a statutory row and keeps its ``paused_from`` (``_fx_extension``), but the row
    after it is then an extended row, which carries that pause itself: such a row was not replaced by a form."""
    after = conn.execute(
        "SELECT kind, start_date FROM deadlines WHERE request_id = ? AND id > ? AND kind IN (?, ?) ORDER BY id LIMIT 1",
        (int(old["request_id"]), int(old["id"]), *_RESPONSE_KINDS)).fetchone()
    if after is None or after["kind"] != "statutory_response":
        return None
    return _date(after["start_date"])


def _replaced_value(conn, old, day) -> _dt.date | None:
    """R43d: what the response row *old* is worth to a form resubmission submitted on *day* that replaces it, before any
    weekend roll: its stored date, or, when it is paused, what it would have been had its pause ended on *day*
    (``_resumed``, the one rule ``_resume_one`` follows).  Before R43d a paused row was worth its stored date, so the days
    its pause had lasted before the form were lost from the date the form kept.  *day* ``None`` = not replaced by a form."""
    if old["paused_from"] is None or day is None:
        return _date(old["due_date"])
    return _resumed(conn, old, day)[2]


def _kept_date(conn, deadline) -> _dt.date | None:
    """R43 (F1): the old date a form resubmission kept for this row, or ``None``.

    ``tasks._fx_web_form`` opens the new statutory row with the later of a month from the form and the date of each open
    response row it replaces (an accepted extension, say).  The rows it replaced are cancelled or missed and their date
    is never written again, so the kept date is read from them: the latest date of an older response row of the same
    request, when it is later than a month from this row's own first day.  A first row of a request has no older row,
    and an extended row is never a form's row.  The row's own stored date is not read: before R43 it was, and a pause
    that did not start on the form's day (a question after the form) lost the kept date (``_resume_one``).  R43b (2): only
    a row the form can have replaced counts: the form keeps the rows open when it is submitted and writes each of them
    ``cancelled`` or ``missed``, so an older row in another state (an extended row already ``met`` before the form, say)
    was never kept and is not read.  R43d: a replaced row that keeps its ``paused_from`` (v0.3.1 to v0.4.2 wrote it so as
    well, ``missed`` before R42f) is worth what it would have been had its pause ended on the day of the form that replaced
    it (``_replaced_value``); a chain of forms counts each day once, as each row's worth ends on the next form's day."""
    if deadline["kind"] != "statutory_response" or deadline["request_id"] is None:
        return None
    kept = None
    for old in conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND id < ? AND kind IN (?, ?) "
        "AND status IN ('cancelled', 'missed')",
        (int(deadline["request_id"]), int(deadline["id"]), *_RESPONSE_KINDS)).fetchall():
        value = _replaced_value(conn, old, _form_day(conn, old))  # R43d
        if value is not None and (kept is None or value > kept):
            kept = value
    if kept is None or kept <= _due_after_pause(deadline, 0):
        return None
    return kept


def _resumed(conn, deadline, on: _dt.date):
    """R43d: the date calculation of ``_resume_one``, pure (it writes nothing): ``(paused_days, due, carry)`` for
    *deadline* when its pause ends on *on* (a row that is not paused keeps its days).

    ``due`` is the date ``_resume_one`` writes.  R42e (G1): a form resubmission keeps the old date when it is later than a
    month from the form (tasks._fx_web_form); every paused day moves that kept date on too, so the recorded date never
    comes before it.  R43 (F1): every pause of the row counts, not only one that starts on the form's day (a question after
    the form shortened it to a month from the form plus the days), and the date is the kept date plus ALL paused days,
    rolled off a weekend once, as the ordinary date is (``_kept_date``).  A date already recorded later is never moved back.
    ``carry`` is what a form submitted on *on* that replaces the row keeps, before the weekend roll (``_replaced_value``):
    the kept date plus all paused days for a row that has one, else the stored date plus the days of the pause that ends on
    *on* (the stored date already holds the earlier ones).  It is the rule ``_kept_date`` always had: the kept date is the
    stored date of the replaced row and every paused day is added to it once, rolled off a weekend once at the end."""
    row = dict(deadline)
    before = int(row["paused_days"] or 0)
    if row["paused_from"] is not None:
        on = max(on, _date(row["paused_from"]))
    paused_days = clock.resume(row, on)
    due = _due_after_pause(deadline, paused_days)
    stored = _date(deadline["due_date"])
    carry = (stored or due) + _dt.timedelta(days=paused_days - before)
    kept = _kept_date(conn, deadline)
    if kept is not None:
        carry = kept + _dt.timedelta(days=paused_days)
        due = max(due, clock.roll_weekend(carry), stored or due)
    return paused_days, due, carry


def _resume_one(conn, deadline, on: _dt.date) -> None:
    paused_days, due, _carry = _resumed(conn, deadline, on)  # R43d: one rule, also for the date a form keeps
    conn.execute(
        "UPDATE deadlines SET paused_from = NULL, paused_days = ?, due_date = ?, "
        "updated_at = ? WHERE id = ?",
        (paused_days, due.isoformat(), util.utcnow_iso(), int(deadline["id"])))


def _resume_date(conn, deadline):
    """The date a paused deadline restarts, or ``None`` while it must stay paused.

    R42: the date restarts only when every demand of THIS pause is answered, on the day the last one was answered.  An
    open ``more_info`` task of the case keeps it paused, whatever ID answer is on file.  An ID answer (the sent
    ``id_wall_reply`` of the request) answers only a pause that had begun when it reached the broker: one received
    before ``paused_from`` answered an earlier pause, which it ended then, and it never ends a later one.  Before R42
    the sent ID answer was read first and returned at once, so an information demand after an answered ID demand (or
    while its letter was going out) lost its pause in the same run.  The days of earlier pauses are already in
    ``paused_days``; ``_resume_one`` adds this pause's days to them.
    R42e (G2): a ``more_info`` task of this pause (its stamp, or the form pause it names, ``_FORM_PAUSE``) answers it
    only when done; when the last such task closed was DISMISSED the date stays paused whatever ID answer is on file, in
    either order of the two demands (health H024 names it).  Before R42e an ID answer received on or after the stamp
    restarted it once the task was dismissed.  A task of this pause done later than the dismissed one still restarts it.
    """
    request = None
    if deadline["request_id"] is not None:
        request = conn.execute("SELECT ref FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
    paused = _date(deadline["paused_from"])
    answers = []
    if request is not None:
        sent = conn.execute(
            "SELECT receipt_date FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' "
            "AND parent_ref = ? AND state = 'sent' AND receipt_date IS NOT NULL "
            "ORDER BY id LIMIT 1", (deadline["case_id"], request["ref"])).fetchone()
        on = None if sent is None else _date(sent["receipt_date"])
        if on is not None and (paused is None or on >= paused):  # R42: an answer to an earlier pause is not this one's
            answers.append(on)
    waiting = conn.execute(
        "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' "
        "AND (state NOT IN ('sent', 'cancelled', 'failed', 'bounced') OR (state = 'failed' "
        "AND state_reason LIKE 'tempfail%' AND attempts < 3))",  # a tempfail awaits its retry (FIX74)
        (deadline["case_id"],)).fetchone()
    open_task = conn.execute(
        "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'",
        (deadline["case_id"],)).fetchone()
    if waiting is not None or open_task is not None:
        return None
    for task in conn.execute(
            "SELECT status, done_at, payload_json FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
            "AND status IN ('done', 'dismissed') AND done_at IS NOT NULL ORDER BY done_at DESC, id DESC",
            (deadline["case_id"],)).fetchall():
        on = routine._local_date(task["done_at"])
        payload = json.loads(task["payload_json"])
        mine = payload.get("paused_from")
        ours = deadline["paused_from"] in (mine, *(payload.get(_FORM_PAUSE) or ()))  # R42e/R42g: or any form date it held
        if task["status"] == "dismissed":
            if ours:
                return None  # R42e (G2): this pause's last task was dismissed: paused whatever ID answer, H024 names it
            continue
        # A task answers only the pause it was opened for (FIX74); a task row from before the
        # stamp existed has none and still counts.
        if on is not None and (mine is None or ours):
            answers.append(on)
            break
    # R42: the last answer restarts the date (an ID answer and this pause's task: whichever came later)
    return max(answers) if answers else None


#: R42e (G1): the payload key of a ``more_info`` task that names the pause of a date a form resubmission opened while the
#: task was open (``hold_form_date``).  The task answers that pause as well as its own (``paused_from``, FIX74).
#: R42g: a list of days, one per such date: two form dates of one chain (the first letter's and its readdress letter's)
#: can wait for the same task, and before R42g the second overwrote the first, which then stayed paused for good.
_FORM_PAUSE = "form_paused_from"


def _demand_root(conn, task):
    """R42e (G1): ``(root, message)`` for a ``more_info`` task: the first letter of the chain whose request the broker's
    demand answers, by the one attribution rule (payload ``message_id``, ``_reply_request``), or ``None`` (a task
    ``_unfreeze_pause`` opens names no message).  One request is one chain: its letter, reminders, readdress letters and
    ID answers (``_chain_root``); the erasure letter and a letter by hand are requests of their own."""
    message_id = str(json.loads(task["payload_json"] or "{}").get("message_id") or "")
    if not message_id.isdigit() or task["case_id"] is None:
        return None
    message = conn.execute("SELECT * FROM messages WHERE id = ?", (int(message_id),)).fetchone()
    request = None if message is None else _reply_request(conn, int(task["case_id"]), message)
    if request is None:
        return None
    return _chain_root(conn, request) or request, message


def _mark_form_pause(conn, row, day, tasks) -> None:
    """R42e (G1): pause *row* from *day*, and name that pause in each of *tasks* (``_FORM_PAUSE``).  R42g: the day is
    added to the days the task already names, read from the stored row (a caller's row may be older)."""
    conn.execute("UPDATE deadlines SET paused_from = ?, updated_at = ? WHERE id = ?",
                 (day, util.utcnow_iso(), int(row["id"])))
    for task in tasks:
        stored = conn.execute("SELECT payload_json FROM human_tasks WHERE id = ?", (int(task["id"]),)).fetchone()
        payload = json.loads(stored["payload_json"] or "{}")
        days = payload.get(_FORM_PAUSE) or []
        payload[_FORM_PAUSE] = days if day in days else days + [day]
        conn.execute("UPDATE human_tasks SET payload_json = ? WHERE id = ?",
                     (util.canonical_json(payload), int(task["id"])))


def hold_form_date(conn, row, today) -> bool:
    """R42e (G1): pause from *today* the statutory row a form resubmission has just opened (``tasks._fx_web_form``) while a
    demand about the same request is not answered yet; True when it did.  The caller owns the transaction.

    v0.3.1 to v0.4.2 before R42e cancelled the paused row (or left it missed) and opened this row running, so nothing held
    it: a reminder, the erasure letter and a silence pack could follow while the broker's question was open (I32).  Now
    the row is paused when an open ``more_info`` task answers a demand about the same request (``_demand_root``: a task
    about another request never holds it), or when an ID answer to that request is still on its way (the letters
    ``_resume_date`` waits for: not sent, cancelled, bounced or lost).  It is paused from the form's day, so a restart adds
    only the days from then on.  ``_resume_date`` restarts it when the task is done or declined (its payload names this
    pause, ``_FORM_PAUSE``) and the ID answer reached the broker on or after that day; a dismissed task leaves it paused
    with H024, as for any date.  ``_resume_one`` keeps a later old date the form kept, moved on by the same days."""
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
    if request is None:
        return False
    root = _chain_root(conn, request) or request
    tasks = []
    for task in conn.execute("SELECT * FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open' "
                             "ORDER BY id", (int(row["case_id"]),)).fetchall():
        found = _demand_root(conn, task)
        if found is not None and int(found[0]["id"]) == int(root["id"]):
            tasks.append(task)
    waiting = conn.execute(  # the request's own ID answer, as _resume_date reads it (parent_ref = the request)
        "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND parent_ref = ? "
        "AND (state NOT IN ('sent', 'cancelled', 'failed', 'bounced') OR (state = 'failed' "
        "AND state_reason LIKE 'tempfail%' AND attempts < 3))", (int(row["case_id"]), str(request["ref"]))).fetchone()
    if not tasks and waiting is None:
        return False
    _mark_form_pause(conn, row, today.isoformat(), tasks)
    return True


def _repause_form_date(conn, task) -> bool:
    """R42e (G1): a home from before R42e whose form resubmission opened a running date under this open task: pause that
    date from its first day (the form's day), as ``hold_form_date`` would have; R42g: every such date, True when it paused
    at least one (before R42g it stopped at the first, so a second form date of the chain kept running).  Only a
    statutory row still open (a row already written missed may have had its reminder: a known issue), not paused, of a
    request of the task's chain, that started on or after the day of the demand and after an older response row of the
    same request (a form resubmission; the first date of a request is never one, and a demand that came after the form
    paused that date itself).  The row keeps its paused days (R43c: the R43b reset to 0 is gone; it also erased days a
    pause from before the form's day had counted).  A day the row was already paused since the form is then counted again
    by the pause from that day, so its date can come later, never earlier (a known issue)."""
    found = _demand_root(conn, task)
    if found is None:
        return False
    root, message = found
    since = str(json.loads(task["payload_json"] or "{}").get("paused_from") or "")[:10] or str(
        routine._local_date(message["received_at"]) or "")
    if not since:
        return False
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    paused = False  # R42g: every such date (the first letter's and its readdress letter's form), not only the first
    for row in conn.execute(
            "SELECT d.* FROM deadlines d WHERE d.case_id = ? AND d.kind = 'statutory_response' AND d.status = 'open' "
            "AND d.paused_from IS NULL AND d.start_date >= ? AND EXISTS (SELECT 1 FROM deadlines o "
            "WHERE o.request_id = d.request_id AND o.id < d.id AND o.kind IN (" + marks + ")) ORDER BY d.id",
            (int(task["case_id"]), since, *_RESPONSE_KINDS)).fetchall():
        request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
        if (request is not None and int((_chain_root(conn, request) or request)["id"]) == int(root["id"])
                and not _row_confirmed(conn, row)):  # R44: a date a person confirmed is never paused again by a repair
            _mark_form_pause(conn, row, str(row["start_date"])[:10], [task])
            paused = True
    return paused


def repause_early_restart(conn, task) -> bool:
    """R42b: pause again the date that v0.3.1 to v0.4.1 restarted while this open ``more_info`` task of its pause is
    open.  True when it changed the row.  The caller owns the transaction.

    The old rule (``_resume_date`` read the request's first sent ID answer before anything else) restarted the date on
    ``max(that answer's receipt day, paused_from)`` (``_resume_one``) and added the days up to it to ``paused_days``.
    The repair gives the row back the pause it had: ``paused_from`` = the task's stamp, those days taken off again (so
    they are counted once, when the task is done), and a row ``_remind`` already wrote ``missed`` is ``open`` again (the
    date it passed was not the real one).  Then it is exactly the row v0.4.2 would have kept: ``_resume_date`` restarts
    it when the task is done or declined, and a dismissed task leaves it paused with H024, as in any home.  Only a
    pause that is the task's own (``_early_restart``) on an open, unheld case, whose silence is not answered, whose
    request has a sent ID answer (without one the old rule restarted nothing), and whose ``paused_days`` holds at least
    those days; any other row is left as it is and ``silence_verdict`` still holds its letters while the task is open.
    Every run calls it (``_repause_early_restarts``), and so do ``tasks done`` and ``tasks dismiss`` before they close a
    ``more_info`` task, so a task worked before the first run after the upgrade finds its date repaired too.  A row the
    old rule restarted is found only while its task is open: a task finished or dismissed before the upgrade cannot be
    told from one whose date was rightly restarted."""
    if task["kind"] != "more_info" or task["status"] != "open" or task["case_id"] is None:
        return False
    case = _case_row(conn, task["case_id"])
    if case is None or not _case_open(case) or case["held_at"] is not None:
        return False
    if _repause_form_date(conn, task):  # R42e (G1): a form's date that ran under this task is paused from its first day
        return True
    found = _early_restart(conn, task)
    if found is None:
        return False
    row, request, stamp = found
    if deadline_outcome(conn, row)[0] not in ("open", "missed"):
        return False  # met, answered late or extended: no silence of it is left to hold
    if _row_confirmed(conn, row):
        return False  # R44: a date a person confirmed is never paused again by a repair
    sent = conn.execute(
        "SELECT receipt_date FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' "
        "AND parent_ref = ? AND state = 'sent' AND receipt_date IS NOT NULL "
        "ORDER BY id LIMIT 1", (int(row["case_id"]), str(request["ref"]))).fetchone()  # the old rule's answer
    paused = _date(stamp)
    answer = None if sent is None else _date(sent["receipt_date"])
    if paused is None or answer is None:
        return False  # with no sent ID answer the old rule restarts nothing either: not its row
    counted = max(0, (answer - paused).days)  # the days the old restart added for this pause
    if int(row["paused_days"] or 0) < counted:
        return False
    conn.execute(
        "UPDATE deadlines SET paused_from = ?, paused_days = ?, status = 'open', updated_at = ? WHERE id = ?",
        (stamp, int(row["paused_days"] or 0) - counted, util.utcnow_iso(), int(row["id"])))
    return True


def _repause_early_restarts(conn) -> int:
    """R42b: ``repause_early_restart`` for every open ``more_info`` task, in one transaction."""
    count = 0
    with db.transaction(conn):
        for task in conn.execute("SELECT * FROM human_tasks WHERE kind = 'more_info' AND status = 'open' "
                                 "ORDER BY id").fetchall():
            count += int(repause_early_restart(conn, task))
    return count


def _restore_kept_dates(conn) -> int:
    """R43 (F1), homes used with a version before 0.4.3: the date of a form resubmission that kept a later old date and
    was restarted after a pause that did not start on the form's day was written as a month from the form plus the
    paused days, and the kept date was lost.  The date it should have is rebuilt without doubt from what is stored: the
    kept date stays in the replaced rows (``_kept_date``) and the row keeps all its paused days, so the date is
    ``_resume_one``'s own: the later of the ordinary date and the kept date plus every paused day, rolled off a weekend
    once.  Only a statutory row of an open case that is open, not paused now; a paused row gets that date when it
    restarts.  R43d: also a row that never had a paused day of its own (before R43d only one restarted at least once,
    ``paused_days`` > 0): a row a form opened while the row it replaced was paused lost the days of that pause before the
    form (``_kept_date`` now counts them), whether or not it was paused itself later.  The date is ``_resumed``'s, the one
    rule of ``_resume_one``.  In a healthy home it equals the stored date (a form of v0.4.3 stores the same date,
    ``tasks._fx_web_form``), so nothing moves.  A row whose stored date is that late or later is
    left alone, so a second run changes nothing.  R43b (4): a row already written ``missed`` is opened again with that date
    only when nothing of its silence has left (``_reminder_only_drafted``: its reminder is planned, drafted or waiting for
    a retry, none went, no pack) and that date has not passed; its unsent reminder is cancelled by the send gate's rule
    (``_cancel_reopened_reminders``), so ``_remind`` plans it again once the restored date has passed.  Before R43b such a
    row was left ``missed`` and the send gate let its reminder go before the restored date.  Any other ``missed`` row may
    have had its reminder (a known issue).  Every run calls it after the two repause passes and before any date is read
    (``_resume_paused``): a row those passes pause again gets its date when it restarts."""
    count = 0
    today = util.today_local()
    with db.transaction(conn):
        for row in conn.execute("SELECT * FROM deadlines WHERE kind = 'statutory_response' AND status IN ('open', "
                                "'missed') AND paused_from IS NULL ORDER BY id").fetchall():  # R43d: paused_days 0 too
            case = _case_row(conn, row["case_id"])
            kept = None if case is None or not _case_open(case) else _kept_date(conn, row)
            if kept is None or _row_confirmed(conn, row):  # R44: a date a person confirmed is never moved
                continue
            due = _resumed(conn, row, today)[1]  # R43d: _resume_one's own rule; the row is not paused, so on is not read
            stored = _date(row["due_date"])
            if row["status"] == "missed":
                if due < today:  # R43b (4): the restored date has passed too, so the date stays missed
                    continue
                if not _reminder_only_drafted(conn, row):  # R43b (4): its reminder may have gone, or a pack was made
                    continue
                conn.execute("UPDATE deadlines SET status = 'open', due_date = ?, updated_at = ? WHERE id = ?",
                             (due.isoformat(), util.utcnow_iso(), int(row["id"])))
                _cancel_reopened_reminders(conn, row)
                count += 1
                continue
            if stored is not None and stored >= due:
                continue
            conn.execute("UPDATE deadlines SET due_date = ?, updated_at = ? WHERE id = ?",
                         (due.isoformat(), util.utcnow_iso(), int(row["id"])))
            count += 1
    return count


def _id_answer_holds_form_date(conn, row) -> bool:
    """R43 (F2): would ``hold_form_date`` have paused this form date for the request's ID answer?  True when an ID answer
    to the row's request (``parent_ref`` = that request, as ``hold_form_date`` reads it) already existed when the form
    was submitted (the letter was written no later than the row) and either (a) it is still on its way (not sent,
    cancelled, bounced or lost: ``send_unknown`` and a tempfail with tries left count as on its way), or (b) it was sent
    and reached the broker after the form's day.  An ID demand that came after the form paused the form's date itself."""
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
    start = _date(row["start_date"])
    if request is None or start is None:
        return False
    for letter in conn.execute(
            "SELECT * FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' AND parent_ref = ? AND created_at <= ? "
            "ORDER BY id", (int(row["case_id"]), str(request["ref"]), str(row["created_at"]))).fetchall():
        state = str(letter["state"])
        retry = (state == "failed" and str(letter["state_reason"] or "").startswith("tempfail")
                 and int(letter["attempts"] or 0) < 3)
        if retry or state not in ("sent", "cancelled", "failed", "bounced"):
            return True  # (a) still on its way
        reached = _date(letter["receipt_date"])
        if state == "sent" and reached is not None and reached > start:
            return True  # (b) it reached the broker after the form's day
    return False


def _reminder_only_drafted(conn, row) -> bool:
    """R43 (F2): a form date the old version wrote ``missed`` when it planned the reminder, and nothing of that silence
    has left: the row is its chain's current date, a reminder of its request is planned, drafted or waiting for a retry,
    none is sending, unknown or sent, and the case has no complaint pack that is not withdrawn."""
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
    current = None if request is None else chain_current_response(conn, request)
    if current is None or int(current["id"]) != int(row["id"]):
        return False
    reminders = conn.execute("SELECT state, state_reason, attempts FROM requests WHERE case_id = ? AND kind = 'reminder' "
                             "AND parent_ref = ?", (int(row["case_id"]), str(request["ref"]))).fetchall()
    unsent = [r for r in reminders if r["state"] in ("planned", "drafted") or (
        r["state"] == "failed" and str(r["state_reason"] or "").startswith("tempfail") and int(r["attempts"] or 0) < 3)]
    if not unsent or any(r["state"] in ("sending", "send_unknown", "sent") for r in reminders):
        return False
    return conn.execute("SELECT 1 FROM complaints WHERE case_id = ? AND status != 'withdrawn'",
                        (int(row["case_id"]),)).fetchone() is None


#: R43b (5): the reason of a reminder cancelled when a repair opens its ``missed`` date again.  It starts with the send
#: gate's prefix, so ``_remind`` (and ``_date_reminded``) treat it as a reminder the gate cancelled and plan it again for
#: the date once that date has passed, and nothing else reads it as a letter still waiting (``tasks._something_follows``).
_REOPENED_REMINDER = "send gate: the response date was opened again by the v0.4.3 repair; planned again once it passes"


def _cancel_reopened_reminders(conn, row) -> None:
    """R43b (5): cancel every unsent reminder of *row*'s request (planned, drafted, or waiting for a tempfail retry: the
    ones ``_reminder_only_drafted`` found) when a repair opens the ``missed`` row again.  Before R43b the reminder stayed
    drafted: the send gate held it while the date was paused, but if the ID answer then failed or was cancelled the date
    stayed paused for good and the reminder waited for ever, counted as a letter that still follows the case."""
    request = conn.execute("SELECT ref FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()  # R43b (5)
    if request is None:
        return
    conn.execute(
        "UPDATE requests SET state = 'cancelled', state_reason = ?, updated_at = ? WHERE case_id = ? AND kind = 'reminder' "
        "AND parent_ref = ? AND (state IN ('planned', 'drafted') OR (state = 'failed' AND state_reason LIKE 'tempfail%' "
        "AND attempts < 3))", (_REOPENED_REMINDER, util.utcnow_iso(), int(row["case_id"]), str(request["ref"])))


def _form_pause_tasks(conn, row) -> list:
    """R43b (1): the ``more_info`` tasks ``hold_form_date`` would have named in the pause of this form date on the form's
    day: the tasks of the case whose demand is about the same request's chain (``_demand_root``) that are open now, or
    were done or dismissed when or after the form was submitted.  R43c (2): that moment is the row's ``created_at`` and
    the task's ``done_at`` (both ``util.utcnow_iso``), compared as instants, a tie counting; R43b compared local days, so
    a task closed earlier on the form's day was named and froze the date.  A task closed before the form was not open
    when the form was submitted."""
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(row["request_id"]),)).fetchone()
    created = _instant(row["created_at"])
    if request is None:
        return []
    root = _chain_root(conn, request) or request
    found = []
    for task in conn.execute("SELECT * FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
                             "AND status IN ('open', 'done', 'dismissed') ORDER BY id", (int(row["case_id"]),)).fetchall():
        if task["status"] != "open":
            closed = _instant(task["done_at"])
            if closed is None or created is None or closed < created:  # R43c (2): closed before the form was submitted
                continue
        demand = _demand_root(conn, task)
        if demand is not None and int(demand[0]["id"]) == int(root["id"]):
            found.append(task)
    return found


def _hold_id_only_form_dates(conn) -> int:
    """R43 (F2), homes used with v0.3.1 to v0.4.1: a form resubmitted while only the request's ID answer was open (no
    ``more_info`` task) opened its date running, and the v0.4.2 repair (``_repause_early_restarts``) looks at open
    ``more_info`` tasks only, so that date kept running.  This pass pauses it from its first day (the form's), as
    ``hold_form_date`` does now: ``_resume_paused`` then restarts it when the ID answer reached the broker, in the same
    run when that already happened, adding the days from the form to that day.  Only a statutory row of an open case
    that is not held, after an older response row of its request, not paused, that never had a paused day
    (``paused_days`` = 0: no day can be counted twice, and once restarted the row has its days and is never taken
    again), whose ID answer ``_id_answer_holds_form_date``.  The row is ``open``, or ``missed`` with only an unsent
    reminder (``_reminder_only_drafted``): it is open again and that reminder is cancelled by the send gate's rule
    (R43b (5), ``_cancel_reopened_reminders``), so ``_remind`` plans it again once the restarted date has passed.  A row
    with paused days, or missed after its reminder went, is left as it is (a known issue).  R43b (1): the pause names the
    ``more_info`` tasks ``hold_form_date`` would have named when the form was submitted (``_form_pause_tasks``; R43c:
    by instant, not by day), so such a task done
    later restarts the date on that day and one dismissed leaves it paused (H024); before R43b the pause named none, so
    the task's end was not read and the ID answer alone restarted the date."""
    count = 0
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    with db.transaction(conn):
        for row in conn.execute(
                "SELECT d.* FROM deadlines d WHERE d.kind = 'statutory_response' AND d.status IN ('open', 'missed') "
                "AND d.paused_from IS NULL AND IFNULL(d.paused_days, 0) = 0 AND EXISTS (SELECT 1 FROM deadlines o "
                "WHERE o.request_id = d.request_id AND o.id < d.id AND o.kind IN (" + marks + ")) ORDER BY d.id",
                _RESPONSE_KINDS).fetchall():
            case = _case_row(conn, row["case_id"])
            if case is None or not _case_open(case) or case["held_at"] is not None:
                continue
            if row["status"] == "missed" and not _reminder_only_drafted(conn, row):
                continue
            if _row_confirmed(conn, row):  # R44: a date a person confirmed is never paused again by a repair
                continue
            if not _id_answer_holds_form_date(conn, row):
                continue
            if row["status"] == "missed":
                _cancel_reopened_reminders(conn, row)  # R43b (5)
            conn.execute("UPDATE deadlines SET status = 'open', updated_at = ? WHERE id = ?",
                         (util.utcnow_iso(), int(row["id"])))
            _mark_form_pause(conn, row, str(row["start_date"])[:10], _form_pause_tasks(conn, row))
            count += 1
    return count


def _resume_paused(ctx) -> int:
    conn = ctx.conn
    _repause_early_restarts(conn)  # R42b: a date v0.3.1 to v0.4.1 restarted too early is paused again first
    _hold_id_only_form_dates(conn)  # R43 (F2): a form date that ran while only the ID answer was open is paused
    _restore_kept_dates(conn)  # R43 (F1): a date restarted without the kept date gets it back; R43b (3): after both
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND paused_from IS NOT NULL "
        "AND kind IN (" + marks + ") ORDER BY id", _RESPONSE_KINDS).fetchall()
    count = 0
    for deadline in rows:
        on = _resume_date(conn, deadline)
        if on is None:
            continue
        with db.transaction(conn):
            _resume_one(conn, deadline, on)
        count += 1
    return count


_HELD_REMINDER_PREFIX = "held_reminder:"


def _held_reminder_due(conn, deadline) -> bool:
    """True when a missed response deadline still owes its reminder after a pause (FIX55).

    All must hold: the case is not closed; no later response deadline of the same request
    exists (that one supersedes it); no substantive reply was recorded for the request; and no
    reminder of any state exists for it.
    """
    if deadline["status"] != "missed" or deadline["kind"] not in _RESPONSE_KINDS:
        return False
    request = conn.execute("SELECT * FROM requests WHERE id = ?",
                           (deadline["request_id"],)).fetchone()
    case = _case_row(conn, deadline["case_id"])
    if request is None or case is None or not _case_open(case):
        return False
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    if conn.execute(
            "SELECT 1 FROM deadlines WHERE request_id = ? AND id > ? AND status != 'cancelled' "
            "AND kind IN (" + marks + ")",
            (int(request["id"]), int(deadline["id"]), *_RESPONSE_KINDS)).fetchone() is not None:
        return False
    current = chain_current_response(conn, request)
    if current is not None and int(current["id"]) != int(deadline["id"]):
        return False  # the chain's current response row owns the reminder (R17-1)
    if _substantive_reply(conn, int(case["id"]), request):
        return False
    return conn.execute(
        "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ?",
        (int(case["id"]), str(request["ref"]))).fetchone() is None


def _resume_case(conn, case, today) -> int:
    """Clear a case's pause; our own dates move, the statutory deadlines never do.

    A scope or disable pause never moves ``statutory_response`` or ``extended_response``: a
    legal deadline that passes during the pause stays missed, on its original date. Only our
    own dates (the re-scan) move forward by the whole days between the local date of
    ``paused_at`` and *today*. ``paused_days`` belongs to ID pauses and is not touched here.
    """
    since = routine._local_date(case["paused_at"])
    days = max(0, (today - since).days) if since is not None else 0
    now = util.utcnow_iso()
    if days:
        marks = ", ".join("?" for _ in _RESPONSE_KINDS)
        conn.execute(
            "UPDATE deadlines SET due_date = date(due_date, ?), updated_at = ? "
            "WHERE case_id = ? AND status = 'open' AND paused_from IS NULL "
            "AND due_date IS NOT NULL AND kind NOT IN (" + marks + ")",
            (f"+{days} days", now, int(case["id"]), *_RESPONSE_KINDS))
    # A statutory date that passed during the pause stays missed for ever (the complaint pack
    # cites it). Whether the resumed case still gets its reminder is a separate, explicit
    # marker; ``_remind`` plans the held-back reminder from it.
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    for missed in conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? AND status = 'missed' "
            "AND paused_from IS NULL AND kind IN (" + marks + ") ORDER BY id",
            (int(case["id"]), *_RESPONSE_KINDS)).fetchall():
        if _held_reminder_due(conn, missed):
            db.meta_set(conn, _HELD_REMINDER_PREFIX + str(int(missed["id"])), "1")
    conn.execute("UPDATE cases SET paused_at = NULL, paused_reason = NULL, updated_at = ? "
                 "WHERE id = ?", (now, int(case["id"])))
    return days


_STILL_OUT_OF_SCOPE = "a resume while the broker is still out of scope is paused again on the next run"


def _pause_line(ref: str, broker_id: str, since, verb: str) -> str:
    when = f" since {since}" if since else ""
    return (f"case {ref} ({broker_id}) {verb}{when}: nothing is sent to a broker outside the "
            f"scope; to resume: put the broker back in scope or run cases resume {ref} "
            f"({_STILL_OUT_OF_SCOPE}); to close: cases close {ref} --reason TEXT")


def paused_cases(conn) -> list:
    """Every open case that is paused now: case ref, broker id, since-date, reason, how to resume."""
    out = []
    for row in conn.execute("SELECT * FROM cases WHERE paused_at IS NOT NULL ORDER BY id"):
        if not _case_open(row):
            continue
        since = routine._local_date(row["paused_at"])
        out.append({"case": str(row["ref"]), "broker_id": str(row["broker_id"]),
                    "since": since.isoformat() if since else str(row["paused_at"]),
                    "reason": row["paused_reason"],
                    "resume": f"put the broker back in scope or run cases resume {row['ref']} "
                              f"({_STILL_OUT_OF_SCOPE})"})
    return out


def _scope_pauses(ctx, today) -> tuple[set, dict]:
    """Pause open cases of brokers outside the scope; resume those back in it (FIX33).

    Returns the ids of the cases that are (or, in a dry run, would be) paused, and a report.
    Only a real run writes: a dry run lists what it would pause or resume and changes nothing.
    """
    conn = ctx.conn
    out = brokers.open_cases_out_of_scope(conn, ctx.cfg)
    out_ids = {int(row["id"]) for row in out}
    report = {"paused": [], "would_pause": [], "resumed": [], "would_resume": []}
    for row in out:
        if row["paused_at"] is not None:
            continue
        label = {"case": str(row["ref"]), "broker_id": str(row["broker_id"])}
        if not ctx.send:
            report["would_pause"].append(label)
            continue
        now = util.utcnow_iso()
        with db.transaction(conn):
            conn.execute(
                "UPDATE cases SET paused_at = ?, paused_reason = ?, updated_at = ? "
                "WHERE id = ?", (now, "broker not in scope or disabled", now, int(row["id"])))
        report["paused"].append(label)
    for case in conn.execute("SELECT * FROM cases WHERE paused_at IS NOT NULL "
                             "ORDER BY id").fetchall():
        if int(case["id"]) in out_ids or not _case_open(case):
            continue
        label = {"case": str(case["ref"]), "broker_id": str(case["broker_id"])}
        # A dry run resumes in its throwaway copy too (FIX43): the window and the reopened
        # statutory date move, so the rest of the preview equals what a real run does (FIX54).
        with db.transaction(conn):
            _resume_case(conn, case, today)
        report["resumed" if ctx.send else "would_resume"].append(label)
    warnings = getattr(ctx, "warnings", None)
    if warnings is not None:
        for item in report["would_pause"]:
            warnings.append(_pause_line(item["case"], item["broker_id"], None,
                                        "would be paused (dry run)"))
        resuming = {item["case"] for item in report["would_resume"]}
        for item in report["would_resume"]:
            warnings.append(f"case {item['case']} ({item['broker_id']}) would resume (dry run): "
                            "the broker is back in scope")
        for item in paused_cases(conn):
            if item["case"] not in resuming:
                warnings.append(_pause_line(item["case"], item["broker_id"], item["since"],
                                            "paused"))
    return out_ids, report


def settle_response_rows(conn, today) -> None:
    """A deadline row is stored as the CURRENT classes of its replies read it, both ways (R20-B, R21).

    Every run (``_remind``) and every class a person sets (``tasks done`` on a review, ``classify set``)
    calls it; the caller owns the transaction.  ``deadline_outcome`` is the one reading.  A row stored ``open`` that the replies meet is ``met``
    (a refusal in time never closed it).  A row stored ``met`` that they no longer meet (the person
    corrected a class, by a review task or ``classify set``) is ``open`` again, so ``_remind`` ends
    it ``missed`` and chases it (a reminder window reads ``open`` again, for ``_escalate``); the statutory date
    never moves.  One derivation for the three row kinds (statutory, extended, reminder window).  A response row
    stored ``missed`` that still reads ``missed`` (a late reply was corrected, so it answers nothing) and that no
    reminder covers is ``open`` again too: ``_remind`` plans the reminder it never got (R21).  Any other ``missed``
    row stays missed.  The rows of a HELD case (a person corrected a handled reply, R23) are not read again.
    """
    kinds = _RESPONSE_KINDS + ("reminder_window",)  # one derivation for the three row kinds (R21)
    marks = ", ".join("?" for _ in kinds)
    for deadline in conn.execute(  # a held case keeps its rows as they are (R23)
            "SELECT * FROM deadlines WHERE status IN ('open', 'met', 'missed') AND paused_from IS NULL "
            "AND kind IN (" + marks + ") AND case_id NOT IN (SELECT id FROM cases WHERE held_at IS NOT NULL) "
            "ORDER BY id", kinds).fetchall():
        outcome = deadline_outcome(conn, deadline, today)[0]
        if deadline["status"] == "open" and outcome == "met":
            target = "met"
        elif deadline["status"] == "met" and outcome in ("open", "missed", "answered_late"):
            case = _case_row(conn, deadline["case_id"])
            if case is None or not _case_open(case):
                continue
            target = "open"
        elif deadline["status"] == "missed" and outcome == "missed" and _missed_row_unreminded(conn, deadline, today):
            target = "open"
        else:
            continue
        conn.execute("UPDATE deadlines SET status = ?, updated_at = ? WHERE id = ?",
                     (target, util.utcnow_iso(), int(deadline["id"])))


def _hand_root_id(conn, request) -> int:
    """The id of the first letter *request* hangs on, following ``parent_ref`` whatever each letter's kind.

    A letter by hand (``objection_dm``, ``withdraw_consent``) and the erasure letter each end the walk (R27, D2, Q3/Q4):
    each is its own request, with its own response date and chain, however close or equal its date is to another's.
    """
    seen = set()
    while request["kind"] != "objection_dm" and request["parent_ref"] \
            and request["kind"] not in ("erasure_objection", "withdraw_consent") and request["id"] not in seen:
        seen.add(request["id"])
        parent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (request["parent_ref"], request["case_id"])).fetchone()
        if parent is None:
            break
        request = parent
    return int(request["id"])


def _later_date_in_ref_chain(conn, request, deadline, today) -> bool:
    """True when another letter of this request's parent chain carries a LATER response date that is due its reminder too (R24, I26).

    Since FIX163 no path of this function is reachable with a True result: the erasure letter, the letters by hand and
    the access letter with its readdresses each root their own request (`_hand_root_id`), and every other date of one
    root is a date of one `chain_current_response` chain, which already marks the older row missed before this function
    is called.  The code is kept as it is (R24, R25 and R26 history).  It used to say: an erasure letter and a readdress
    letter are one chain with ONE current date, the newest; that is no longer so (R26, D2: each is its own request).
    """
    if request["kind"] == "erasure_objection":
        return False  # the erasure letter is its own request (R26, D2): its date is reminded whatever the other dates are
    if confirmed_row(conn, deadline):
        # R44d (1): a person confirmed or corrected this date: it is the chain's one date, so a later date of a readdress
        # letter does not take its reminder (that row is written missed as not current and never reminded either)
        return False
    root = _hand_root_id(conn, request)
    own = _date(deadline["due_date"])
    for row in conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? AND request_id != ? AND status != 'cancelled' "
            "AND due_date > ? AND kind IN (" + ", ".join("?" for _ in _RESPONSE_KINDS) + ")",
            (int(request["case_id"]), int(request["id"]), str(deadline["due_date"]), *_RESPONSE_KINDS)).fetchall():
        later = _date(row["due_date"])
        if later is None or own is None or today <= later + _dt.timedelta(days=_REMINDER_GRACE_DAYS) \
                or later > own + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
            continue
        other = conn.execute("SELECT * FROM requests WHERE id = ?", (row["request_id"],)).fetchone()
        if other is not None and other["kind"] != "erasure_objection" and _hand_root_id(conn, other) == root:
            return True
    return False


def _date_reminded(conn, case, request, deadline) -> bool:
    """True when another letter of this request's parent chain has a live reminder for the same response date (R23, I26).

    Two readdress letters of one request carry one date, so one reminder chases it, whichever letter it hangs on.
    The erasure letter and a letter by hand are their own requests (R27, D2): their dates are reminded on their own,
    even when they equal the date of another request.  A reminder the send gate cancelled does not count (``_remind`` plans it again).
    """
    root = _hand_root_id(conn, request)
    if int(request["id"]) == root:
        return False  # the first letter owns its own date; a letter by hand under it has its own date too
    for reminder in conn.execute(
            "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' "
            "AND NOT (state = 'cancelled' AND state_reason LIKE 'send gate:%')", (int(case["id"]),)).fetchall():
        parent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (reminder["parent_ref"], int(case["id"]))).fetchone()
        if parent is None or int(parent["id"]) == int(request["id"]) or int(parent["id"]) == root \
                or _hand_root_id(conn, parent) != root:
            continue
        if conn.execute("SELECT 1 FROM deadlines WHERE request_id = ? AND status != 'cancelled' "
                        "AND kind IN (" + ", ".join("?" for _ in _RESPONSE_KINDS) + ") AND due_date = ?",
                        (int(parent["id"]), *_RESPONSE_KINDS, deadline["due_date"])).fetchone() is not None:
            return True
    return False


def _missed_row_unreminded(conn, deadline, today) -> bool:
    """A missed, current response row of an open, running case that no reminder was ever planned for (R21)."""
    if deadline["kind"] not in _RESPONSE_KINDS or deadline["request_id"] is None:
        return False
    case = _case_row(conn, deadline["case_id"])
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
    if case is None or request is None or not _case_open(case) or case["paused_at"] is not None:
        return False
    current = chain_current_response(conn, request)
    if current is None or int(current["id"]) != int(deadline["id"]):
        return False
    if conn.execute("SELECT 1 FROM meta WHERE key = ?",
                    (_HELD_REMINDER_PREFIX + str(int(deadline["id"])),)).fetchone() is not None:
        return False  # a resumed case owes it already (_remind_held)
    if silence_verdict(conn, request, today, reminder=True)[0] != "ok":
        return False  # R22: the send gate would cancel the reminder again, so it is not planned (not once a run)
    if _date_reminded(conn, case, request, deadline):
        return False  # R23: a reminder of another letter of the chain chases this very date
    if _later_date_in_ref_chain(conn, request, deadline, today):
        return False  # R24: a later date of the chain is the one reminded
    root = _chain_root(conn, request)["id"]
    return not any(  # a reminder of ANY letter of the chain covers it (a readdress letter is reminded on its own ref)
        _chain_root(conn, row)["id"] == root for row in conn.execute(
            "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' "
            "AND NOT (state = 'cancelled' AND state_reason LIKE 'send gate:%')", (int(case["id"]),)))


def _remind(ctx, today, held=frozenset()) -> int:
    conn = ctx.conn
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    with db.transaction(conn):
        settle_response_rows(conn, today)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND paused_from IS NULL "
        "AND kind IN (" + marks + ") ORDER BY id", _RESPONSE_KINDS).fetchall()
    planned = 0
    for deadline in rows:
        due = _date(deadline["due_date"])
        outcome = deadline_outcome(conn, deadline, today)[0]
        if outcome == "extended":  # a valid extension owns the date; its own row is reminded
            continue
        if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
            continue
        request = conn.execute("SELECT * FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
        case = _case_row(conn, deadline["case_id"])
        if request is None or case is None or not _case_open(case):
            continue
        if outcome != "answered_late" and awaiting_confirmation(conn, request, today):
            # R44: a date a pause or a web form changed waits for a person: no reminder is planned and the row stays open
            # (an unconfirmed date never becomes a ``missed`` fact a letter or pack cites); ``_ask_confirmations`` asks
            continue
        current = chain_current_response(conn, request)
        if current is not None and int(current["id"]) != int(deadline["id"]):
            # R17-1: the chain has ONE current response date and at most one reminder per missed date: another
            # row owns it, so this one stays missed and is not reminded (that row's own letter is)
            with db.transaction(conn):
                conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? "
                             "WHERE id = ?", (util.utcnow_iso(), int(deadline["id"])))
            continue
        if outcome == "answered_late" and unconfirmed_changed_date(conn, deadline):
            # R44d (3): a date a pause or a web form changed that no person confirmed is never written ``missed``, also
            # when a reply came after it: the row stays open (its silence no longer matters, so no task asks), and a
            # complaint pack states no response date for it at all (R45, rule 2: ``complaints._outcome``)
            continue
        if outcome == "answered_late" or _later_date_in_ref_chain(conn, request, deadline, today):
            # a late reply: the date stays missed, no reminder; and a date a later letter of the chain
            # supersedes is not reminded either, the newest date of the chain is (R24, I26)
            with db.transaction(conn):
                conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? "
                             "WHERE id = ?", (util.utcnow_iso(), int(deadline["id"])))
            continue
        if int(case["id"]) in held:
            # Paused: nothing is sent, but the statutory date passed. Show it missed, on its
            # original date; our own reminder and re-scan dates stay open.
            with db.transaction(conn):
                conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? "
                             "WHERE id = ?", (util.utcnow_iso(), int(deadline["id"])))
            continue
        earlier = conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? "
            "AND NOT (state = 'cancelled' AND state_reason LIKE 'send gate:%')",
            (int(case["id"]), str(request["ref"]))).fetchone()
        with db.transaction(conn):
            if earlier is None and not _date_reminded(conn, case, request, deadline):  # R23: one reminder per date
                broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                                      (case["broker_id"],)).fetchone()
                contact = _contact_or_task(conn, case, broker, str(request["ref"]))
                if contact is None:
                    continue
                if routine.insert_planned(
                        conn, case_row=case, broker_row=broker, kind="reminder",
                        parent_ref=str(request["ref"]), contact_id=int(contact["id"]),
                        dry=not ctx.send) is None:
                    # The send gate cancelled the reminder planned for an earlier date (an
                    # extension, FIX70); the one-row key keeps that row, so it is planned again
                    # for this silence.  R47b: a reminder already tried keeps the address it was tried at
                    # (``_REVIVED_CONTACT``), so a replaced address hands its retry to the person at send time.
                    conn.execute(
                        "UPDATE requests SET state = 'planned', state_reason = NULL, "
                        + _REVIVED_CONTACT + "body_sha256 = NULL, updated_at = ? WHERE case_id = ? "
                        "AND kind = 'reminder' AND parent_ref = ? AND state = 'cancelled' "
                        "AND state_reason LIKE 'send gate:%'",
                        (int(contact["id"]), util.utcnow_iso(), int(case["id"]),
                         str(request["ref"])))
                planned += 1
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                         (util.utcnow_iso(), int(deadline["id"])))
    _chase_missed_dates(ctx, today, held)
    return planned + _remind_held(ctx, held)


def _chase_missed_dates(ctx, today, held) -> None:
    """A missed current response date that no sent reminder covers always ends in a pack (R18-A).

    One reminder letter exists per chain (the request key), so a date that opened after it went out (a form
    resubmitted) cannot be reminded again: the reminder's window is opened for that date instead, and the
    escalation that follows the window is the pack.  A reminder covers a date when it went out after it.
    """
    conn = ctx.conn
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    for deadline in conn.execute(
            "SELECT * FROM deadlines WHERE status = 'missed' AND kind IN (" + marks + ") ORDER BY id",
            _RESPONSE_KINDS).fetchall():
        due = _date(deadline["due_date"])
        case = _case_row(conn, deadline["case_id"])
        request = conn.execute("SELECT * FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
        if (due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS) or request is None
                or case is None or not _case_open(case) or case["paused_at"] is not None
                or int(case["id"]) in held):
            continue
        current = chain_current_response(conn, request)
        if (current is None or int(current["id"]) != int(deadline["id"])
                or deadline_outcome(conn, deadline, today)[0] != "missed"):
            continue
        if awaiting_confirmation(conn, request, today):
            continue  # R44: no window (and so no pack) for a date that waits for a person
        reminders = conn.execute(
            "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? "
            "AND NOT (state = 'cancelled' AND state_reason LIKE 'send gate:%') ORDER BY id",
            (int(case["id"]), str(request["ref"]))).fetchall()
        if not reminders or any(row["state"] != "sent" or _date(row["receipt_date"]) is None
                                or _date(row["receipt_date"]) > due for row in reminders):
            continue  # none yet (_remind plans it), one still on its way, or one went out after this date
        windows = conn.execute(
            "SELECT 1 FROM deadlines WHERE kind = 'reminder_window' AND status != 'cancelled' "
            "AND request_id IN (" + ", ".join("?" for _ in reminders) + ")",
            [int(row["id"]) for row in reminders]).fetchone()
        if windows is not None:
            continue  # a window runs, or has run (escalated or answered): nothing is stalled
        now = util.utcnow_iso()
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, status, "
                "created_at, updated_at) VALUES (?, ?, 'reminder_window', ?, ?, 'D13', 'open', ?, ?)",
                (int(case["id"]), int(reminders[-1]["id"]), due.isoformat(),
                 (due + _dt.timedelta(days=_REMINDER_GRACE_DAYS)).isoformat(), now, now))


def _remind_held(ctx, held) -> int:
    """Plan the reminder a resumed case still owes for a deadline that stayed missed (FIX55)."""
    conn = ctx.conn
    planned = 0
    markers = conn.execute("SELECT key FROM meta WHERE key LIKE ? ORDER BY key",
                           (_HELD_REMINDER_PREFIX + "%",)).fetchall()
    for marker in markers:
        deadline_id = int(str(marker["key"])[len(_HELD_REMINDER_PREFIX):])
        deadline = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
        if deadline is not None and int(deadline["case_id"]) in held:
            continue
        with db.transaction(conn):
            if deadline is None or not _held_reminder_due(conn, deadline):
                conn.execute("DELETE FROM meta WHERE key = ?", (marker["key"],))
                continue
            request = conn.execute("SELECT * FROM requests WHERE id = ?",
                                   (deadline["request_id"],)).fetchone()
            if awaiting_confirmation(conn, request):
                continue  # R44: the marker stays; the reminder is planned once a person confirmed the date
            case = _case_row(conn, deadline["case_id"])
            broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                                  (case["broker_id"],)).fetchone()
            contact = _contact_or_task(conn, case, broker, str(request["ref"]))
            if contact is None:
                continue
            routine.insert_planned(
                conn, case_row=case, broker_row=broker, kind="reminder",
                parent_ref=str(request["ref"]), contact_id=int(contact["id"]),
                dry=not ctx.send)
            conn.execute("DELETE FROM meta WHERE key = ?", (marker["key"],))
            planned += 1
    return planned


def _end_or_move_window(conn, window, reminded, today, now) -> None:
    """A window the request's date has left behind: cancel it, or follow a date that moved on.

    When a pause moved the current response date on, past the window's date, or a newer statutory
    date was opened after the reminder went out (a form resubmitted, R18-A), the window is dated
    from that date plus the grace, so the silence after it still escalates (FIX98); otherwise
    (answered, extended or superseded) the window is cancelled.
    """
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    last = conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' AND kind IN ("
        + marks + ") ORDER BY id DESC LIMIT 1", (int(reminded["id"]), *_RESPONSE_KINDS)).fetchone()
    follows = last is not None and (
        int(last["paused_days"] or 0)
        or (last["kind"] == "statutory_response" and str(last["start_date"]) > str(window["start_date"])))
    ahead = None if (not follows or deadline_outcome(conn, last, today)[0] != "open") \
        else _date(last["due_date"])
    if ahead is not None:
        conn.execute("UPDATE deadlines SET due_date = ?, updated_at = ? WHERE id = ?",
                     ((ahead + _dt.timedelta(days=_REMINDER_GRACE_DAYS)).isoformat(), now,
                      int(window["id"])))
    else:
        conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? WHERE id = ?",
                     (now, int(window["id"])))


def _escalate(ctx, today, held=frozenset()) -> int:
    conn = ctx.conn
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'reminder_window' "
        "ORDER BY id").fetchall()
    escalated = 0
    escalated_here: set = set()  # case ids whose silence this call escalated: the post hook builds that pack at the end of this run
    for deadline in rows:
        outcome = deadline_outcome(conn, deadline, today)[0]
        if outcome == "met":  # a reply in time, however late it was reviewed (R15-A): the window ends met
            with db.transaction(conn):
                _deadline_met(conn, deadline)
            continue
        if outcome != "missed":  # not yet over, or not ours
            continue
        reminder = conn.execute("SELECT * FROM requests WHERE id = ?",
                                (deadline["request_id"],)).fetchone()
        case = _case_row(conn, deadline["case_id"])
        if reminder is None or case is None:
            continue
        reminded = conn.execute("SELECT * FROM requests WHERE ref = ?",
                                (reminder["parent_ref"],)).fetchone()
        if reminded is None or int(case["id"]) in held:
            continue
        now = util.utcnow_iso()
        if not _case_open(case):
            with db.transaction(conn):  # the window ended unanswered in time, whatever closed the case (R18-C1)
                conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? "
                             "WHERE id = ?", (now, int(deadline["id"])))
            continue
        # a reply after the window's last day is not a reply in it: ``deadline_outcome`` above is the one
        # attribution, so no fallback marks the window met (16b minor 1); the verdict below reads it as late
        verdict, why = silence_verdict(conn, reminded, today)
        if verdict != "ok":  # an extension, a reply or a pause means this silence is not one (FIX70)
            if verdict == "obsolete":
                with db.transaction(conn):
                    if why.startswith(_ANSWERED):  # answered after the window's last day: it stays missed (R17 minor 3)
                        conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                                     (now, int(deadline["id"])))
                    else:
                        _end_or_move_window(conn, deadline, reminded, today, now)
            continue
        is_access = _chain_root(conn, reminded)["kind"] == "access"
        reason = "silence_access" if is_access else "silence_erasure"
        now_case = _case_row(conn, case["id"])
        if (now_case["stage"] == "escalation_ready" and now_case["stage_reason"] in ("silence_access", "silence_erasure")
                and now_case["stage_reason"] != reason and int(case["id"]) in escalated_here and conn.execute(
                    "SELECT 1 FROM complaints WHERE case_id = ? AND reason = ? AND status NOT IN ('closed', 'withdrawn')",
                    (int(case["id"]), str(now_case["stage_reason"]))).fetchone() is None
                and authorities.for_subject(
                    conn, conn.execute("SELECT * FROM subjects WHERE id = ?", (case["subject_id"],)).fetchone()) is not None):
            continue  # two requests' windows ended on one run (R26, D2): the other silence's pack is built at the end of it (an authority entry exists), this one on the next run; otherwise escalate now (R27 Q1, as 02b6b0e)
        root_ref = _chain_root_ref(conn, reminded)
        with db.transaction(conn):
            _set_case(conn, case, stage="escalation_ready", reason=reason)
            _incident(conn, case, "silence", None,
                      {"request_ref": root_ref, "reminder_ref": str(reminder["ref"]),
                       "reason": reason}, source="deadline")
            if is_access and _erasure_letter_exists(conn, case["id"]):
                pass  # one erasure letter per chain (FIX92)
            elif is_access:
                broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                                      (case["broker_id"],)).fetchone()
                contact = brokers.pick_contact(conn, str(case["broker_id"]))
                if contact is None:
                    _open_task(conn, "new_address", case, root_ref,
                               {"request_ref": root_ref,
                                "reason": "no active address on the broker's domains"})
                elif (ctx.cfg.get("routine") or {}).get("draft_erasure_on_silence", False):
                    _draft_erasure(conn, case, broker, contact, root_ref)
                elif routine.insert_planned(
                        conn, case_row=case, broker_row=broker, kind="erasure_objection",
                        parent_ref=root_ref, contact_id=int(contact["id"]),
                        dry=not ctx.send) is None:
                    # an extension withdrew the earlier silence letter (FIX98): plan it again
                    _replan_gate_cancelled_erasure(conn, case, contact)
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                         (now, int(deadline["id"])))
        escalated += 1
        escalated_here.add(int(case["id"]))
    return escalated


def _draft_erasure(conn, case, broker, contact, parent_ref) -> None:
    """Write the erasure letter to ``outbox/drafts/`` and open a task; queue nothing to send.

    The task stores what the person reads: the recipient, the reference the letter will
    carry and a SHA-256 of the body (see :func:`_draft_letter`); release checks it.
    """
    subject, body, ref, digest, subject_digest, language = _draft_letter(
        conn, case, broker, contact, parent_ref)
    reason = "no reply after the reminder: an erasure letter is drafted, not queued"
    wanted = drafting._row_value(broker, "language", None)
    if isinstance(wanted, str) and wanted and wanted != language:
        reason += f"; drafted in {language.upper()} because {wanted} samples are not approved"
    path = paths.home() / "outbox" / "drafts" / f"{case['ref']}.eml"
    from_addr = str((config.load_config().get("mail") or {}).get("from_address", ""))
    eml = drafting.build_eml(
        from_addr, str(contact["value"]), subject, body,
        drafting.message_id_for(ref, from_addr))
    util.atomic_write(path, eml)
    _open_task(conn, "erasure_draft", case, f"{_DRAFT_KEY}{parent_ref}", {
        "request_ref": parent_ref, "draft_path": str(path), "broker": str(broker["name"]),
        "to": str(contact["value"]), "letter_ref": ref, "body_sha256": digest,
        "subject_sha256": subject_digest, "language": language, "reason": reason,
        "eml_sha256": util.sha256_hex(eml),
        "release_command": f"python -m brokerrights cases release-erasure {case['ref']}"})


def _draft_letter(conn, case, broker, contact, parent_ref):
    """Render the erasure letter as ``release-erasure`` will send it.

    Returns ``(subject, body, ref, digest, subject_digest, language)``: *ref* is the
    reference ``insert_planned`` gives the next request of the case; *digest* hashes the
    body and *subject_digest* the subject, so only a changed recipient, template, reference
    or text changes them.  The erasure templates carry no date of their own (only the parent's
    sent date, which stays fixed), so nothing is replaced: replacing today's date would also
    eat the parent's when the draft is written the same day.  The language is the
    one ``insert_planned`` will use (``dry=False``: approved samples only, else EN), so
    the person reads the letter that release queues (the send run renders it again).
    """
    count = conn.execute("SELECT COUNT(*) FROM requests WHERE case_id = ?",
                         (int(case["id"]),)).fetchone()[0]
    # A letter the send run refused after release keeps its request (and so its reference).
    refused = conn.execute(
        "SELECT ref FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
        "AND parent_ref = ? AND state = 'cancelled' AND (state_reason LIKE "
        "'released draft changed%' OR state_reason LIKE 'send gate:%') ORDER BY id DESC",
        (int(case["id"]), parent_ref)).fetchone()
    language = drafting.letter_language(broker, conn, dry=False)
    request = {
        "ref": (str(refused["ref"]) if refused is not None
                else f"{case['ref']}-{int(count) + 1:02d}"), "case_id": int(case["id"]),
        "subject_id": int(case["subject_id"]), "broker_id": str(case["broker_id"]),
        "kind": "erasure_objection", "parent_ref": parent_ref,
        "contact_id": int(contact["id"]), "language": language,
    }
    subject, body = drafting.render(conn, request, dry=True)
    digest = util.sha256_hex(body.encode("utf-8"))
    subject_digest = util.sha256_hex(subject.encode("utf-8"))
    return subject, body, str(request["ref"]), digest, subject_digest, language


def _discard_stale_drafts(ctx) -> int:
    """Close open erasure drafts once ``draft_erasure_on_silence`` is off; queue nothing.

    Real runs only: a dry or offline run writes nothing that changes later behaviour.
    """
    if not ctx.send:
        return 0
    if (ctx.cfg.get("routine") or {}).get("draft_erasure_on_silence", False):
        return 0
    conn = ctx.conn
    rows = conn.execute(
        "SELECT id FROM human_tasks WHERE kind = 'erasure_draft' AND status = 'open' "
        "AND task_key LIKE ?", (_DRAFT_KEY + "%",)).fetchall()
    if rows:
        decision = util.canonical_json({"decision": "draft_discarded", "note": _DISCARD_NOTE})
        with db.transaction(conn):
            for row in rows:
                conn.execute(
                    "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
                    "WHERE id = ?", (decision, util.utcnow_iso(), int(row["id"])))
    return len(rows)


def cmd_cases_release_erasure(args) -> dict:
    """Human-only: queue the drafted erasure letter so the next ``auto --send`` can send it."""
    from . import cli

    safety.require_human("cases release-erasure", "RELEASE ERASURE")
    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        task = conn.execute(
            "SELECT * FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
            "AND status = 'open' AND task_key LIKE ? ORDER BY id LIMIT 1",
            (int(case["id"]), _DRAFT_KEY + "%")).fetchone()
        if task is None:
            discarded = conn.execute(
                "SELECT decision_json FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                "AND status = 'done' AND decision_json LIKE ? ORDER BY id DESC LIMIT 1",
                (int(case["id"]), '%"draft_discarded"%')).fetchone()
            if discarded is not None:
                note = json.loads(discarded["decision_json"]).get("note") or _DISCARD_NOTE
                raise UsageError(f"case {args.ref}: {note}; nothing was queued")
            raise UsageError(f"case {args.ref} has no open erasure draft to release")
        if not _case_open(case):
            raise UsageError(f"case {args.ref} is closed")
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)).fetchone()
        contact = brokers.pick_contact(conn, str(case["broker_id"]))
        if contact is None:
            raise UsageError("the broker has no active address")
        drafted = json.loads(task["payload_json"])
        parent_ref = drafted["request_ref"]
        silent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                              (str(parent_ref), int(case["id"]))).fetchone()
        if silent is not None and awaiting_confirmation(conn, silent):
            # R44: the draft was written on a silence whose changed date nobody confirmed yet (an older version drafted it)
            raise UsageError(f"case {args.ref}: the response date this erasure letter rests on waits for your "
                             "confirmation; nothing was queued. Run `python -m brokerrights tasks list --kind "
                             "confirm_date`, confirm or correct the date with `tasks done`, then let the next run decide")
        ahead = "" if silent is None else next(
            (why for why in (confirmed_date_ahead(conn, root) for root in _confirmation_roots(conn, silent)) if why), "")
        if ahead:
            # R44d (4): a person entered a later date for the silence this draft rests on: that silence is no silence
            # until the date and its grace have passed, so the draft is not released before then
            raise UsageError(f"case {args.ref}: {ahead}; nothing was queued. The silence this erasure letter rests on "
                             "counts only once that date and its grace have passed: run `cases release-erasure` "
                             "again after that")
        _, _, ref, digest, subject_digest, language = _draft_letter(
            conn, case, broker, contact, parent_ref)
        try:
            stored = Path(str(drafted.get("draft_path", ""))).read_bytes()
        except OSError:
            stored = None
        stored_ok = stored is not None and util.sha256_hex(stored) == drafted.get("eml_sha256")
        already = conn.execute(
            "SELECT 1 FROM requests WHERE subject_id = ? AND broker_id = ? "
            "AND kind = 'erasure_objection' AND round = ? AND parent_ref = ? "
            "AND NOT (state = 'cancelled' AND (state_reason LIKE 'released draft changed%' "
            "OR state_reason LIKE 'send gate:%'))",
            (int(case["subject_id"]), str(case["broker_id"]), int(case["round"]),
             parent_ref)).fetchone()
        # a refused row, or one the send gate cancelled (R15-B), is not a live letter: the release revives it
        refused = conn.execute(
            "SELECT id FROM requests WHERE subject_id = ? AND broker_id = ? "
            "AND kind = 'erasure_objection' AND round = ? AND parent_ref = ? "
            "AND state = 'cancelled' AND (state_reason LIKE 'released draft changed%' "
            "OR state_reason LIKE 'send gate:%') ORDER BY id DESC",
            (int(case["subject_id"]), str(case["broker_id"]), int(case["round"]),
             parent_ref)).fetchone()
        if already is None and (not stored_ok or (
                drafted.get("to"), drafted.get("letter_ref"), drafted.get("body_sha256"),
                drafted.get("subject_sha256"), drafted.get("language")) != (
                str(contact["value"]), ref, digest, subject_digest, language)):
            # The draft file is missing or edited, or the letter would differ from the
            # draft the person read: send nothing.
            with db.transaction(conn):
                conn.execute(
                    "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
                    "WHERE id = ?",
                    (util.canonical_json({"decision": "draft_stale"}), util.utcnow_iso(),
                     int(task["id"])))
                _draft_erasure(conn, case, broker, contact, parent_ref)
            raise UsageError(
                f"the erasure draft for case {args.ref} was out of date (the draft file is "
                "missing or was edited, or the address, the reference or the text changed "
                "since it was written); nothing was queued. "
                "A new draft is written and its task is open: read it, then run "
                f"release-erasure {args.ref} again")
        now = util.utcnow_iso()
        with db.transaction(conn):
            if refused is not None:
                # The send run refused this letter after an earlier release (it had changed):
                # the person has now read the new draft, so the same request is queued again.
                request_id = int(refused["id"])
                conn.execute(
                    "UPDATE requests SET state = 'planned', state_reason = NULL, "
                    "contact_id = ?, language = ?, template_id = ?, template_sha256 = ?, "
                    "body_sha256 = NULL, updated_at = ? WHERE id = ?",
                    (int(contact["id"]), language, f"{language}/erasure_objection",
                     drafting.template_sha256(language, "erasure_objection"), now,
                     request_id))
            else:
                request_id = routine.insert_planned(
                    conn, case_row=case, broker_row=broker, kind="erasure_objection",
                    parent_ref=parent_ref, contact_id=int(contact["id"]), dry=False)
            _erasure_not_silence_driven(conn, case, parent_ref)
            decision = "release_erasure" if request_id is not None else "release_erasure_exists"
            conn.execute(
                "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
                "WHERE id = ?",
                (util.canonical_json({"decision": decision}), now, int(task["id"])))
            receipts.store(
                conn, "human_decision", None,
                {"decision": "cases_release_erasure", "case_ref": str(case["ref"])},
                ref_table="cases", ref_id=int(case["id"]))
    finally:
        conn.close()
    data = {"ref": args.ref, "request_id": request_id, "kind": "erasure_objection",
            "queued": request_id is not None}
    if not cli._wants_json(args):
        if request_id is None:
            print(f"{args.ref}: nothing new was queued; an erasure letter already exists "
                  "for this case")
        else:
            print(f"{args.ref}: erasure letter queued; the next auto --send sends it")
    return data


def _rescan(ctx, today, paused=frozenset()) -> dict:
    conn = ctx.conn
    result = {"opened": 0, "skipped_shared": 0}
    # A re-scan of a broker outside the scope (or disabled) waits, unconsumed, until it is back.
    eligible = {str(row["id"]) for row in brokers.eligible_brokers(conn, ctx.cfg, strict=False)}
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'rescan_due' "
        "AND due_date <= ? ORDER BY due_date, id", (today.isoformat(),)).fetchall()
    for deadline in rows:
        case = _case_row(conn, deadline["case_id"])
        if case is None or int(case["id"]) in paused:
            continue
        subject = conn.execute("SELECT active FROM subjects WHERE id = ?",
                               (case["subject_id"],)).fetchone()
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                              (case["broker_id"],)).fetchone()
        if subject is None or not subject["active"] or broker is None or not broker["enabled"]:
            continue
        if str(case["broker_id"]) not in eligible:
            continue
        contact = brokers.pick_contact(conn, str(case["broker_id"]))
        now = util.utcnow_iso()
        if contact is None:
            with db.transaction(conn):
                _open_task(conn, "new_address", case, str(case["ref"]),
                           {"case_ref": str(case["ref"]),
                            "reason": "re-scan due, but no active address on the broker's domains"})
            continue
        taken = routine.shared_address_taken(
            conn, int(case["subject_id"]), str(case["broker_id"]), str(contact["value"]))
        with db.transaction(conn):
            if taken is not None:
                conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? "
                             "WHERE id = ?", (now, int(deadline["id"])))
                _set_case(conn, case, reason=f"rescan skipped: shared address with {taken}")
                result["skipped_shared"] += 1
                continue
            new_case = routine._insert_case(
                conn, int(case["subject_id"]), str(case["broker_id"]), stage="new",
                round_no=int(case["round"]) + 1)
            if new_case is not None:
                routine.insert_planned(
                    conn, case_row=new_case, broker_row=broker, kind="access",
                    parent_ref="", contact_id=int(contact["id"]), dry=not ctx.send)
                result["opened"] += 1
            _deadline_met(conn, deadline)
    return result


def handle_time(ctx) -> dict:
    """Let time pass: resume pauses, send reminders, escalate silence, open re-scans."""
    today = util.today_local()
    _discard_stale_drafts(ctx)
    held, scope = _scope_pauses(ctx, today)
    paused = held
    held = held | held_case_ids(ctx.conn)  # a held case (R23) is treated like a paused one: no letter, no pack
    resumed = _resume_paused(ctx)
    asked = _ask_confirmations(ctx, today, held)  # R44: after every date is repaired and restarted, before any is read
    reminders = _remind(ctx, today, held)
    escalated = _escalate(ctx, today, held)
    rescan = _rescan(ctx, today, paused)  # a corrected (held) case's re-scan opens a NEW, unheld case (F4)
    return {"resumed": resumed, "confirmations_asked": asked, "reminders": reminders, "escalated": escalated,
            "rescans": rescan["opened"], "rescans_skipped_shared": rescan["skipped_shared"],
            "scope_pauses": scope}


# ---------------------------------------------------------------------------
# step and the post hooks
# ---------------------------------------------------------------------------

HOOK_MODULES = ["brokerrights.complaints", "brokerrights.breach"]
POST_HOOKS: list = []
_HOOKS_LOADED = False


def _load_hooks() -> list:
    """Import each module of ``HOOK_MODULES`` that exists and register its ``hook`` (once)."""
    global _HOOKS_LOADED
    if _HOOKS_LOADED:
        return POST_HOOKS
    _HOOKS_LOADED = True
    for name in HOOK_MODULES:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            continue
        hook = getattr(module, "hook", None)
        if callable(hook) and hook not in POST_HOOKS:
            POST_HOOKS.append(hook)
    return POST_HOOKS


def step(ctx) -> dict:
    """The routine's ``followup`` step: messages, then time, then every post hook.  R45 (rule 1): first, a readdress letter
    an older version planned that would re-send a silence letter is cancelled and handed to the person, so this run's
    draft and send steps never see it (``hand_over_silence_readdresses``).  Real runs only, as ``_discard_stale_drafts``: a
    dry run writes nothing that changes later behaviour, and its mailer only reports "would cancel"."""
    if ctx.send:
        hand_over_silence_readdresses(ctx.conn)
    data = {"messages": handle_messages(ctx), "time": handle_time(ctx), "hooks": {}}
    for hook in _load_hooks():
        data["hooks"][getattr(hook, "__module__", "hook")] = hook(ctx)
    return data


# ---------------------------------------------------------------------------
# status provider
# ---------------------------------------------------------------------------


def _status_provider() -> dict:
    """Cases by stage and the open deadlines due within seven days."""
    empty = {"cases_by_stage": {}, "deadlines_due_7d": [], "paused_cases": 0}
    try:
        if not db.default_path().is_file():
            return empty
        conn = db.connect()
    except Exception:
        return empty
    try:
        try:
            stages = conn.execute(
                "SELECT stage, COUNT(*) AS n FROM cases GROUP BY stage ORDER BY stage").fetchall()
            limit = (util.today_local() + _dt.timedelta(days=7)).isoformat()
            paused = len(paused_cases(conn))
            # One outcome function (FIX71): an extended, paused, answered or met deadline is not due.
            due = [r for r in conn.execute(
                "SELECT c.ref AS case_ref, d.* FROM deadlines d "
                "JOIN cases c ON c.id = d.case_id WHERE d.status = 'open' AND d.due_date <= ? "
                "ORDER BY d.due_date, d.id", (limit,)).fetchall()
                if deadline_outcome(conn, r)[0] in ("open", "missed")]
        except Exception:
            return empty
        return {"cases_by_stage": {r["stage"]: int(r["n"]) for r in stages},
                "paused_cases": paused,
                "deadlines_due_7d": [{"case": r["case_ref"], "kind": r["kind"],
                                      "due_date": r["due_date"]} for r in due]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Commands: cases, incidents
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def _stage_label(stage: str) -> str:
    if stage == "closed_claimed_erased":
        return "closed: erasure claimed by broker (not proof)"
    return stage


def _case_summary(row) -> dict:
    return {
        "ref": row["ref"], "broker_id": row["broker_id"], "subject_id": int(row["subject_id"]),
        "round": int(row["round"]), "stage": row["stage"], "stage_label": _stage_label(row["stage"]),
        "stage_reason": row["stage_reason"], "opened_at": row["opened_at"],
        "closed_at": row["closed_at"],
        "paused_at": row["paused_at"], "paused_reason": row["paused_reason"],
        "resume_hint": (f"put the broker back in scope or run cases resume {row['ref']} "
                        f"({_STILL_OUT_OF_SCOPE})"
                        if row["paused_at"] is not None else None),
    }


def cmd_cases_list(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        sql, params = "SELECT * FROM cases", ()
        if getattr(args, "stage", None):
            sql, params = sql + " WHERE stage = ?", (args.stage,)
        rows = conn.execute(sql + " ORDER BY id", params).fetchall()
        data = {"cases": [_case_summary(r) for r in rows]}
    finally:
        conn.close()
    if not cli._wants_json(args):
        for case in data["cases"]:
            line = f"{case['ref']}  {case['broker_id']}  round {case['round']}  {case['stage_label']}"
            if case["paused_at"] is not None:
                line += (f"  PAUSED since {case['paused_at'][:10]} ({case['paused_reason']}); "
                         f"{case['resume_hint']}")
            print(line)
    return data


def reply_view(conn, message_id) -> dict | None:
    """The real text of one inbound message for the person's terminal (D2); never for an agent."""
    if not str(message_id).isdigit():
        return None
    row = conn.execute("SELECT * FROM messages WHERE id = ? AND direction = 'in'",
                       (int(message_id),)).fetchone()
    if row is None:
        return None
    raw = classify._receipt_bytes(conn, row["eml_receipt_seq"])
    if raw is None:
        return None
    prepared = replysafety.prepare(
        raw, broker_domains=classify._broker_domains(conn, row["broker_id"]),
        own_bodies=classify._own_bodies(conn, row["case_id"]), subject_values=[])
    return replysafety.person_view(prepared, row["subject_line"], row["from_addr"])


def _message_summary(m, values, agent: bool, note: str) -> dict:
    entry = {"id": int(m["id"]), "direction": m["direction"], "received_at": m["received_at"],
             "classification": m["classification"], "confidence": m["confidence"],
             "needs_review": bool(m["needs_review"]), "handled_at": m["handled_at"]}
    if not agent:
        entry["excerpt"] = replysafety.redact_urls(m["excerpt"], values) if m["excerpt"] else m["excerpt"]
        return entry
    links = [x for x in _json_list(m["links_json"]) if isinstance(x, dict)]
    entry["rule_ids"] = _json_list(m["rule_ids_json"])
    entry["own_domain"] = "yes" if any(x.get("verdict") == "same_site" for x in links) else "no"
    entry["links"] = len(links)
    entry["attachments"] = len(_json_list(m["attachments_json"]))
    if m["direction"] == "in":
        entry["read_reply"] = note
    return entry


def cmd_cases_show(args) -> dict:
    """The timeline of one case; an agent sees no broker text, ``--reply`` shows it to a person."""
    from . import cli

    reply = bool(getattr(args, "reply", False))
    if reply:
        safety.refuse_unless_person_possible("cases show --reply")
    agent = replysafety.agent_mode()
    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        cid = int(case["id"])
        values = classify._subject_values(conn, cid)
        data = _case_summary(case)
        data["requests"] = [
            {"ref": r["ref"], "kind": r["kind"], "state": r["state"], "parent_ref": r["parent_ref"],
             "sent_at": r["sent_at"], "receipt_date": r["receipt_date"]}
            for r in conn.execute("SELECT * FROM requests WHERE case_id = ? ORDER BY id", (cid,))]
        note = replysafety.read_reply_note(case["ref"])
        messages = conn.execute("SELECT * FROM messages WHERE case_id = ? ORDER BY id", (cid,)).fetchall()
        data["messages"] = [_message_summary(m, values, agent, note) for m in messages]
        if reply:
            data["replies"] = [{"id": int(m["id"]), "reply": reply_view(conn, m["id"])}
                               for m in messages if m["direction"] == "in"]
        data["deadlines"] = [
            {"kind": d["kind"], "start_date": d["start_date"], "due_date": d["due_date"],
             "status": d["status"], "outcome": deadline_outcome(conn, d)[0],
             "paused_from": d["paused_from"],
             "paused_days": int(d["paused_days"]), "basis": d["basis"]}
            for d in conn.execute("SELECT * FROM deadlines WHERE case_id = ? ORDER BY id", (cid,))]
        data["incidents"] = [
            {"kind": i["kind"], "source": i["source"], "message_id": i["message_id"],
             "opened_at": i["opened_at"]}
            for i in conn.execute("SELECT * FROM incidents WHERE case_id = ? ORDER BY id", (cid,))]
        data["confirmations"] = confirmation_view(conn, cid)  # R44 (design 7)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"{data['ref']}  {data['broker_id']}  round {data['round']}  {data['stage_label']}")
        if data["paused_at"] is not None:
            print(f"  PAUSED since {data['paused_at'][:10]} ({data['paused_reason']}); "
                  f"{data['resume_hint']}")
        for r in data["requests"]:
            print(f"  request {r['ref']} {r['kind']} {r['state']}")
        for m in data["messages"]:
            print(f"  message {m['id']} {m['direction']} {m['classification']} {m.get('excerpt') or ''}")
        for item in data.get("replies", []):
            view = item["reply"]
            print(f"  reply {item['id']}:" + ("" if view else " (the stored message is not available)"))
            if view:
                for key in ("from", "subject", "text"):
                    print(f"    {key}: {view[key]}")
                for link in view["links"]:
                    print(f"    link ({link['verdict']}): {link['url']}")
                for att in view["attachments"]:
                    print(f"    attachment: {att['filename']} {att['content_type']} {att['size']} bytes")
        for d in data["deadlines"]:
            shown = d["status"] if d["outcome"] == d["status"] else f"{d['status']} ({d['outcome']})"
            print(f"  deadline {d['kind']} {d['due_date']} {shown}")
        for i in data["incidents"]:
            print(f"  incident {i['kind']} ({i['source']})")
        for c in data["confirmations"]:
            line = f"  date of {c['request_ref']}: {c['state']}, shown {c['shown_date']}"
            if c["confirmed_date"]:
                line += f", confirmed {c['confirmed_date']}"
            if c["task_id"] is not None:
                line += f"; task {c['task_id']}: {_confirm_commands(c['task_id'])}"
            print(line)
    return data


def cmd_cases_close(args) -> dict:
    """Human-only: close a case by hand; its open deadlines are cancelled."""
    from . import cli

    safety.require_human("cases close", "CLOSE CASE")
    reason = (args.reason or "").strip()
    if not reason:
        raise UsageError("cases close needs --reason TEXT")
    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        previous = case["stage"]
        if str(previous).startswith("closed"):
            raise UsageError(f"case {args.ref} is already closed ({previous}); a closed case "
                             "never moves")
        with db.transaction(conn):
            close_case(conn, case, stage="closed_by_human", reason=reason, human_closed=True,
                       cancel_reason="cancelled: case closed by a person")
            # A date that passed since the last run (the engine stops on a filed case, and a run
            # may simply not have come yet) was never marked: record it missed before the rest are
            # cancelled, whatever the stage (missed stays missed; FIX97, I19).
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? "
                         "WHERE case_id = ? AND status = 'open' AND paused_from IS NULL "
                         "AND due_date < ?",
                         (util.utcnow_iso(), int(case["id"]), util.today_local().isoformat()))
            conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? "
                         "WHERE case_id = ? AND status = 'open'",
                         (util.utcnow_iso(), int(case["id"])))
            receipts.store(
                conn, "human_decision", None,
                {"decision": "cases_close", "case_ref": str(case["ref"]),
                 "previous_stage": previous, "reason": reason},
                ref_table="cases", ref_id=int(case["id"]))
    finally:
        conn.close()
    data = {"ref": args.ref, "stage": "closed_by_human", "previous_stage": previous,
            "reason": reason}
    if not cli._wants_json(args):
        print(f"{args.ref}: {previous} -> closed_by_human")
    return data


def cmd_cases_cancel_pending(args) -> dict:
    """Human-only: cancel the unsent letters of one case and say which."""
    from . import cli

    safety.require_human("cases cancel-pending", "CANCEL PENDING")
    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        now = util.utcnow_iso()
        with db.transaction(conn):
            rows = conn.execute(
                "SELECT id, ref, kind FROM requests WHERE case_id = ? "
                "AND state IN ('planned', 'drafted', 'failed') ORDER BY id",
                (int(case["id"]),)).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE requests SET state = 'cancelled', state_reason = ?, "
                    "updated_at = ? WHERE id = ?",
                    ("cancelled by a person (cases cancel-pending)", now, int(row["id"])))
            if case["stage"] == "erasure_queued" and conn.execute(
                    "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' AND status = 'open'",
                    (int(case["id"]),)).fetchone() is None and conn.execute(
                    "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
                    "AND state IN ('planned', 'drafted', 'failed', 'sent', 'send_unknown')",
                    (int(case["id"]),)).fetchone() is None:
                # the stage must not claim a queued erasure after the person cancelled the only letter (I16)
                _set_case(conn, case, stage="access_sent", reason="the queued erasure letter was cancelled by a person")
            receipts.store(
                conn, "human_decision", None,
                {"decision": "cases_cancel_pending", "case_ref": str(case["ref"]),
                 "requests": [str(r["ref"]) for r in rows]},
                ref_table="cases", ref_id=int(case["id"]))
    finally:
        conn.close()
    data = {"ref": args.ref,
            "cancelled": [{"ref": str(r["ref"]), "kind": r["kind"]} for r in rows]}
    if not cli._wants_json(args):
        if rows:
            for r in rows:
                print(f"cancelled {r['ref']} ({r['kind']})")
        else:
            print(f"{args.ref}: no pending letters")
    return data


def cmd_cases_resume(args) -> dict:
    """Human-only: end the pause of a case now; its own re-scan date moves; statutory deadlines never do."""
    from . import cli

    safety.require_human("cases resume", "RESUME CASE")
    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        if not _case_open(case):
            raise UsageError(f"case {args.ref} is closed ({case['stage']}); a closed case is "
                             "never resumed and nothing is sent on it")
        if case["paused_at"] is None:
            raise UsageError(f"case {args.ref} is not paused")
        with db.transaction(conn):
            days = _resume_case(conn, case, util.today_local())
            receipts.store(
                conn, "human_decision", None,
                {"decision": "cases_resume", "case_ref": str(case["ref"]),
                 "paused_days": days},
                ref_table="cases", ref_id=int(case["id"]))
        out = any(str(r["ref"]) == str(case["ref"]) for r in
                  brokers.open_cases_out_of_scope(conn, config.load_config()))
    finally:
        conn.close()
    data = {"ref": args.ref, "paused_days": days, "broker_in_scope": not out}
    if not cli._wants_json(args):
        print(f"{args.ref}: resumed; our re-scan date moved by {days} day(s); statutory "
              "deadlines are unchanged")
        if out:
            print("warning: the broker is still outside the scope or disabled; the next real "
                  "run pauses this case again and nothing is sent to it")
    return data


def cmd_incidents_list(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        sql, params = ("SELECT i.*, c.ref AS case_ref FROM incidents i "
                       "LEFT JOIN cases c ON c.id = i.case_id"), ()
        if getattr(args, "kind", None):
            sql, params = sql + " WHERE i.kind = ?", (args.kind,)
        rows = conn.execute(sql + " ORDER BY i.id", params).fetchall()
        data = {"incidents": [
            {"id": int(r["id"]), "kind": r["kind"], "source": r["source"],
             "case": r["case_ref"], "broker_id": r["broker_id"], "message_id": r["message_id"],
             "detail": json.loads(r["detail_json"] or "{}"), "opened_at": r["opened_at"],
             "closed_at": r["closed_at"]} for r in rows]}
    finally:
        conn.close()
    if not cli._wants_json(args):
        for inc in data["incidents"]:
            print(f"{inc['id']}  {inc['kind']}  {inc['case']}  {inc['broker_id']}")
    return data


def register(subparsers) -> None:
    """Register ``cases`` and ``incidents`` and the ``status`` provider (PLAN.md WP13b)."""
    from . import cli

    common = cli.common_parser()
    cases = subparsers.add_parser("cases", help="list, show and close cases", parents=[common])
    sub = cases.add_subparsers(dest="cases_command", metavar="SUBCOMMAND")

    parser = sub.add_parser("list", help="list cases", parents=[common])
    parser.add_argument("--stage", metavar="S", default=None)
    parser.set_defaults(func=cmd_cases_list, command="cases list")

    parser = sub.add_parser("show", help="the timeline of one case", parents=[common])
    parser.add_argument("ref", metavar="REF")
    parser.add_argument("--reply", action="store_true",
                        help="print the real reply text and links, marked untrusted (human only)")
    parser.set_defaults(func=cmd_cases_show, command="cases show")

    parser = sub.add_parser("close", help="close a case by hand (human only)", parents=[common])
    parser.add_argument("ref", metavar="REF")
    parser.add_argument("--reason", metavar="TEXT", required=True)
    parser.set_defaults(func=cmd_cases_close, command="cases close")

    parser = sub.add_parser("cancel-pending", parents=[common],
                            help="cancel the unsent letters of a case (human only)")
    parser.add_argument("ref", metavar="REF")
    parser.set_defaults(func=cmd_cases_cancel_pending, command="cases cancel-pending")

    parser = sub.add_parser("resume", parents=[common],
                            help="end the pause of a case (human only)")
    parser.add_argument("ref", metavar="REF")
    parser.set_defaults(func=cmd_cases_resume, command="cases resume")

    parser = sub.add_parser("release-erasure", parents=[common],
                            help="queue a drafted erasure letter for sending (human only)")
    parser.add_argument("ref", metavar="REF")
    parser.set_defaults(func=cmd_cases_release_erasure, command="cases release-erasure")

    incidents = subparsers.add_parser("incidents", help="list incidents", parents=[common])
    sub = incidents.add_subparsers(dest="incidents_command", metavar="SUBCOMMAND")
    parser = sub.add_parser("list", help="list incidents", parents=[common])
    parser.add_argument("--kind", metavar="K", default=None)
    parser.set_defaults(func=cmd_incidents_list, command="incidents list")

    if _status_provider not in cli.status_providers:
        cli.status_providers.append(_status_provider)


__all__ = ["EFFECTS", "POST_HOOKS", "handle_messages", "handle_time", "named_controllers",
           "register", "step"]
