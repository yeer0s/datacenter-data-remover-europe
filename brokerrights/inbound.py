"""Inbound mail: maildrop and read-only IMAP, matching, sender authentication (WP10b).

Replies from brokers enter the database here as untrusted, hashed evidence.
Nothing in this module reads a body for meaning (WP11 and WP12 do); it only
decides *whose* reply a message is, and only links it to a case when the sender
is proven by the rules in PLAN.md WP10:

* ``auth_result`` trusts only the topmost ``Authentication-Results`` header
  whose authserv-id equals the configured ``trusted_authserv_id``.
* ``match`` links a message by a quoted Message-ID or case ref **and** a sender
  domain that belongs to that case's broker.  A bounce changes a request only
  when it quotes one of our Message-IDs, is authenticated, and comes from our
  own mail provider or the broker (m2, D15).  Everything else is a
  ``stranger``, with a ``review_reply`` task when it quotes something of ours.
* IMAP is read-only: ``login``, ``select(readonly=True)``, ``uid SEARCH``,
  ``uid FETCH ... BODY.PEEK[]`` and ``logout``; never ``STORE``, ``EXPUNGE``,
  ``COPY``, ``MOVE`` or ``APPEND``.

``imaplib`` and ``ssl`` are imported here and in ``mailer.py`` only (PLAN.md
section 6.0 rule 7).
"""

from __future__ import annotations

import datetime as _dt
import email
import email.policy
import email.utils
import imaplib
import json
import logging
import os
import re
import ssl
from pathlib import Path
from typing import NamedTuple

from . import db, drafting, mailer, normalise, paths, receipts, safety as safety_rules, util
from .errors import BrError, SafetyRefusal

logger = logging.getLogger(__name__)

#: A message larger than this is stored as evidence but never parsed (step 1).
MAX_MESSAGE_BYTES = 10 * 1024 * 1024

#: Seconds an IMAP socket may stay silent before the run gives up.
SOCKET_TIMEOUT = 30

#: IMAP ``SINCE`` reaches this many days before the last run.
IMAP_LOOKBACK_DAYS = 14

#: The real SSL client; a patched ``imaplib.IMAP4_SSL`` is never confused with it.
_REAL_SSL_CLIENT = imaplib.IMAP4_SSL

_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_REF_RE = re.compile(r"\[(BR-[A-Z2-7]{8})\]")
_MSGID_RE = re.compile(r"<[^<>\s]+>")
_STATUS_RE = re.compile(r"(?im)^\s*Status:\s*([245]\.\d{1,3}\.\d{1,3})\b")
_RESULT_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*([A-Za-z0-9_-]+)(.*)$", re.S)
_PROP_RE = re.compile(r"([A-Za-z0-9_.-]+)\s*=\s*\"?([^\s;\"]+)\"?")

SPOOF_NOTE = "possible spoof: ref quoted from a non-broker domain"
UNAUTH_BOUNCE_NOTE = "unauthenticated bounce"

_MAILER_LOCALPARTS = ("mailer-daemon", "postmaster")


class ImapError(Exception):
    """The IMAP side of a run failed; the run records it and does not send."""


class Match(NamedTuple):
    """Everything :func:`ingest_raw` needs to know about one message."""

    method: str
    request: object
    case: object
    broker: object
    classification: str | None = None
    needs_review: int = 0
    bounce: str | None = None  # "hard" | "soft" for a trusted bounce
    task: dict | None = None  # a review_reply task to open


class FetchedMessage(NamedTuple):
    """One raw message read from IMAP, with the cursor that produced it."""

    origin: str
    prefix: str  # meta key prefix of its folder: "imap_" or "imap_sent_"
    uid: int
    raw: bytes


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _text(msg, name: str) -> str:
    """The header *name* as one printable string, ``""`` when absent or broken."""
    try:
        value = msg[name]
    except Exception:  # a malformed header must never stop the run
        return ""
    return "" if value is None else str(value).strip()


def _sender_domain(msg) -> str:
    """Registrable domain of the ``From`` address, ``""`` when there is none."""
    return normalise.domain_of_email(email.utils.parseaddr(_text(msg, "From"))[1])


def _sender_address(msg) -> str:
    return email.utils.parseaddr(_text(msg, "From"))[1].lower()


