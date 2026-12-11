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

from . import (brokers, classify, clock, config, db, drafting, normalise, paths, receipts,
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


def _set_case(conn, case, *, stage=None, reason=None) -> bool:
    """The one writer of ``cases.stage`` and ``stage_reason`` (FIX69); a closed stage stamps ``closed_at``.

    Refuses every move of a case that is already closed (``closed_*`` or ``complaint_filed``,
    the one :func:`drafting.case_is_open` predicate), read from the database and not from the
    caller's possibly stale row: a closed case never moves.  A note on a closed case (reason
    only, e.g. a re-scan skip) is still written.  Returns whether it wrote.
    """
    current = conn.execute("SELECT stage FROM cases WHERE id = ?", (int(case["id"]),)).fetchone()
    if current is None or (stage is not None and not drafting.case_is_open(current)):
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


def close_case(conn, case, *, stage, reason, cancel_reason=None) -> int:
    """The one routine every path that ends a case runs (FIX63): set the stage, then cancel
    every request still waiting to go out (planned, drafted, failed, and a released erasure
    draft, which is a drafted request).  ``complaint_filed`` counts as closed for sending:
    nothing automatic goes to a broker once a complaint is filed.  Returns how many requests
    were cancelled.  Deadlines stay with the caller, which knows whether they were met or not.
    """
    if not _set_case(conn, case, stage=stage, reason=reason):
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
    """The contact a letter goes to, or ``None`` after marking the case ``needs_address``."""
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
        row = None
        if self.row["request_id"] is not None:
            row = self.conn.execute(
                "SELECT * FROM requests WHERE id = ?", (self.row["request_id"],)
            ).fetchone()
        if row is None:
            row = self.conn.execute(
                "SELECT * FROM requests WHERE case_id = ? "
                "ORDER BY (state = 'sent') DESC, id DESC LIMIT 1",
                (int(self.case["id"]),),
            ).fetchone()
        return row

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
    _set_case(m.conn, m.case, reason="extension notice accepted")


def _cancel_reminders(conn, case, request, extended_due) -> None:
    """An accepted extension ends the silence the reminders were for (FIX71).

    The reminders of that request that have not gone out are cancelled with the send-gate
    marker (so a reminder for the extended date can still be planned), and the open reminder
    window of every reminder of it is cancelled.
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
        "WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ?)",
        (now, int(case["id"]), parent))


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
    routine.insert_planned(
        conn, case_row=m.case, broker_row=m.broker, kind="readdress",
        parent_ref=m.ref, contact_id=new_id, dry=not ctx.send)


def _close_after_claim(ctx, m, incident_kind, stage) -> None:
    detail = {"excerpt": m.row["excerpt"]}
    _incident(m.conn, m.case, incident_kind, m.id, detail)
    for deadline in _open_response_deadlines(m):
        _deadline_met(m.conn, deadline)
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
    if m.request is not None and m.request["kind"] == "access":
        contact = _contact_or_task(conn, m.case, m.broker, m.ref)
        if contact is not None and (ctx.cfg.get("routine") or {}).get(
                "draft_erasure_on_silence", False):
            if conn.execute(
                    "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                    "AND status = 'open' AND task_key LIKE ?",
                    (int(m.case["id"]), _DRAFT_KEY + "%")).fetchone() is None:
                _draft_erasure(conn, m.case, m.broker, contact, m.ref)
        elif contact is not None:
            routine.insert_planned(
                conn, case_row=m.case, broker_row=m.broker, kind="erasure_objection",
                parent_ref=m.ref, contact_id=int(contact["id"]), dry=not ctx.send)
            _set_case(conn, m.case, stage="erasure_queued")
    elif m.request is not None and m.request["kind"] == "erasure_objection":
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


# ---------------------------------------------------------------------------
# handle_messages
# ---------------------------------------------------------------------------


def _handle_one(ctx, row, case) -> str:
    """Apply one message inside the caller's transaction; return what happened."""
    conn = ctx.conn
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
    until = None
    if sent_at:
        for other in conn.execute(
                "SELECT * FROM requests WHERE case_id = ? AND sent_at IS NOT NULL "
                "AND sent_at > ? ORDER BY sent_at, id", (case_id, sent_at)).fetchall():
            if _chain_root(conn, other)["id"] != root["id"]:
                until = str(other["sent_at"])
                break
    since = _date(root["receipt_date"])
    found = []
    for row in rows:
        if row["request_id"] is not None and row["match_method"] == "in_reply_to":
            answered = conn.execute("SELECT * FROM requests WHERE id = ?",
                                    (row["request_id"],)).fetchone()
            if answered is not None:
                if _chain_root(conn, answered)["id"] == root["id"] and (
                        not sent_at or str(row["received_at"]) > str(sent_at)):
                    found.append(row["received_at"])
                continue
        if sent_at:
            if str(row["received_at"]) > str(sent_at) and (
                    until is None or str(row["received_at"]) < until):
                found.append(row["received_at"])
            continue
        when = routine._local_date(row["received_at"])
        if when is not None and (since is None or when >= since):
            found.append(row["received_at"])
    return found


def _substantive_reply(conn, case_id, request) -> bool:
    """True when a reviewed substantive reply reached the case strictly after *request* was sent."""
    return bool(_substantive_replies(conn, case_id, request))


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
    extension = (deadline["kind"] == "statutory_response" and deadline["request_id"] is not None
                 and conn.execute(
                     "SELECT 1 FROM deadlines WHERE request_id = ? AND id > ? AND kind = "
                     "'extended_response' AND status != 'cancelled'",
                     (int(deadline["request_id"]), int(deadline["id"]))).fetchone() is not None)
    if status == "cancelled":
        # An extension accepted in time cancels the statutory row: the same fact, and so the
        # same outcome, as one reviewed late (FIX71).
        return ("extended", None) if extension else ("cancelled", None)
    due = _date(deadline["due_date"])
    first = None
    if deadline["kind"] in _RESPONSE_KINDS and deadline["request_id"] is not None:
        request = conn.execute("SELECT * FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
        if request is not None:
            days = [routine._local_date(at) for at in
                    _substantive_replies(conn, int(deadline["case_id"]), request)]
            days = sorted(day for day in days if day is not None)
            first = days[0] if days else None
    if first is not None and due is not None and first <= due:
        return "met", first
    if status == "open" and deadline["paused_from"] is not None:
        return "paused", first  # the program's own clock is suspended: not ended, not missed
    if extension and status in ("open", "missed"):
        return "extended", first  # a valid extension is on record; the date itself stays as it was
    passed = due is not None and (today > due or status == "missed")
    if first is not None and passed:
        return "answered_late", first
    if status == "met":
        return "met", first
    return ("missed", None) if passed else (status, None)


def silence_verdict(conn, parent, today=None):
    """May a letter that exists because of SILENCE go out for *parent* today? (FIX70)

    Returns ``(verdict, reason)``: ``ok`` (the CURRENT response date, an extension included, is
    missed and today is after it plus the grace), ``early`` (not yet: hold the letter) or
    ``obsolete`` (met, answered late, extended or superseded: cancel it).
    """
    today = today or util.today_local()
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE request_id = ? AND status != 'cancelled' AND kind IN ("
        + marks + ") ORDER BY id", (int(parent["id"]), *_RESPONSE_KINDS)).fetchall()
    if not rows:
        return "ok", ""  # no deadline to read: nothing says the silence is not real
    last = rows[-1]
    outcome = deadline_outcome(conn, last, today)[0]
    if outcome in ("met", "answered_late"):
        return "obsolete", f"the request was answered ({outcome.replace('_', ' ')})"
    if outcome == "paused":
        return "early", "the response date is paused"
    if outcome != "missed":
        if len(rows) > 1:
            return "obsolete", f"the response date moved to {last['due_date']} (extended or superseded)"
        return "early", f"the response date {last['due_date']} has not passed"
    due = _date(last["due_date"])
    if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
        return "early", f"today is not after the response date {last['due_date']} plus the grace"
    return "ok", ""


def _due_after_pause(deadline, paused_days: int) -> _dt.date:
    start = _date(deadline["start_date"])
    if deadline["kind"] == "extended_response":
        return clock.extended_due(start, paused_days)
    return clock.response_due(start, paused_days)


def _resume_one(conn, deadline, on: _dt.date) -> None:
    row = dict(deadline)
    on = max(on, _date(row["paused_from"]))
    paused_days = clock.resume(row, on)
    conn.execute(
        "UPDATE deadlines SET paused_from = NULL, paused_days = ?, due_date = ?, "
        "updated_at = ? WHERE id = ?",
        (paused_days, _due_after_pause(deadline, paused_days).isoformat(),
         util.utcnow_iso(), int(deadline["id"])))


def _resume_date(conn, deadline):
    """The date a paused deadline restarts, or ``None`` while it must stay paused."""
    request = None
    if deadline["request_id"] is not None:
        request = conn.execute("SELECT ref FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
    if request is not None:
        sent = conn.execute(
            "SELECT receipt_date FROM requests WHERE case_id = ? AND kind = 'id_wall_reply' "
            "AND parent_ref = ? AND state = 'sent' AND receipt_date IS NOT NULL "
            "ORDER BY id LIMIT 1", (deadline["case_id"], request["ref"])).fetchone()
        if sent is not None:
            return _date(sent["receipt_date"])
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
    paused = deadline["paused_from"]
    for task in conn.execute(
            "SELECT done_at, payload_json FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
            "AND status = 'done' AND done_at IS NOT NULL ORDER BY done_at DESC",
            (deadline["case_id"],)).fetchall():
        on = routine._local_date(task["done_at"])
        mine = json.loads(task["payload_json"]).get("paused_from")
        # A task answers only the pause it was opened for (FIX74); a task row from before the
        # stamp existed has none and still counts.
        if on is not None and (mine is None or mine == paused):
            return on
    return None


def _resume_paused(ctx) -> int:
    conn = ctx.conn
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


def _remind(ctx, today, held=frozenset()) -> int:
    conn = ctx.conn
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND paused_from IS NULL "
        "AND kind IN (" + marks + ") ORDER BY id", _RESPONSE_KINDS).fetchall()
    planned = 0
    for deadline in rows:
        due = _date(deadline["due_date"])
        outcome = deadline_outcome(conn, deadline, today)[0]
        if outcome == "met":  # open only because a reply in time (a refusal) never closed it
            with db.transaction(conn):
                _deadline_met(conn, deadline)
            continue
        if outcome == "extended":  # a valid extension owns the date; its own row is reminded
            continue
        if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
            continue
        request = conn.execute("SELECT * FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
        case = _case_row(conn, deadline["case_id"])
        if request is None or case is None or not _case_open(case):
            continue
        if outcome == "answered_late":  # a late reply: the date stays missed, no reminder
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
            if earlier is None:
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
                    # for this silence.
                    conn.execute(
                        "UPDATE requests SET state = 'planned', state_reason = NULL, "
                        "contact_id = ?, body_sha256 = NULL, updated_at = ? WHERE case_id = ? "
                        "AND kind = 'reminder' AND parent_ref = ? AND state = 'cancelled' "
                        "AND state_reason LIKE 'send gate:%'",
                        (int(contact["id"]), util.utcnow_iso(), int(case["id"]),
                         str(request["ref"])))
                planned += 1
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                         (util.utcnow_iso(), int(deadline["id"])))
    return planned + _remind_held(ctx, held)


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


def _escalate(ctx, today, held=frozenset()) -> int:
    conn = ctx.conn
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'reminder_window' "
        "ORDER BY id").fetchall()
    escalated = 0
    for deadline in rows:
        if deadline_outcome(conn, deadline, today)[0] != "missed":  # not yet over, or not ours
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
            with db.transaction(conn):
                conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? "
                             "WHERE id = ?", (now, int(deadline["id"])))
            continue
        if _substantive_reply(conn, int(case["id"]), reminded):
            with db.transaction(conn):
                _deadline_met(conn, deadline)
            continue
        verdict = silence_verdict(conn, reminded, today)[0]
        if verdict != "ok":  # an extension, a reply or a pause means this silence is not one (FIX70)
            if verdict == "obsolete":
                with db.transaction(conn):
                    conn.execute("UPDATE deadlines SET status = 'cancelled', updated_at = ? "
                                 "WHERE id = ?", (now, int(deadline["id"])))
            continue
        is_access = reminded["kind"] == "access"
        reason = "silence_access" if is_access else "silence_erasure"
        with db.transaction(conn):
            _set_case(conn, case, stage="escalation_ready", reason=reason)
            _incident(conn, case, "silence", None,
                      {"request_ref": str(reminded["ref"]), "reminder_ref": str(reminder["ref"]),
                       "reason": reason}, source="deadline")
            if is_access:
                broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                                      (case["broker_id"],)).fetchone()
                contact = brokers.pick_contact(conn, str(case["broker_id"]))
                if contact is None:
                    _open_task(conn, "new_address", case, str(reminded["ref"]),
                               {"request_ref": str(reminded["ref"]),
                                "reason": "no active address on the broker's domains"})
                elif (ctx.cfg.get("routine") or {}).get("draft_erasure_on_silence", False):
                    _draft_erasure(conn, case, broker, contact, str(reminded["ref"]))
                else:
                    routine.insert_planned(
                        conn, case_row=case, broker_row=broker, kind="erasure_objection",
                        parent_ref=str(reminded["ref"]), contact_id=int(contact["id"]),
                        dry=not ctx.send)
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                         (now, int(deadline["id"])))
        escalated += 1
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
    body and *subject_digest* the subject, each with today's date replaced, so only a
    changed recipient, template, reference or text changes them.  The language is the
    one ``insert_planned`` will use (``dry=False``: approved samples only, else EN), so
    the person reads the letter that release queues (the send run renders it again).
    """
    count = conn.execute("SELECT COUNT(*) FROM requests WHERE case_id = ?",
                         (int(case["id"]),)).fetchone()[0]
    # A letter the send run refused after release keeps its request (and so its reference).
    refused = conn.execute(
        "SELECT ref FROM requests WHERE case_id = ? AND kind = 'erasure_objection' "
        "AND parent_ref = ? AND state = 'cancelled' AND state_reason LIKE "
        "'released draft changed%'", (int(case["id"]), parent_ref)).fetchone()
    language = drafting.letter_language(broker, conn, dry=False)
    request = {
        "ref": (str(refused["ref"]) if refused is not None
                else f"{case['ref']}-{int(count) + 1:02d}"), "case_id": int(case["id"]),
        "subject_id": int(case["subject_id"]), "broker_id": str(case["broker_id"]),
        "kind": "erasure_objection", "parent_ref": parent_ref,
        "contact_id": int(contact["id"]), "language": language,
    }
    subject, body = drafting.render(conn, request, dry=True)
    today = drafting.format_date(util.today_local(), language)
    digest = util.sha256_hex(body.replace(today, "<today>").encode("utf-8"))
    subject_digest = util.sha256_hex(subject.replace(today, "<today>").encode("utf-8"))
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
                "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
                "AND status = 'done' AND decision_json LIKE ? LIMIT 1",
                (int(case["id"]), '%"draft_discarded"%')).fetchone()
            if discarded is not None:
                raise UsageError(f"case {args.ref}: {_DISCARD_NOTE}; nothing was queued")
            raise UsageError(f"case {args.ref} has no open erasure draft to release")
        if not _case_open(case):
            raise UsageError(f"case {args.ref} is closed")
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)).fetchone()
        contact = brokers.pick_contact(conn, str(case["broker_id"]))
        if contact is None:
            raise UsageError("the broker has no active address")
        drafted = json.loads(task["payload_json"])
        parent_ref = drafted["request_ref"]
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
            "AND NOT (state = 'cancelled' AND state_reason LIKE 'released draft changed%')",
            (int(case["subject_id"]), str(case["broker_id"]), int(case["round"]),
             parent_ref)).fetchone()
        refused = conn.execute(
            "SELECT id FROM requests WHERE subject_id = ? AND broker_id = ? "
            "AND kind = 'erasure_objection' AND round = ? AND parent_ref = ? "
            "AND state = 'cancelled' AND state_reason LIKE 'released draft changed%'",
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


def _rescan(ctx, today, held=frozenset()) -> dict:
    conn = ctx.conn
    result = {"opened": 0, "skipped_shared": 0}
    # A re-scan of a broker outside the scope (or disabled) waits, unconsumed, until it is back.
    eligible = {str(row["id"]) for row in brokers.eligible_brokers(conn, ctx.cfg, strict=False)}
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'rescan_due' "
        "AND due_date <= ? ORDER BY due_date, id", (today.isoformat(),)).fetchall()
    for deadline in rows:
        case = _case_row(conn, deadline["case_id"])
        if case is None or int(case["id"]) in held:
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
    resumed = _resume_paused(ctx)
    reminders = _remind(ctx, today, held)
    escalated = _escalate(ctx, today, held)
    rescan = _rescan(ctx, today, held)
    return {"resumed": resumed, "reminders": reminders, "escalated": escalated,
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
    """The routine's ``followup`` step: messages, then time, then every post hook."""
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
        if not _case_open(case):
            raise UsageError(f"case {args.ref} is already closed ({previous}); a closed case "
                             "never moves")
        with db.transaction(conn):
            close_case(conn, case, stage="closed_by_human", reason=reason,
                       cancel_reason="cancelled: case closed by a person")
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
