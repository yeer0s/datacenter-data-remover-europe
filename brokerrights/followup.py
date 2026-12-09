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

from . import (brokers, classify, clock, config, db, drafting, normalise, paths, receipts,
               replysafety, routine, safety, util)
from .errors import UsageError

logger = logging.getLogger(__name__)

#: ``task_key`` prefix of the human task that holds a drafted, unreleased erasure letter.
_DRAFT_KEY = "erasure_draft:"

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


def _set_case(conn, case, *, stage=None, reason=None) -> None:
    """Change a case's stage and/or ``stage_reason``; a closed stage stamps ``closed_at``."""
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
    if deadline is None or receipt is None:
        _set_case(m.conn, m.case, reason="extension notice not applied: no open statutory deadline")
        return
    paused = int(deadline["paused_days"] or 0)
    if not clock.extension_valid(receipt, m.date, paused):
        _set_case(m.conn, m.case, reason="extension notice late")
        return
    m.conn.execute(
        "UPDATE deadlines SET status = 'cancelled', updated_at = ? WHERE id = ?",
        (util.utcnow_iso(), int(deadline["id"])))
    _insert_deadline(
        m.conn, m.case, m.request, "extended_response", receipt,
        clock.extended_due(receipt, paused), "L03;E05",
        paused_from=deadline["paused_from"], paused_days=paused)
    _set_case(m.conn, m.case, reason="extension notice accepted")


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
    if deadline is not None:
        _pause(conn, deadline, m.date)
    _open_task(conn, "more_info", m.case, "",
               {"message_id": m.id, "excerpt": m.row["excerpt"], "note": MORE_INFO_NOTE})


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
    _set_case(m.conn, m.case, stage=stage, reason=f"reply: {m.cls} (message {m.id})")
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
    if case["stage"] == "closed_by_human":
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
_LIVE_STAGES_EXCLUDED = ("complaint_filed", "closed_by_human")


def _case_row(conn, case_id):
    return conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


def _case_open(case) -> bool:
    stage = str(case["stage"])
    return not stage.startswith("closed") and stage not in _LIVE_STAGES_EXCLUDED


def _substantive_reply(conn, case_id, request) -> bool:
    """True when a reviewed substantive reply reached the case strictly after *request* was sent.

    Compares the UTC ``received_at`` with ``requests.sent_at``, so a reply ingested before the
    letter left (even on the same local day) never answers it (F3, PLAN.md WP13 step 2).
    """
    marks = ", ".join("?" for _ in _SUBSTANTIVE)
    rows = conn.execute(
        "SELECT received_at FROM messages WHERE direction = 'in' AND case_id = ? "
        "AND needs_review = 0 AND classification IN (" + marks + ")",
        (case_id, *_SUBSTANTIVE)).fetchall()
    sent_at = request["sent_at"]
    since = _date(request["receipt_date"])
    for row in rows:
        if sent_at:
            if str(row["received_at"]) > str(sent_at):
                return True
            continue
        when = routine._local_date(row["received_at"])
        if when is not None and (since is None or when >= since):
            return True
    return False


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
        "AND state NOT IN ('sent', 'cancelled', 'failed', 'bounced')",
        (deadline["case_id"],)).fetchone()
    open_task = conn.execute(
        "SELECT 1 FROM human_tasks WHERE case_id = ? AND kind = 'more_info' AND status = 'open'",
        (deadline["case_id"],)).fetchone()
    if waiting is not None or open_task is not None:
        return None
    closed = conn.execute(
        "SELECT done_at FROM human_tasks WHERE case_id = ? AND kind = 'more_info' "
        "AND status = 'done' AND done_at IS NOT NULL ORDER BY done_at DESC LIMIT 1",
        (deadline["case_id"],)).fetchone()
    return None if closed is None else routine._local_date(closed["done_at"])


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


def _remind(ctx, today) -> int:
    conn = ctx.conn
    marks = ", ".join("?" for _ in _RESPONSE_KINDS)
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND paused_from IS NULL "
        "AND kind IN (" + marks + ") ORDER BY id", _RESPONSE_KINDS).fetchall()
    planned = 0
    for deadline in rows:
        due = _date(deadline["due_date"])
        if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):
            continue
        request = conn.execute("SELECT * FROM requests WHERE id = ?",
                               (deadline["request_id"],)).fetchone()
        case = _case_row(conn, deadline["case_id"])
        if request is None or case is None or not _case_open(case):
            continue
        if _substantive_reply(conn, int(case["id"]), request):
            continue
        earlier = conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ?",
            (int(case["id"]), str(request["ref"]))).fetchone()
        with db.transaction(conn):
            if earlier is None:
                broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                                      (case["broker_id"],)).fetchone()
                contact = _contact_or_task(conn, case, broker, str(request["ref"]))
                if contact is None:
                    continue
                routine.insert_planned(
                    conn, case_row=case, broker_row=broker, kind="reminder",
                    parent_ref=str(request["ref"]), contact_id=int(contact["id"]),
                    dry=not ctx.send)
                planned += 1
            conn.execute("UPDATE deadlines SET status = 'missed', updated_at = ? WHERE id = ?",
                         (util.utcnow_iso(), int(deadline["id"])))
    return planned