def _registrable(host: str) -> str:
    host = (host or "").strip().lower().rstrip(".")
    if not host or not re.search(r"[a-z]", host):  # empty, or an IP address
        return ""
    return normalise.registrable(host) or ""


def _message_ids(value: str) -> list[str]:
    return _MSGID_RE.findall(value or "")


def _broker_domains(broker) -> set[str]:
    if broker is None:
        return set()
    try:
        values = json.loads(broker["domains_json"] or "[]")
    except (TypeError, ValueError):
        return set()
    return {str(v).lower().rstrip(".") for v in values if v}


def _our_message_ids(conn) -> dict[str, int | None]:
    """Map every Message-ID of an ``out`` message to its request id."""
    rows = conn.execute(
        "SELECT message_id_hdr, request_id FROM messages WHERE direction = 'out'"
    ).fetchall()
    return {str(r["message_id_hdr"]): r["request_id"] for r in rows}


def _request(conn, request_id):
    if request_id is None:
        return None
    return conn.execute(
        "SELECT * FROM requests WHERE id = ?", (request_id,)
    ).fetchone()


def _case(conn, case_id):
    if case_id is None:
        return None
    return conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


def _broker(conn, broker_id):
    if broker_id is None:
        return None
    return conn.execute(
        "SELECT * FROM brokers WHERE id = ?", (broker_id,)
    ).fetchone()


def _open_task(conn, kind, *, case_id, broker_id, task_key, payload, now) -> None:
    """Insert one open human task, ignoring a duplicate open one."""
    conn.execute(
        "INSERT OR IGNORE INTO human_tasks "
        "(kind, case_id, broker_id, task_key, payload_json, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (kind, case_id, broker_id, task_key, util.canonical_json(payload), now),
    )


# ---------------------------------------------------------------------------
# Sender authentication
# ---------------------------------------------------------------------------


def _parse_auth_header(text: str) -> tuple[str, list[tuple[str, str, dict]]]:
    """Split one ``Authentication-Results`` value into (authserv-id, results)."""
    text = re.sub(r"\([^)]*\)", " ", text)
    parts = text.split(";")
    head = parts[0].split()
    results = []
    for part in parts[1:]:
        found = _RESULT_RE.match(part)
        if not found:
            continue
        props = {k.lower(): v for k, v in _PROP_RE.findall(found.group(3))}
        results.append((found.group(1).lower(), found.group(2).lower(), props))
    return (head[0] if head else ""), results


def _domain_of(value: str) -> str:
    value = (value or "").strip().strip("<>")
    return _registrable(value.rsplit("@", 1)[-1])


def auth_result(msg, authserv_id: str) -> str:
    """Return ``pass``, ``fail``, ``none`` or ``unknown`` for *msg*.

    Only ``Authentication-Results`` headers whose first token equals
    *authserv_id* exactly count, and only the topmost of them: headers added
    below it could have been forged by the sender.  An empty *authserv_id*
    trusts nothing, so the answer is ``unknown``.
    """
    if not authserv_id:
        return "unknown"

    trusted = None
    for value in msg.get_all("Authentication-Results") or []:
        ident, results = _parse_auth_header(str(value))
        if ident == authserv_id:
            trusted = results  # get_all is in document order: first is topmost
            break
    if trusted is None:
        return "unknown"

    from_domain = _sender_domain(msg)
    failed = False
    for method, result, props in trusted:
        if method == "dmarc" and result == "pass":
            return "pass"
        if method == "dkim" and result == "pass":
            signer = props.get("header.d") or props.get("header.i") or ""
            if from_domain and _domain_of(signer) == from_domain:
                return "pass"
        if method == "spf" and result == "pass":
            if from_domain and _domain_of(props.get("smtp.mailfrom", "")) == from_domain:
                return "pass"
        if method in ("dmarc", "dkim", "spf") and result == "fail":
            failed = True
    return "fail" if failed else "none"


# ---------------------------------------------------------------------------
# Bounces
# ---------------------------------------------------------------------------


def _is_bounce(msg) -> bool:
    if msg.get_content_type() == "multipart/report":
        if str(msg.get_param("report-type") or "").lower() == "delivery-status":
            return True
    local = email.utils.parseaddr(_text(msg, "From"))[1].rpartition("@")[0]
    return local.lower() in _MAILER_LOCALPARTS


def _dsn_message_ids(msg) -> list[str]:
    """Every Message-ID a DSN quotes: embedded headers and the body text."""
    found: list[str] = []
    for part in msg.walk():
        kind = part.get_content_type()
        if kind == "message/rfc822":
            payload = part.get_payload()
            for inner in payload if isinstance(payload, list) else []:
                found.extend(_message_ids(_text(inner, "Message-ID")))
        elif kind.startswith("text/"):
            try:
                found.extend(_message_ids(part.get_content()))
            except Exception:  # an undecodable part is skipped, not fatal
                continue
    return found


def _dsn_status(msg) -> str:
    """The first ``Status: x.y.z`` of a DSN, or ``""``."""
    for part in msg.walk():
        if part.get_content_type() == "message/delivery-status":
            payload = part.get_payload()
            for block in payload if isinstance(payload, list) else []:
                found = _text(block, "Status")
                if re.fullmatch(r"[245]\.\d{1,3}\.\d{1,3}", found):
                    return found
        elif part.get_content_type().startswith("text/"):
            try:
                found = _STATUS_RE.search(part.get_content())
            except Exception:
                continue
            if found:
                return found.group(1)
    return ""


def apply_bounce(conn, request_row, *, hard: bool, source: str) -> None:
    """Record a bounce in the caller's transaction (E6).

    Hard: the request becomes ``bounced``, a ``hard_bounce`` health event is
    written and the contact's counters rise; when the case then has no other
    active email contact it becomes ``needs_address`` with a ``new_address``
    task.  Soft: a ``soft_bounce`` event only.
    """
    now = util.utcnow_iso()
    detail = util.canonical_json({"request_ref": request_row["ref"]})

    if not hard:
        conn.execute(
            "INSERT INTO list_health_events (broker_id, contact_id, kind, "
            "detail_json, source, created_at) VALUES (?, ?, 'soft_bounce', ?, ?, ?)",
            (request_row["broker_id"], request_row["contact_id"], detail, source, now),
        )
        return

    conn.execute(
        "UPDATE requests SET state = 'bounced', state_reason = ?, updated_at = ? "
        "WHERE id = ?",
        (f"hard bounce ({source})", now, request_row["id"]),
    )
    conn.execute(
        "INSERT INTO list_health_events (broker_id, contact_id, kind, "
        "detail_json, source, created_at) VALUES (?, ?, 'hard_bounce', ?, ?, ?)",
        (request_row["broker_id"], request_row["contact_id"], detail, source, now),
    )
    if request_row["contact_id"] is not None:
        conn.execute(
            "UPDATE broker_contacts SET hard_bounces = hard_bounces + 1, "
            "first_hard_bounce_at = COALESCE(first_hard_bounce_at, ?), "
            "updated_at = ? WHERE id = ?",
            (now, now, request_row["contact_id"]),
        )

    other = conn.execute(
        "SELECT 1 FROM broker_contacts WHERE broker_id = ? AND status = 'active' "
        "AND offdomain = 0 AND kind IN ('dpo_email', 'privacy_email') "
        "AND id IS NOT ? LIMIT 1",
        (request_row["broker_id"], request_row["contact_id"]),
    ).fetchone()
    if other is None:
        from . import followup  # lazy: followup imports routine, which imports mailer

        followup._set_case(
            conn, {"id": request_row["case_id"]}, stage="needs_address",
            reason="hard bounce, no other contact")
        if not drafting.case_id_is_open(conn, request_row["case_id"]):
            return  # no task on a closed case (FIX83)
        _open_task(
            conn,
            "new_address",
            case_id=request_row["case_id"],
            broker_id=request_row["broker_id"],
            task_key=request_row["ref"],
            payload={
                "request_ref": request_row["ref"],
                "broker_id": request_row["broker_id"],
            },
            now=now,
        )
    else:
        from . import followup  # lazy, as above
        followup.task_if_stalled_after_bounce(conn, request_row)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _review_task(message_id, note, request, status=None) -> dict:
    payload = {
        "message_id": message_id,
        "note": note,
        "request_id": None if request is None else int(request["id"]),
        "request_ref": None if request is None else str(request["ref"]),
    }
    if status is not None:
        payload["status"] = status
    return payload