def _escalate(ctx, today) -> int:
    conn = ctx.conn
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'reminder_window' "
        "ORDER BY id").fetchall()
    escalated = 0
    for deadline in rows:
        due = _date(deadline["due_date"])
        if due is None or today <= due:
            continue
        reminder = conn.execute("SELECT * FROM requests WHERE id = ?",
                                (deadline["request_id"],)).fetchone()
        case = _case_row(conn, deadline["case_id"])
        if reminder is None or case is None:
            continue
        reminded = conn.execute("SELECT * FROM requests WHERE ref = ?",
                                (reminder["parent_ref"],)).fetchone()
        if reminded is None:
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
    subject, body, ref, digest = _draft_letter(conn, case, broker, contact, parent_ref)
    path = paths.home() / "outbox" / "drafts" / f"{case['ref']}.eml"
    from_addr = str((config.load_config().get("mail") or {}).get("from_address", ""))
    util.atomic_write(path, drafting.build_eml(
        from_addr, str(contact["value"]), subject, body,
        drafting.message_id_for(ref, from_addr)))
    _open_task(conn, "erasure_draft", case, f"{_DRAFT_KEY}{parent_ref}", {
        "request_ref": parent_ref, "draft_path": str(path), "broker": str(broker["name"]),
        "to": str(contact["value"]), "letter_ref": ref, "body_sha256": digest,
        "reason": "no reply after the reminder: an erasure letter is drafted, not queued",
        "release_command": f"python -m brokerrights cases release-erasure {case['ref']}"})


def _draft_letter(conn, case, broker, contact, parent_ref):
    """Render the erasure letter as ``release-erasure`` will send it.

    Returns ``(subject, body, ref, digest)``: *ref* is the reference ``insert_planned``
    gives the next request of the case; *digest* hashes the body with today's date
    replaced, so only a changed recipient, template, reference or text changes it.
    """
    count = conn.execute("SELECT COUNT(*) FROM requests WHERE case_id = ?",
                         (int(case["id"]),)).fetchone()[0]
    language = drafting.letter_language(broker, conn, dry=True)
    request = {
        "ref": f"{case['ref']}-{int(count) + 1:02d}", "case_id": int(case["id"]),
        "subject_id": int(case["subject_id"]), "broker_id": str(case["broker_id"]),
        "kind": "erasure_objection", "parent_ref": parent_ref,
        "contact_id": int(contact["id"]), "language": language,
    }
    subject, body = drafting.render(conn, request, dry=True)
    today = drafting.format_date(util.today_local(), language)
    digest = util.sha256_hex(body.replace(today, "<today>").encode("utf-8"))
    return subject, body, str(request["ref"]), digest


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
            raise UsageError(f"case {args.ref} has no open erasure draft to release")
        if not _case_open(case):
            raise UsageError(f"case {args.ref} is closed")
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)).fetchone()
        contact = brokers.pick_contact(conn, str(case["broker_id"]))
        if contact is None:
            raise UsageError("the broker has no active address")
        drafted = json.loads(task["payload_json"])
        parent_ref = drafted["request_ref"]
        _, _, ref, digest = _draft_letter(conn, case, broker, contact, parent_ref)
        already = conn.execute(
            "SELECT 1 FROM requests WHERE subject_id = ? AND broker_id = ? "
            "AND kind = 'erasure_objection' AND round = ? AND parent_ref = ?",
            (int(case["subject_id"]), str(case["broker_id"]), int(case["round"]),
             parent_ref)).fetchone()
        if already is None and (
                drafted.get("to"), drafted.get("letter_ref"), drafted.get("body_sha256")) != (
                str(contact["value"]), ref, digest):
            # The letter would differ from the draft the person read: send nothing.
            with db.transaction(conn):
                conn.execute(
                    "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
                    "WHERE id = ?",
                    (util.canonical_json({"decision": "draft_stale"}), util.utcnow_iso(),
                     int(task["id"])))
                _draft_erasure(conn, case, broker, contact, parent_ref)
            raise UsageError(
                f"the erasure draft for case {args.ref} was out of date (the address, the "
                "reference or the text changed since it was written); nothing was queued. "
                "A new draft is written and its task is open: read it, then run "
                f"release-erasure {args.ref} again")
        now = util.utcnow_iso()
        with db.transaction(conn):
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