def _match(conn, cfg, msg, auth: str, message_id: str) -> Match:
    """Apply the matching rules in order; the first that applies wins."""
    ours = _our_message_ids(conn)
    from_domain = _sender_domain(msg)
    quoted = _message_ids(
        _text(msg, "In-Reply-To") + " " + _text(msg, "References")
    )
    quoted_ours = [(m, ours[m]) for m in quoted if m in ours]
    subject_refs = _REF_RE.findall(_text(msg, "Subject"))
    mail = cfg.get("mail", {})

    # 1. Bounce -----------------------------------------------------------
    if _is_bounce(msg):
        dsn_ours = [(m, ours[m]) for m in _dsn_message_ids(msg) if m in ours]
        request = _request(conn, dsn_ours[0][1]) if dsn_ours else None
        status = _dsn_status(msg)
        if request is not None:
            broker = _broker(conn, request["broker_id"])
            sources = {
                _registrable(str(mail.get("smtp_host", ""))),
                normalise.domain_of_email(str(mail.get("from_address", ""))),
            } | _broker_domains(broker)
            sources.discard("")
            if auth == "pass" and from_domain in sources:
                return Match(
                    "bounce",
                    request,
                    _case(conn, request["case_id"]),
                    broker,
                    classification="bounce",
                    bounce="hard" if status.startswith("5") else "soft",
                )
            return Match(
                "stranger",
                None,
                _case(conn, request["case_id"]),
                broker,
                classification="stranger",
                task=_review_task(message_id, UNAUTH_BOUNCE_NOTE, request, status),
            )
        return Match("stranger", None, None, None, classification="stranger")

    # 2. Self copy --------------------------------------------------------
    if message_id in ours:
        request = _request(conn, ours[message_id])
        if request is not None:
            return Match(
                "self_copy",
                request,
                _case(conn, request["case_id"]),
                _broker(conn, request["broker_id"]),
                classification="self_copy",
            )

    # 3. In-Reply-To / References + broker domain --------------------------
    spoof_request = None
    for _mid, request_id in quoted_ours:
        request = _request(conn, request_id)
        if request is None:
            continue
        broker = _broker(conn, request["broker_id"])
        if from_domain and from_domain in _broker_domains(broker):
            return Match(
                "in_reply_to",
                request,
                _case(conn, request["case_id"]),
                broker,
                needs_review=1 if auth == "fail" else 0,
            )
        spoof_request = spoof_request or request

    # 4. [BR-XXXXXXXX] in the Subject + broker domain ----------------------
    spoof_case = None
    for ref in subject_refs:
        case = conn.execute("SELECT * FROM cases WHERE ref = ?", (ref,)).fetchone()
        if case is None:
            continue
        broker = _broker(conn, case["broker_id"])
        if from_domain and from_domain in _broker_domains(broker):
            return Match(
                "ref_and_domain",
                None,
                case,
                broker,
                needs_review=1 if auth == "fail" else 0,
            )
        spoof_case = spoof_case or case

    # 5. Sender domain belongs to exactly one broker with an open case ------
    if from_domain:
        owners = [
            row
            for row in conn.execute("SELECT * FROM brokers").fetchall()
            if from_domain in _broker_domains(row)
            and conn.execute(
                "SELECT 1 FROM cases WHERE broker_id = ? AND stage NOT LIKE 'closed%' LIMIT 1",
                (row["id"],),
            ).fetchone()
        ]
        if len(owners) == 1:
            cases = conn.execute(
                "SELECT * FROM cases WHERE broker_id = ? AND stage NOT LIKE 'closed%'",
                (owners[0]["id"],),
            ).fetchall()
            if cases:
                return Match(
                    "domain_only",
                    None,
                    cases[0] if len(cases) == 1 else None,
                    owners[0],
                    needs_review=1,
                )

    # 6. Stranger ---------------------------------------------------------
    task = None
    case = None
    if spoof_request is not None:
        case = _case(conn, spoof_request["case_id"])
        task = _review_task(message_id, SPOOF_NOTE, spoof_request)
    elif spoof_case is not None:
        case = spoof_case
        task = _review_task(message_id, SPOOF_NOTE, None)
        task["case_ref"] = str(spoof_case["ref"])
    return Match(
        "stranger",
        None,
        case,
        None if case is None else _broker(conn, case["broker_id"]),
        classification="stranger",
        task=task,
    )


def match(conn, cfg, msg) -> tuple:
    """Return ``(method, request_row|None, case_row|None, broker_row|None)``.

    *method* is one of ``bounce``, ``self_copy``, ``in_reply_to``,
    ``ref_and_domain``, ``domain_only`` or ``stranger``.  Read-only: the
    effects (bounce, review task) are applied by :func:`ingest_raw`.
    """
    auth = auth_result(msg, str(cfg.get("mail", {}).get("trusted_authserv_id", "")))
    found = _match(conn, cfg, msg, auth, _text(msg, "Message-ID"))
    return found.method, found.request, found.case, found.broker


# ---------------------------------------------------------------------------
# One message
# ---------------------------------------------------------------------------


def _insert_message(conn, *, message_id, raw, fields) -> int:
    now = util.utcnow_iso()
    row = {
        "in_reply_to": None,
        "references_hdr": None,
        "subject_line": None,
        "from_addr": None,
        "to_addr": None,
        "date_hdr": None,
        "request_id": None,
        "case_id": None,
        "broker_id": None,
        "auth_result": "unknown",
        "match_method": "none",
        "classification": None,
        "needs_review": 0,
    }
    row.update(fields)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    cursor = conn.execute(
        f"INSERT INTO messages (direction, dry_run, message_id_hdr, received_at, "
        f"size_bytes, created_at, {columns}) "
        f"VALUES ('in', 0, ?, ?, ?, ?, {marks})",
        (message_id, now, len(raw), now, *row.values()),
    )
    return int(cursor.lastrowid)


def _store_receipt(conn, raw, message_pk, meta) -> int:
    seq = receipts.store(
        conn,
        "inbound_eml",
        raw,
        meta,
        ref_table="messages",
        ref_id=message_pk,
        ext="eml",
    )
    conn.execute(
        "UPDATE messages SET eml_receipt_seq = ? WHERE id = ?", (seq, message_pk)
    )
    return seq


def ingest_raw(conn, cfg, raw: bytes, origin: str) -> int | None:
    """Store one raw message as evidence and link it; return its row id.

    ``None`` means it was already stored (same Message-ID) or, for the IMAP
    ``Sent`` folder, that it is not one of our own letters.  Nothing here
    interprets the body.
    """
    raw = bytes(raw)

    if len(raw) > MAX_MESSAGE_BYTES:
        message_id = "<sha256:" + util.sha256_hex(raw) + ">"
        if _already_stored(conn, message_id) or origin == "imap-sent":
            return None
        with db.transaction(conn):
            pk = _insert_message(
                conn,
                message_id=message_id,
                raw=raw,
                fields={"classification": "oversize", "needs_review": 1},
            )
            _store_receipt(
                conn, raw, pk, {"message_id": message_id, "origin": origin, "oversize": True}
            )
        logger.warning("oversize inbound message stored (%s bytes)", len(raw))
        return pk

    msg = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = _text(msg, "Message-ID") or "<sha256:" + util.sha256_hex(raw) + ">"
    if _already_stored(conn, message_id):
        return None
    if origin == "imap-sent" and message_id not in _our_message_ids(conn):
        return None  # the Sent folder is read for our own letters only

    auth = auth_result(msg, str(cfg.get("mail", {}).get("trusted_authserv_id", "")))

    with db.transaction(conn):
        found = _match(conn, cfg, msg, auth, message_id)
        request, case, broker = found.request, found.case, found.broker
        # A stranger is never linked to a case: the case and broker it names
        # only tell the review task where to show up.
        linked = found.method != "stranger"
        pk = _insert_message(
            conn,
            message_id=message_id,
            raw=raw,
            fields={
                "in_reply_to": _text(msg, "In-Reply-To") or None,
                "references_hdr": _text(msg, "References") or None,
                "subject_line": _text(msg, "Subject") or None,
                "from_addr": _sender_address(msg) or None,
                "to_addr": _text(msg, "To") or None,
                "date_hdr": _text(msg, "Date") or None,
                "request_id": int(request["id"]) if linked and request else None,
                "case_id": int(case["id"]) if linked and case else None,
                "broker_id": str(broker["id"]) if linked and broker else None,
                "auth_result": "self" if found.method == "self_copy" else auth,
                "match_method": "none" if found.method == "stranger" else found.method,
                "classification": found.classification,
                "needs_review": found.needs_review,
            },
        )
        _store_receipt(
            conn, raw, pk, {"message_id": message_id, "origin": origin}
        )

        if found.method == "self_copy":
            receipts.store(
                conn,
                "self_copy",
                raw,
                {"message_id": message_id, "request_ref": str(request["ref"])},
                ref_table="requests",
                ref_id=int(request["id"]),
                ext="eml",
            )
        if found.bounce is not None:
            apply_bounce(conn, request, hard=found.bounce == "hard", source="dsn")
        if found.task is not None:
            _open_task(
                conn,
                "review_reply",
                case_id=None if case is None else int(case["id"]),
                broker_id=None if broker is None else str(broker["id"]),
                task_key=message_id,
                payload=found.task,
                now=util.utcnow_iso(),
            )
    return pk