def _rescan(ctx, today) -> dict:
    conn = ctx.conn
    result = {"opened": 0, "skipped_shared": 0}
    rows = conn.execute(
        "SELECT * FROM deadlines WHERE status = 'open' AND kind = 'rescan_due' "
        "AND due_date <= ? ORDER BY due_date, id", (today.isoformat(),)).fetchall()
    for deadline in rows:
        case = _case_row(conn, deadline["case_id"])
        if case is None:
            continue
        subject = conn.execute("SELECT active FROM subjects WHERE id = ?",
                               (case["subject_id"],)).fetchone()
        broker = conn.execute("SELECT * FROM brokers WHERE id = ?",
                              (case["broker_id"],)).fetchone()
        if subject is None or not subject["active"] or broker is None or not broker["enabled"]:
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
    resumed = _resume_paused(ctx)
    reminders = _remind(ctx, today)
    escalated = _escalate(ctx, today)
    rescan = _rescan(ctx, today)
    return {"resumed": resumed, "reminders": reminders, "escalated": escalated,
            "rescans": rescan["opened"], "rescans_skipped_shared": rescan["skipped_shared"]}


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
    empty = {"cases_by_stage": {}, "deadlines_due_7d": []}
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
            due = conn.execute(
                "SELECT c.ref AS case_ref, d.kind, d.due_date FROM deadlines d "
                "JOIN cases c ON c.id = d.case_id WHERE d.status = 'open' AND d.due_date <= ? "
                "ORDER BY d.due_date, d.id", (limit,)).fetchall()
        except Exception:
            return empty
        return {"cases_by_stage": {r["stage"]: int(r["n"]) for r in stages},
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
            print(f"{case['ref']}  {case['broker_id']}  round {case['round']}  {case['stage_label']}")
    return data


def cmd_cases_show(args) -> dict:
    """The timeline of one case; message bodies are never shown, only safe excerpts."""
    from . import cli

    conn = _connect()
    try:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (args.ref,)).fetchone()
        if case is None:
            raise UsageError(f"no case {args.ref!r}")
        cid = int(case["id"])
        data = _case_summary(case)
        data["requests"] = [
            {"ref": r["ref"], "kind": r["kind"], "state": r["state"], "parent_ref": r["parent_ref"],
             "sent_at": r["sent_at"], "receipt_date": r["receipt_date"]}
            for r in conn.execute("SELECT * FROM requests WHERE case_id = ? ORDER BY id", (cid,))]
        data["messages"] = [
            {"id": int(m["id"]), "direction": m["direction"], "received_at": m["received_at"],
             "classification": m["classification"], "confidence": m["confidence"],
             "needs_review": bool(m["needs_review"]), "excerpt": m["excerpt"],
             "handled_at": m["handled_at"]}
            for m in conn.execute("SELECT * FROM messages WHERE case_id = ? ORDER BY id", (cid,))]
        data["deadlines"] = [
            {"kind": d["kind"], "start_date": d["start_date"], "due_date": d["due_date"],
             "status": d["status"], "paused_from": d["paused_from"],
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
        for r in data["requests"]:
            print(f"  request {r['ref']} {r['kind']} {r['state']}")
        for m in data["messages"]:
            print(f"  message {m['id']} {m['direction']} {m['classification']} {m['excerpt'] or ''}")
        for d in data["deadlines"]:
            print(f"  deadline {d['kind']} {d['due_date']} {d['status']}")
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
        with db.transaction(conn):
            _set_case(conn, case, stage="closed_by_human", reason=reason)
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
    parser.set_defaults(func=cmd_cases_show, command="cases show")

    parser = sub.add_parser("close", help="close a case by hand (human only)", parents=[common])
    parser.add_argument("ref", metavar="REF")
    parser.add_argument("--reason", metavar="TEXT", required=True)
    parser.set_defaults(func=cmd_cases_close, command="cases close")

    parser = sub.add_parser("cancel-pending", parents=[common],
                            help="cancel the unsent letters of a case (human only)")
    parser.add_argument("ref", metavar="REF")
    parser.set_defaults(func=cmd_cases_cancel_pending, command="cases cancel-pending")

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