def _already_stored(conn, message_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM messages WHERE direction = 'in' AND message_id_hdr = ?",
            (message_id,),
        ).fetchone()
        is not None
    )


# ---------------------------------------------------------------------------
# IMAP (read-only)
# ---------------------------------------------------------------------------


def _imap_date(day: _dt.date) -> str:
    """``01-Dec-2026``: the IMAP date format, independent of the locale."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _meta_int(conn, key: str) -> int:
    try:
        return int(db.meta_get(conn, key, "0") or 0)
    except ValueError:
        return 0


def _since(conn) -> str:
    last = None
    if conn is not None:
        try:
            last = _dt.date.fromisoformat(str(db.meta_get(conn, "imap_last_run", "")))
        except ValueError:
            last = None
    return _imap_date((last or util.today_local()) - _dt.timedelta(days=IMAP_LOOKBACK_DAYS))


def _uidvalidity(client) -> str:
    try:
        _code, data = client.response("UIDVALIDITY")
    except Exception:
        return ""
    value = data[0] if data else None
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    return str(value or "").strip()


def _fetch_folder(client, folder, prefix, origin, conn, since) -> list[FetchedMessage]:
    typ, _data = client.select(folder, readonly=True)
    if typ != "OK":
        raise ImapError(f"cannot select IMAP folder {folder!r}")

    last = 0
    if conn is not None:
        validity = _uidvalidity(client)
        stored = db.meta_get(conn, prefix + "uidvalidity")
        if stored is not None and stored != validity:
            with db.transaction(conn):
                db.meta_set(conn, prefix + "last_uid", "0")
                db.meta_set(conn, prefix + "uidvalidity", validity)
        elif stored is None:
            db.meta_set(conn, prefix + "uidvalidity", validity)
        last = _meta_int(conn, prefix + "last_uid")

    typ, data = client.uid("SEARCH", None, "SINCE", since)
    if typ != "OK":
        raise ImapError("IMAP search failed")
    listing = data[0] if data else b""
    if isinstance(listing, bytes):
        listing = listing.decode("ascii", "replace")
    uids = sorted({int(u) for u in str(listing or "").split() if u.isdigit()})

    fetched: list[FetchedMessage] = []
    for uid in uids:
        if uid <= last:
            continue
        typ, data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK":
            raise ImapError(f"IMAP fetch of UID {uid} failed")
        raw = next(
            (
                item[1]
                for item in data or []
                if isinstance(item, tuple) and isinstance(item[1], bytes)
            ),
            None,
        )
        if raw is not None:
            fetched.append(FetchedMessage(origin, prefix, uid, raw))
    return fetched


def _record_auth_failure(conn, cfg) -> None:
    """Count one refused IMAP login; at the safety limit create ``KILL``."""
    failures = _meta_int(conn, "imap_auth_failures") + 1
    db.meta_set(conn, "imap_auth_failures", str(failures))
    try:
        limit = int(safety_rules.load_safety().get("stop_after_auth_failures", 3) or 3)
    except SafetyRefusal:
        limit = 3
    if limit > 0 and failures >= limit:
        mailer._create_kill(f"imap auth failed {failures} times")


def fetch_imap(cfg, factory=imaplib.IMAP4_SSL, *, conn=None) -> list[FetchedMessage]:
    """Read new messages from IMAP, strictly read-only.

    Opens ``imap_host`` (plain ``IMAP4`` only to ``127.0.0.1`` in test mode),
    logs in, selects the folder with ``readonly=True``, searches ``SINCE`` 14
    days before the last run and fetches each UID above ``meta.imap_last_uid``
    with ``BODY.PEEK[]``.  A changed ``UIDVALIDITY`` resets that cursor.
    ``imap_sent_folder``, when set, is read the same way for ``self_copy``
    evidence.  *conn* carries the cursors and the login-failure counter; the
    caller advances the cursor after each message is stored.
    """
    mail = cfg.get("mail", {})
    host = str(mail.get("imap_host", ""))
    port = int(mail.get("imap_port", 993) or 993)
    password = os.environ.get("BR_IMAP_PASSWORD") or os.environ.get("BR_SMTP_PASSWORD")
    if not password:
        raise ImapError("no IMAP password in this environment")

    try:
        if factory is _REAL_SSL_CLIENT and host == "127.0.0.1" and util.test_mode():
            client = imaplib.IMAP4(host, port, timeout=SOCKET_TIMEOUT)
        else:
            client = factory(
                host,
                port,
                ssl_context=ssl.create_default_context(),
                timeout=SOCKET_TIMEOUT,
            )
    except (OSError, imaplib.IMAP4.error) as exc:
        raise ImapError(f"cannot connect to the IMAP server: {util.redact(str(exc))}") from None

    try:
        try:
            client.login(str(mail.get("imap_user", "")), password)
        except imaplib.IMAP4.error as exc:
            if conn is not None:
                _record_auth_failure(conn, cfg)
            raise ImapError(f"IMAP login refused: {util.redact(str(exc))}") from None
        if conn is not None:
            db.meta_set(conn, "imap_auth_failures", "0")

        since = _since(conn)
        fetched = _fetch_folder(
            client, str(mail.get("imap_folder", "INBOX") or "INBOX"),
            "imap_", "imap", conn, since,
        )
        sent = str(mail.get("imap_sent_folder", "") or "")
        if sent:
            fetched += _fetch_folder(client, sent, "imap_sent_", "imap-sent", conn, since)
        return fetched
    except (OSError, imaplib.IMAP4.error) as exc:
        # R43 (F4): after the login the error of a refused SELECT, SEARCH or FETCH quotes the server's reply, and the run
        # report (which an agent reads) gets this message: our own words and the class of the error there, the redacted
        # detail in the log only.  The connect and login messages above are left as they are (a listed design question).
        logger.error("IMAP error while reading the mailbox: %s", util.redact(str(exc)))
        raise ImapError(f"IMAP error: {type(exc).__name__} while reading the mailbox (see the log)") from None
    finally:
        try:
            client.logout()
        except Exception:  # the connection may already be gone
            pass


# ---------------------------------------------------------------------------
# Sources and the routine step
# ---------------------------------------------------------------------------


def _tally(conn, result: dict, pk) -> None:
    if pk is None:
        result["duplicates"] += 1
        return
    row = conn.execute(
        "SELECT classification, match_method, needs_review FROM messages WHERE id = ?",
        (pk,),
    ).fetchone()
    result["new"] += 1
    key = row["classification"] or row["match_method"]
    result["by_kind"][key] = result["by_kind"].get(key, 0) + 1
    result["needs_review"] += int(row["needs_review"])


def _done_name(folder: Path, name: str, raw: bytes) -> Path:
    target = folder / name
    if target.exists():
        target = folder / f"{Path(name).stem}-{util.sha256_hex(raw)[:8]}.eml"
    return target


def _failure(exc) -> str:
    """R42: why one message could not be stored, for the run report (which an agent reads).  The message is broker
    mail, and an error raised while parsing it may quote its headers or bytes, so only our own messages (a ``BrError``)
    keep their text; any other error is named by its class.  The log line keeps the full text for the person."""
    if isinstance(exc, BrError):
        return util.redact(exc.msg)
    return f"{type(exc).__name__} while storing the message (see the log)"


def _ingest_maildrop(conn, cfg, result: dict) -> None:
    drop = paths.home() / "inbox-drop"
    done = drop / "done"
    for path in sorted(drop.glob("*.eml")):
        try:
            raw = path.read_bytes()
            _tally(conn, result, ingest_raw(conn, cfg, raw, "maildrop"))
            paths.assert_writable(done)
            done.mkdir(parents=True, exist_ok=True)
            os.replace(path, _done_name(done, path.name, raw))
        except Exception as exc:  # one bad file never hides the others
            text = util.redact(str(exc))
            logger.error("maildrop file %s failed: %s", path.name, text)
            result["errors"].append(f"{path.name}: {_failure(exc)}")  # R42: the log keeps the text, the report does not
        else:
            result["files"] += 1


def _ingest_imap(conn, cfg, factory, result: dict) -> None:
    try:
        items = fetch_imap(cfg, factory, conn=conn)
    except ImapError as exc:
        result["errors"].append(str(exc))
        return
    except Exception as exc:  # a client bug is recorded, never retried blindly
        # R43 (F4): the text may quote the server; the log keeps it, the report names the class only
        logger.error("IMAP read failed: %s", util.redact(str(exc)))
        result["errors"].append(f"IMAP error: {type(exc).__name__} while reading the mailbox (see the log)")
        return

    stopped: set[str] = set()
    for item in items:
        if item.prefix in stopped:
            continue
        try:
            _tally(conn, result, ingest_raw(conn, cfg, item.raw, item.origin))
        except Exception as exc:
            # Do not move the cursor past a message that was not stored.
            text = util.redact(str(exc))
            logger.error("IMAP UID %s failed: %s", item.uid, text)
            result["errors"].append(f"UID {item.uid}: {_failure(exc)}")  # R42: the log keeps the text, the report does not
            stopped.add(item.prefix)
            continue
        key = item.prefix + "last_uid"
        db.meta_set(conn, key, str(max(_meta_int(conn, key), item.uid)))
    if not stopped:
        db.meta_set(conn, "imap_last_run", util.today_local().isoformat())


def ingest(conn, cfg, *, source, imap_factory=None) -> dict:
    """Ingest every new message from *source* (``maildrop`` or ``imap``).

    ``maildrop`` reads each ``$BR_HOME/inbox-drop/*.eml`` in name order and
    moves it to ``inbox-drop/done/`` afterwards.  A failure is recorded in the
    result's ``error`` key, which makes the routine skip sending (M9).
    """
    result = {
        "source": source,
        "files": 0,
        "new": 0,
        "duplicates": 0,
        "needs_review": 0,
        "by_kind": {},
        "errors": [],
    }
    if source == "maildrop":
        _ingest_maildrop(conn, cfg, result)
    elif source == "imap":
        _ingest_imap(conn, cfg, imap_factory or imaplib.IMAP4_SSL, result)
    else:
        raise ValueError(f"unknown inbound source {source!r}")

    if result["errors"]:
        result["error"] = "; ".join(result["errors"])
    return result


def _dry_counts(ctx, result: dict) -> None:
    """A dry run reads the mail in its throwaway copy: say what a real run would do (FIX46)."""
    if getattr(ctx, "send", True):
        return
    rejected = len(result["errors"])
    result["would_ingest"] = int(result["files"])
    result["would_reject"] = rejected
    result["dry_note"] = (
        f"{result['files']} reply file(s) would be ingested, {rejected} would be "
        "rejected; the files stay in inbox-drop for the real run")


def step(ctx) -> dict:
    """The routine's ``ingest`` step (PLAN.md WP10 and §2.4).

    The maildrop is always read.  ``imap`` is read only when the run may use
    the network and a password is in the environment; otherwise the step
    records why it did not.
    """
    source = str(ctx.cfg.get("routine", {}).get("inbound", "maildrop"))
    skipped = None
    if source == "imap":
        if not ctx.network:
            skipped = "network not allowed in this run"
        elif not (os.environ.get("BR_IMAP_PASSWORD") or os.environ.get("BR_SMTP_PASSWORD")):
            skipped = "no IMAP password in this environment"

    if source == "imap" and skipped is None:
        result = ingest(ctx.conn, ctx.cfg, source="imap")
        drop = ingest(ctx.conn, ctx.cfg, source="maildrop")
        for key in ("files", "new", "duplicates", "needs_review"):
            result[key] += drop[key]
        for kind, count in drop["by_kind"].items():
            result["by_kind"][kind] = result["by_kind"].get(kind, 0) + count
        if drop["errors"]:
            result["errors"] += drop["errors"]
            result["error"] = "; ".join(result["errors"])
        _dry_counts(ctx, result)
        return result

    result = ingest(ctx.conn, ctx.cfg, source="maildrop")
    result["source"] = source
    if skipped is not None:
        result["skipped"] = skipped
    _dry_counts(ctx, result)
    return result


__all__ = [
    "ImapError",
    "MAX_MESSAGE_BYTES",
    "apply_bounce",
    "auth_result",
    "fetch_imap",
    "ingest",
    "ingest_raw",
    "match",
    "step",
]
