"""Sending drafted letters: outbox or SMTP, caps and the action journal (WP08b).

This module is the only place that talks to an SMTP server.  It is built around
four ideas the plan fixes:

* **A dry run writes files, never mail.**  :class:`OutboxTransport` writes
  ``outbox/<ref>-<body_sha256[:12]>.eml`` through :func:`util.atomic_write`; a
  dry run stores no ``actions`` row, leaves the request ``drafted`` and creates
  no deadline, so a later ``--send`` run sends the very same requests.
* **Every real send passes :func:`send_gate`** *inside* :func:`send_drafted`:
  no ``BR_AGENT``, test mode only with a local transport, the run lock, the
  password from the environment, the ``@example.org`` rule and an approved
  language sample.  No other code path calls a transport's ``send``.
* **Claim before transmit.**  The request is claimed with a conditional
  ``UPDATE`` that must change exactly one row, the ``actions`` row and the
  ``outbound_eml`` receipt are written in the same ``BEGIN IMMEDIATE``
  transaction, and only then is the message transmitted.  Whatever happens,
  the evidence exists and a crash can be recovered by
  :func:`recover_interrupted` without replaying anything.
* **Caps count attempts, not successes** (M8): the ``out`` message row is
  inserted before transmitting, so a rejected, tempfailed or unknown message
  counts exactly like a sent one.  Only an ``auth_failed`` row (login refused,
  nothing reached a broker) is left out.

``smtplib``, ``socket`` and ``ssl`` are imported here and nowhere else under
``brokerrights/`` (PLAN.md section 6.0 rule 7).
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import logging
import os
import smtplib
import socket
import ssl
from pathlib import Path
from typing import NamedTuple

from . import (
    brokers,
    clock,
    consent,
    db,
    drafting,
    paths,
    receipts,
    safety as safety_rules,
    scheduler,
    util,
)
from .errors import NotReady, SafetyRefusal, UsageError

logger = logging.getLogger(__name__)

#: Order in which candidates leave (PLAN.md WP08, step "candidate selection").
KIND_ORDER = (
    "id_wall_reply",
    "reminder",
    "readdress",
    "erasure_objection",
    "access",
)

#: Kinds that open a statutory deadline and (for some) move the case stage.
STATUTORY_KINDS = frozenset(
    {"access", "erasure_objection", "objection_dm", "withdraw_consent", "readdress"}
)
ERASURE_KINDS = frozenset({"erasure_objection", "objection_dm", "withdraw_consent"})

#: Kinds whose sent message opens a statutory deadline (basis L03;E02;E03;E04).
DEADLINE_BASIS = "L03;E02;E03;E04"

#: A tempfailed request is retried only while it has fewer attempts than this.
MAX_TEMPFAIL_ATTEMPTS = 3

#: Seconds to wait for a socket before the transport gives up.
SOCKET_TIMEOUT = 30

#: A marker raised inside the claim transaction when the conditional update
#: changed no row; the transaction is rolled back and the request is skipped.
class _SkipClaim(Exception):
    """Internal marker: this request lost the claim."""


class SendResult(NamedTuple):
    """The outcome of one transport call.

    ``status`` is one of ``sent``, ``rejected``, ``tempfail``, ``unknown`` or
    ``auth_failed``.  ``transcript`` carries the SMTP conversation recorded by
    :class:`SmtpTransport` (never a password or an AUTH line).
    """

    status: str
    code: int
    text: str
    transcript: dict


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _safety_values(safety_value) -> dict:
    """Return the safety values from a dict, a module, or ``None``."""
    if safety_value is None:
        return safety_rules.load_safety()
    if isinstance(safety_value, dict):
        return safety_value
    loader = getattr(safety_value, "load_safety", None)
    if callable(loader):
        return loader()
    return dict(safety_value)


def _request_row(conn, request_id):
    return conn.execute(
        "SELECT * FROM requests WHERE id = ?", (request_id,)
    ).fetchone()


def _subject_label(conn, subject_id) -> str:
    row = conn.execute(
        "SELECT label FROM subjects WHERE id = ?", (subject_id,)
    ).fetchone()
    return str(row["label"]) if row is not None else str(subject_id)


def _local_date(value) -> _dt.date | None:
    """Turn a stored UTC ISO timestamp into its local calendar date.

    A plain ``YYYY-MM-DD`` value is already a local date: it is never converted (FIX100).
    """
    if not value:
        return None
    text = str(value).strip()
    if len(text) == 10:
        try:
            return _dt.date.fromisoformat(text)
        except ValueError:
            return None
    try:
        when = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.astimezone(clock.LOCAL_TZ).date()


def _open_task(conn, kind, *, case_id, broker_id, task_key, payload, now) -> None:
    """Insert one open human task, ignoring a duplicate open one (WP08, WP13)."""
    conn.execute(
        "INSERT OR IGNORE INTO human_tasks "
        "(kind, case_id, broker_id, task_key, payload_json, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (kind, case_id, broker_id, task_key, util.canonical_json(payload), now),
    )


def _create_kill(reason: str) -> None:
    """Write the ``KILL`` file with *reason* (always through ``atomic_write``)."""
    util.atomic_write(
        paths.home() / paths.KILL_NAME, f"{reason}\n".encode("utf-8")
    )
    logger.warning("KILL created: %s", util.redact(reason))


# ---------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------


def caps_state(conn, today, *, dry) -> dict:
    """Count today's attempts and the per-broker attempts of the last 7 days.

    ``dry`` selects the ``messages.dry_run`` flag.  For a real send every ``out``
    row is a *transmit attempt* (M8), whatever its SMTP outcome; only rows whose
    ``smtp_response`` starts with ``auth_failed`` are ignored.  ``received_at``
    is stored in UTC and converted to local time before the date comparison.
    """
    rows = conn.execute(
        "SELECT m.broker_id, m.received_at, m.smtp_response, r.kind "
        "FROM messages m LEFT JOIN requests r ON r.id = m.request_id "
        "WHERE m.direction = 'out' AND m.dry_run = ?",
        (1 if dry else 0,),
    ).fetchall()

    window_start = today - _dt.timedelta(days=6)
    new_today = 0
    msgs_today = 0
    per_broker: dict[str, int] = {}

    for row in rows:
        response = str(row["smtp_response"] or "")
        if response.startswith(("auth_failed", "refused")):
            continue
        day = _local_date(row["received_at"])
        if day is None:
            continue
        if day == today:
            msgs_today += 1
            if row["kind"] == "access":
                new_today += 1
        if window_start <= day <= today and row["broker_id"]:
            broker_id = str(row["broker_id"])
            per_broker[broker_id] = per_broker.get(broker_id, 0) + 1

    return {
        "new_today": new_today,
        "msgs_today": msgs_today,
        "per_broker": per_broker,
    }


# ---------------------------------------------------------------------------
# The send gate
# ---------------------------------------------------------------------------


def password_from_env() -> str:
    """Return ``BR_SMTP_PASSWORD`` or raise ``NotReady`` (env only, D24)."""
    value = os.environ.get("BR_SMTP_PASSWORD")
    if not value:
        raise NotReady("BR_SMTP_PASSWORD not set")
    return value


def _local_transport_allowed(cfg) -> bool:
    """True when the mail settings point at a local, plaintext test server."""
    mail = cfg.get("mail", {}) if isinstance(cfg, dict) else {}
    return (
        str(mail.get("smtp_security", "")) == "plain-localhost"
        and str(mail.get("smtp_host", "")) == "127.0.0.1"
    )


def send_gate(conn, cfg, safety) -> None:
    """Run every check a real send needs, in the plan's order (B1, B2, B3, B6).

    The first failing check raises.  Called by :func:`send_drafted` before
    anything else and by ``routine.preflight`` (WP09).
    """
    proof = scheduler.send_proof()
    scheduler.note_send_result(conn, proof)
    if proof == "none":
        raise NotReady(scheduler.SEND_REFUSED_MESSAGE)

    if util.test_mode() and not _local_transport_allowed(cfg):
        raise SafetyRefusal("test mode with a real transport")

    if not util.lock_held_by_me():
        raise NotReady("sending needs the run lock")

    password_from_env()

    mail = cfg.get("mail", {}) if isinstance(cfg, dict) else {}
    example_ok = (
        _local_transport_allowed(cfg)
        and str(mail.get("smtp_host", "")) == "127.0.0.1"
        and util.test_mode()
    )
    for key in ("from_address", "smtp_user"):
        value = str(mail.get(key, "") or "")
        if value.lower().endswith("@example.org") and not example_ok:
            raise SafetyRefusal(
                f"config.toml mail.{key} still ends in @example.org"
            )

    if not drafting.approved_langs(conn):
        raise NotReady("run 'samples' then 'samples approve --lang en'")


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


class OutboxTransport:
    """A dry-run transport that writes the exact bytes to ``outbox/``."""

    kind = "outbox"

    def __init__(self, directory) -> None:
        self.directory = Path(directory)

    def send(self, message: dict) -> SendResult:
        """Write ``<ref>-<body_sha256[:12]>.eml`` and report ``sent``/250."""
        name = f"{message['ref']}-{message['body_sha256'][:12]}.eml"
        util.atomic_write(self.directory / name, message["eml"])
        transcript = {
            "dry_run": True,
            "file": name,
            "local_time": util.now_local().isoformat(timespec="seconds"),
            "utc_time": util.utcnow_iso(),
        }
        return SendResult("sent", 250, "dry-run", transcript)

    def close(self) -> None:  # pragma: no cover - nothing to close
        return None


#: R41: the name given to both ``smtplib`` constructors.  Without a name there, ``smtplib.SMTP.__init__`` asks the
#: system for this computer's network name (``socket.getfqdn``), the call the stuck workers of the v0.4.0 macOS CI
#: jobs sat in.  The constructor connects and reads the server's 220 reply but sends no EHLO.  R41b: before the
#: first ``ehlo()``, ``_connect`` replaces the name with the address of the connection's own end
#: (:func:`_greeting_name`), because a mail provider was reported to refuse the greeting ``[127.0.0.1]``.  This
#: constant is greeted with only when that address cannot be read (the last resort).
SMTP_LOCAL_HOSTNAME = "[127.0.0.1]"


def _address_literal(address) -> str | None:
    """R41b: the RFC 5321 address literal of *address* (a numeric address as ``getsockname()`` gives it), or None.

    ``[a.b.c.d]`` for IPv4; ``[IPv6:...]`` for IPv6, without a ``%scope`` part; an IPv4-mapped IPv6 address
    (``::ffff:a.b.c.d``) is written as plain IPv4.  Anything that is not a numeric address gives None.  Text
    work only: no name lookup of any kind.
    """
    if not isinstance(address, str):
        return None
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        return f"[{ip}]"
    return f"[IPv6:{ip.compressed}]"


def _greeting_name(client) -> str:
    """R41b: the name for EHLO/HELO on *client*'s connection: its own address as a literal.

    The address is read from the connected socket (``client.sock.getsockname()``), as a mail client with no
    name of its own is asked to do (RFC 5321 section 4.1.4).  If it cannot be read, or is not a numeric
    address, :data:`SMTP_LOCAL_HOSTNAME` is the last resort.
    """
    try:
        address = client.sock.getsockname()[0]
    except (AttributeError, OSError, TypeError, IndexError, KeyError):
        address = None
    return _address_literal(address) or SMTP_LOCAL_HOSTNAME


class SmtpTransport:
    """One SMTP connection per run, using low-level ``mail``/``rcpt``/``data``.

    The low-level calls are used so every reply code and text lands in the
    transcript.  ``plain-localhost`` is accepted only for ``127.0.0.1`` or
    ``localhost`` and skips login; ``starttls`` refuses the run when the upgrade
    fails.  The password is never recorded.
    """

    kind = "smtp"

    def __init__(self, cfg, password) -> None:
        mail = cfg.get("mail", {}) if isinstance(cfg, dict) else {}
        self.host = str(mail.get("smtp_host", ""))
        self.port = int(mail.get("smtp_port", 0) or 0)
        self.security = str(mail.get("smtp_security", ""))
        self.user = str(mail.get("smtp_user", "") or "")
        self.password = password
        self.tls_version = ""
        self._client = None
        if self.security == "plain-localhost" and self.host not in (
            "127.0.0.1",
            "localhost",
        ):
            raise SafetyRefusal(
                "plain-localhost mail may only go to 127.0.0.1 or localhost"
            )

    # -- connection --------------------------------------------------------
    def _connect(self):
        if self.security not in ("ssl", "starttls", "plain-localhost"):
            raise SafetyRefusal("unknown smtp_security")
        if self.security == "ssl":
            context = ssl.create_default_context()
            client = smtplib.SMTP_SSL(
                self.host, self.port, local_hostname=SMTP_LOCAL_HOSTNAME,
                context=context, timeout=SOCKET_TIMEOUT
            )
        else:
            client = smtplib.SMTP(self.host, self.port, local_hostname=SMTP_LOCAL_HOSTNAME,
                                  timeout=SOCKET_TIMEOUT)

        # R41b: both ehlo() calls below take no argument, so smtplib greets with client.local_hostname
        client.local_hostname = _greeting_name(client)
        client.ehlo()
        if self.security == "starttls":
            context = ssl.create_default_context()
            try:
                client.starttls(context=context)
            except (smtplib.SMTPException, OSError) as exc:
                try:
                    client.close()
                except OSError:
                    pass
                raise SafetyRefusal(
                    f"STARTTLS failed: {util.redact(str(exc))}"
                ) from None
            client.ehlo()

        if self.security != "plain-localhost":
            client.login(self.user, self.password)

        try:
            self.tls_version = client.sock.version() or ""
        except (AttributeError, OSError):
            self.tls_version = ""
        return client

    def _instance(self):
        if self._client is None:
            self._client = self._connect()
        return self._client

    def _discard(self) -> None:
        client, self._client = self._client, None
        self.tls_version = ""
        if client is not None:
            try:
                client.close()
            except (OSError, smtplib.SMTPException):
                pass

    def _reset(self, client) -> None:
        """End a refused transaction so the next MAIL FROM is not nested."""
        try:
            client.rset()
        except (OSError, smtplib.SMTPException):
            self._discard()

    # -- one message -------------------------------------------------------
    def send(self, message: dict) -> SendResult:
        transcript = {
            "host": self.host,
            "port": self.port,
            "tls_version": "",
            "mail_from_reply": [],
            "rcpt_replies": [],
            "data_reply": [],
            "local_time": util.now_local().isoformat(timespec="seconds"),
            "utc_time": util.utcnow_iso(),
        }

        try:
            client = self._instance()
        except smtplib.SMTPAuthenticationError as exc:
            self._discard()
            code = int(getattr(exc, "smtp_code", 535) or 535)
            text = _text(getattr(exc, "smtp_error", "") or exc)
            return SendResult("auth_failed", code, text, transcript)
        except SafetyRefusal:
            raise
        except (OSError, smtplib.SMTPException) as exc:
            self._discard()
            return SendResult(
                "tempfail", 0, util.redact(str(exc)), transcript
            )

        transcript["tls_version"] = self.tls_version

        try:
            code, raw = client.mail(message["from_addr"])
        except (OSError, smtplib.SMTPException) as exc:
            self._discard()
            return SendResult("tempfail", 0, util.redact(str(exc)), transcript)

        code = int(code)
        text = _text(raw)
        transcript["mail_from_reply"] = [code, text]
        if code != 250:
            self._reset(client)
            return _classify(code, text, transcript)

        try:
            code, raw = client.rcpt(message["to_addr"])
        except (OSError, smtplib.SMTPException) as exc:
            self._discard()
            return SendResult("tempfail", 0, util.redact(str(exc)), transcript)

        code = int(code)
        text = _text(raw)
        transcript["rcpt_replies"].append([code, text])
        if code not in (250, 251):
            self._reset(client)
            return _classify(code, text, transcript)

        # After ``data()`` has been called the message may have reached the
        # broker: a lost reply is ``unknown`` and is never retried.
        try:
            code, raw = client.data(message["eml"])
        except smtplib.SMTPResponseException as exc:
            # The server answered the DATA command itself with a 4xx/5xx
            # (not 354): nothing was transmitted.
            code = int(exc.smtp_code)
            text = _text(exc.smtp_error)
            transcript["data_reply"] = [code, text]
            self._reset(client)
            return _classify(code, text, transcript)
        except (
            socket.timeout,
            smtplib.SMTPServerDisconnected,
            ConnectionError,
            OSError,
        ) as exc:
            self._discard()
            transcript["data_reply"] = [0, util.redact(str(exc))]
            return SendResult(
                "unknown", 0, "connection lost after DATA", transcript
            )

        code = int(code)
        text = _text(raw)
        transcript["data_reply"] = [code, text]
        if code == 250:
            return SendResult("sent", code, text, transcript)
        return _classify(code, text, transcript)

    def close(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            client.quit()
        except (OSError, smtplib.SMTPException):
            try:
                client.close()
            except (OSError, smtplib.SMTPException):
                pass


def _text(raw) -> str:
    """Turn an SMTP reply body (bytes or str) into one printable line."""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace").strip()
    return str(raw).strip()


def _classify(code: int, text: str, transcript: dict) -> SendResult:
    """Map a non-250 reply to ``rejected`` (5xx) or ``tempfail`` (anything else)."""
    if code >= 500:
        return SendResult("rejected", code, text, transcript)
    return SendResult("tempfail", code, text, transcript)


def _make_transport(cfg, password, *, dry):
    """Return the transport for this run (module attribute; tests patch it)."""
    if dry:
        return OutboxTransport(paths.home() / "outbox")
    return SmtpTransport(cfg, password)


# ---------------------------------------------------------------------------
# Candidate selection
# ---------------------------------------------------------------------------

_ORDER_INDEX = {kind: index for index, kind in enumerate(KIND_ORDER)}


def _select_sendable(conn) -> list:
    """Return the requests this run may send, in the plan's order (patchable)."""
    # Letters of a paused case stay stored and are held until it resumes;
    # nothing is ever sent on a closed case.
    rows = conn.execute(
        "SELECT * FROM requests WHERE (state = 'drafted' "
        "OR (state = 'failed' AND attempts < ? "
        "AND state_reason LIKE 'tempfail%')) "
        f"AND case_id IN ({drafting.open_case_ids_sql(and_not_paused=True)})",
        (MAX_TEMPFAIL_ATTEMPTS,),
    ).fetchall()
    return sorted(
        rows,
        key=lambda row: (_ORDER_INDEX.get(row["kind"], len(KIND_ORDER)), row["id"]),
    )


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------


def recover_interrupted(conn) -> int:
    """Turn claims and ``sending`` rows left by a crash into ``unknown``.

    Never sends anything.  Returns the number of affected requests.  The
    ``out`` row of each claim keeps ``smtp_response='claimed'`` because its
    ``outbound_eml`` receipt is the only evidence that exists.
    """
    now = util.utcnow_iso()
    affected: dict[int, dict] = {}

    with db.transaction(conn):
        claimed = conn.execute(
            "SELECT action_key, request_id, created_at FROM actions "
            "WHERE state = 'claimed'"
        ).fetchall()
        sending = conn.execute(
            "SELECT id FROM requests WHERE state = 'sending'"
        ).fetchall()

        for action in claimed:
            request_id = int(action["request_id"])
            entry = affected.setdefault(
                request_id, {"actions": [], "claim_time": None}
            )
            entry["actions"].append(action["action_key"])
            if entry["claim_time"] is None:
                entry["claim_time"] = action["created_at"]

        for row in sending:
            affected.setdefault(int(row["id"]), {"actions": [], "claim_time": None})

        for request_id, entry in affected.items():
            request = _request_row(conn, request_id)
            if request is None:
                continue
            for action_key in entry["actions"]:
                conn.execute(
                    "UPDATE actions SET state = 'unknown', note = ?, "
                    "updated_at = ? WHERE action_key = ?",
                    ("interrupted run", now, action_key),
                )
            conn.execute(
                "UPDATE requests SET state = 'send_unknown', "
                "state_reason = 'interrupted run', updated_at = ? "
                "WHERE id = ? AND state IN ('sending', 'failed', 'drafted')",
                (now, request_id),
            )
            claim_time = entry["claim_time"] or request["updated_at"]
            _open_task(
                conn,
                "unknown_outcome",
                case_id=request["case_id"],
                broker_id=request["broker_id"],
                task_key=request["ref"],
                payload={
                    "request_ref": request["ref"],
                    "claim_time": claim_time,
                    "reason": "interrupted run",
                },
                now=now,
            )

    if affected:
        logger.warning("%s interrupted send(s) recovered", len(affected))
    return len(affected)


# ---------------------------------------------------------------------------
# Step 2a: the recipient re-check (E1)
# ---------------------------------------------------------------------------


def _cancel_request(conn, request, reason: str, now: str) -> None:
    conn.execute(
        "UPDATE requests SET state = 'cancelled', state_reason = ?, "
        "updated_at = ? WHERE id = ?",
        (reason, now, request["id"]),
    )


_RELEASED_CHANGED = "released draft changed"


def _released_draft_change(conn, request):
    """For a released erasure draft: ``(task, why)`` when the letter is no longer the one read.

    The person released a draft whose recipient, body, subject and language were pinned in the
    task. A later recipient, template or language change must not be sent under that approval (the date and the
    Message-ID may differ). Any other request returns ``None``.
    """
    if request["kind"] != "erasure_objection" or not request["parent_ref"]:
        return None
    for task in conn.execute(
            "SELECT * FROM human_tasks WHERE case_id = ? AND kind = 'erasure_draft' "
            "AND status = 'done' ORDER BY id DESC", (request["case_id"],)).fetchall():
        try:
            decision = json.loads(task["decision_json"] or "{}")
            payload = json.loads(task["payload_json"] or "{}")
        except ValueError:
            continue
        if decision.get("decision") == "release_erasure" and \
                payload.get("request_ref") == request["parent_ref"]:
            break
    else:
        return None
    released_to = payload.get("to")
    if released_to:
        row = conn.execute("SELECT value FROM broker_contacts WHERE id = ?",
                           (request["contact_id"],)).fetchone()
        sending_to = str(row["value"]) if row is not None else ""
        if sending_to.strip().lower() != str(released_to).strip().lower():
            return task, "the recipient changed from the address you approved"
    language = request["language"] or "en"
    if language != payload.get("language"):
        return task, f"the language changed from {payload.get('language')} to {language}"
    if language != "en" and language not in drafting.approved_langs(conn):
        return task, f"{language} samples are no longer approved"
    subject, body = drafting.render(conn, dict(request), dry=False)
    today = drafting.format_date(util.today_local(), language)
    if util.sha256_hex(body.replace(today, "<today>").encode("utf-8")) != payload.get("body_sha256"):
        return task, "the text of the letter changed"
    wanted = payload.get("subject_sha256")
    if wanted and util.sha256_hex(subject.replace(today, "<today>").encode("utf-8")) != wanted:
        return task, "the subject of the letter changed"
    return None


def _refuse_released_draft(conn, request, task, why: str) -> None:
    """Send nothing: cancel the request and hand the draft task back to the person."""
    now = util.utcnow_iso()
    payload = json.loads(task["payload_json"] or "{}")
    payload["reopened_note"] = (
        f"{why} after you released this draft; nothing was sent. Read the new draft, then "
        "run release-erasure again")
    with db.transaction(conn):
        _cancel_request(conn, request, f"{_RELEASED_CHANGED}: {why}", now)
        if conn.execute(
                "SELECT 1 FROM human_tasks WHERE kind = 'erasure_draft' AND status = 'open' "
                "AND IFNULL(case_id,-1) = IFNULL(?,-1) AND IFNULL(broker_id,'') = IFNULL(?,'') "
                "AND task_key = ?", (task["case_id"], task["broker_id"], task["task_key"])
        ).fetchone() is None:
            conn.execute(
                "UPDATE human_tasks SET status = 'open', decision_json = NULL, done_at = NULL, "
                "payload_json = ? WHERE id = ?", (util.canonical_json(payload), task["id"]))


def silence_gate(conn, request, today=None) -> tuple[str, str] | None:
    """The last check before every send and dry-run publish (FIX70).

    Returns ``None`` when the letter may go, else ``("cancelled", reason)`` for a letter that is
    obsolete (the case is closed, the request was answered, the date was extended or
    superseded) or ``("held", reason)`` for one that is merely early. A letter that exists
    because of SILENCE (a reminder, or an erasure letter planned on silence) goes only when the
    parent's CURRENT response date, an extension included, is missed and today is after it plus
    the grace; an erasure letter also waits until the reminder window has run out.

    R45 (rule 1, the owner's choice): a readdress letter that would re-send such a silence letter
    (through every readdress of a readdress) never goes: it is cancelled with
    ``followup.READDRESS_BY_HAND`` and the send step hands it to the person.  It inherits no gate
    any more.  A readdress of any other letter (the first request, an ID answer, an erasure letter
    a data reply justified, a letter ordered by hand) goes freely, as before.
    """
    from . import followup  # lazy: followup imports routine, which imports this module

    today = today or util.today_local()
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (request["case_id"],)).fetchone()
    if case is None or not drafting.case_is_open(case):
        return "cancelled", "the case is closed"
    kind, parent_ref = request["kind"], str(request["parent_ref"] or "")
    if kind == "readdress":
        if followup.silence_letter(conn, request):
            return "cancelled", followup.READDRESS_BY_HAND
        return None
    if not parent_ref or kind not in ("reminder", "erasure_objection"):
        return None
    parent = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                          (parent_ref, request["case_id"])).fetchone()
    if parent is None:
        return None
    if kind == "erasure_objection":
        def _root_of(ref):  # keyed on the chain root, whatever ref the row carries (FIX92)
            row = conn.execute("SELECT * FROM requests WHERE ref = ? AND case_id = ?",
                               (ref, request["case_id"])).fetchone()
            return None if row is None else int(followup._chain_root(conn, row)["id"])
        root_id = _root_of(parent_ref)
        silent = any(
            (lambda detail: (detail.get("request_ref") == parent_ref
                             or (root_id is not None
                                 and _root_of(detail.get("request_ref")) == root_id))
             and not detail.get("data_driven"))(json.loads(row["detail_json"] or "{}"))
            for row in conn.execute(
                "SELECT detail_json FROM incidents WHERE case_id = ? AND kind = 'silence'",
                (request["case_id"],)).fetchall())
        if not silent:
            return None  # planned on a reply, or data-driven since (FIX82): not silence
    verdict, reason = followup.silence_verdict(conn, parent, today, reminder=kind == "reminder")
    if verdict == "obsolete" and kind == "erasure_objection":
        # R44b: a person corrected the access date to a later one: the erasure letter an older version queued on the
        # earlier silence is held until the confirmed date has passed, not cancelled (its window already ended)
        ahead = followup.confirmed_date_ahead(conn, parent, today)
        if ahead:
            return "held", ahead
    if verdict == "obsolete":
        return "cancelled", reason
    if verdict == "early":
        return "held", reason
    if kind == "erasure_objection":
        reminder = next(
            (row for row in conn.execute(
                "SELECT * FROM requests WHERE case_id = ? AND kind = 'reminder' "
                "AND state != 'cancelled' ORDER BY id DESC", (request["case_id"],)).fetchall()
             if int(followup._chain_root(conn, row)["id"]) == int(followup._chain_root(conn, parent)["id"])), None)
        window = None if reminder is None else conn.execute(
            "SELECT due_date FROM deadlines WHERE request_id = ? AND kind = 'reminder_window' "
            "AND status != 'cancelled' ORDER BY id DESC", (int(reminder["id"]),)).fetchone()
        due = followup._date(window["due_date"]) if window is not None else None
        if due is None or today <= due:
            return "held", "the reminder window has not run out"
    return None


def _recipient_check(conn, cfg, request, *, dry) -> str | None:
    """Apply the send-time recipient re-check; return ``None`` when sendable.

    Returns ``"cancelled"`` after cancelling the request, ``"held"`` after
    pausing the case of a follow-up letter (the letter stays stored, unsent),
    and ``"readdressed"`` after pointing it at another active contact (it stays
    sendable).  A dry run never cancels, pauses or readdresses and writes
    nothing: it returns ``"skipped"`` for a letter a real run would not send and
    ``"would_readdress"`` when a real run would send it to another active contact.

    The scope check applies to every letter: nothing is sent to a broker that
    is outside the scope or disabled.  A NEW first request is cancelled; a
    follow-up of an open case pauses the case instead (FIX33).
    """
    now = util.utcnow_iso()
    first_request = request["kind"] == "access" and not request["parent_ref"]
    # Not strict: a bad ``scope.only`` id must skip only its own broker.
    eligible = {
        row["id"] for row in brokers.eligible_brokers(conn, cfg, strict=False)
    }
    if request["broker_id"] not in eligible:
        if dry:
            return "skipped"
        if first_request:
            with db.transaction(conn):
                _cancel_request(conn, request, "not eligible at send time", now)
            return "cancelled"
        with db.transaction(conn):
            conn.execute(
                "UPDATE cases SET paused_at = ?, paused_reason = ?, updated_at = ? "
                "WHERE id = ? AND paused_at IS NULL",
                (now, "broker not in scope or disabled", now, request["case_id"]),
            )
        return "held"

    contact = None
    if request["contact_id"] is not None:
        contact = conn.execute(
            "SELECT * FROM broker_contacts WHERE id = ?",
            (request["contact_id"],),
        ).fetchone()

    if (
        contact is not None
        and contact["status"] == "active"
        and int(contact["offdomain"] or 0) == 0
    ):
        return None

    from . import followup  # lazy: followup imports routine, which imports this module

    if (int(request["attempts"] or 0) > 0
            and followup.silence_letter(conn, request)):
        # R47 (rule 1): the retry of a letter that exists only because of silence is never sent to
        # another address by the program: it is cancelled and the person re-sends it by hand.  The
        # reason has no "send gate: " mark, so no reminder is planned again for it.
        # R47b: a retry is any silence letter the mailer already tried (``attempts`` > 0, which no
        # cancel or revival resets), whatever its state now: failed, planned again after the date
        # gate cancelled it (``followup._REVIVED_CONTACT`` keeps the address it was tried at), or
        # drafted again.  A letter never tried is no re-send: it is readdressed below, as before.
        if dry:
            return "skipped"
        replacement = brokers.pick_contact(conn, request["broker_id"])
        with db.transaction(conn):
            _cancel_request(conn, request, followup.READDRESS_BY_HAND, now)
            followup.by_hand_task(conn, followup._case_row(conn, request["case_id"]), request,
                                  None if replacement is None else replacement["value"])
        logger.info("request %s cancelled: its retry is re-sent by hand", request["ref"])
        return "cancelled"

    if dry:
        # A dry run writes nothing that changes what is sent later, but it shows the
        # letter a real run would send to the replacement address.
        if brokers.pick_contact(conn, request["broker_id"]) is None:
            return "skipped"
        return "would_readdress"

    old_id = request["contact_id"]
    replacement = brokers.pick_contact(conn, request["broker_id"])
    if replacement is None:
        with db.transaction(conn):
            _cancel_request(conn, request, "no active contact", now)
            from . import followup  # lazy: followup imports routine, which imports this module

            followup._set_case(conn, {"id": request["case_id"]}, stage="needs_address")
            if drafting.case_id_is_open(conn, request["case_id"]):  # none on a closed case (FIX83)
                _open_task(
                    conn,
                    "new_address",
                    case_id=request["case_id"],
                    broker_id=request["broker_id"],
                    task_key=request["ref"],
                    payload={
                        "request_ref": request["ref"],
                        "broker_id": request["broker_id"],
                    },
                    now=now,
                )
        logger.info("request %s cancelled: no active contact", request["ref"])
        return "cancelled"

    values = dict(request)
    _subject, body = drafting.render(conn, values, dry=dry)
    body_sha256 = util.sha256_hex(body.encode("utf-8"))
    with db.transaction(conn):
        conn.execute(
            "UPDATE requests SET contact_id = ?, body_sha256 = ?, "
            # a letter waiting for its retry keeps the tempfail mark that makes it retryable (I16)
            "state_reason = CASE WHEN state_reason LIKE 'tempfail%' THEN state_reason ELSE ? END, "
            "updated_at = ? WHERE id = ?",
            (
                replacement["id"],
                body_sha256,
                f"readdressed: contact {old_id} not active",
                now,
                request["id"],
            ),
        )
    logger.info("request %s readdressed to contact %s", request["ref"], replacement["id"])
    return "readdressed"


# ---------------------------------------------------------------------------
# Recording outcomes
# ---------------------------------------------------------------------------


def _store_transcript(conn, request, message_row_id, result: SendResult) -> int:
    """Store one ``smtp_transcript`` receipt and return its ``seq``."""
    content = util.canonical_json(result.transcript).encode("utf-8")
    return receipts.store(
        conn,
        "smtp_transcript",
        content,
        {
            "request_ref": request["ref"],
            "status": result.status,
            "code": result.code,
            "text": util.redact(result.text),
        },
        ref_table="messages",
        ref_id=message_row_id,
        ext="json",
    )


def _record_result(conn, request, result: SendResult, message_row_id, *, now) -> None:
    """Apply one transport outcome in a single transaction (step 5)."""
    stamp = util.utcnow_iso()
    code = int(result.code)
    response = f"{code} {util.redact(result.text)}".strip()

    if result.status == "sent":
        receipt_date = clock.receipt_date_from_smtp(now())
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'done', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                (response, stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'sent', sent_at = ?, "
                "receipt_date = ?, updated_at = ? WHERE id = ?",
                (stamp, receipt_date.isoformat(), stamp, request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = ?, smtp_response = ? "
                "WHERE id = ?",
                (code, response, message_row_id),
            )
            _store_transcript(conn, request, message_row_id, result)
            _open_deadline(conn, request, receipt_date)
            _move_stage(conn, request, stamp)
            db.meta_set(conn, "smtp_auth_failures", "0")

    elif result.status == "rejected":
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                (response, stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'bounced', state_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (f"smtp {code}", stamp, request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = ?, smtp_response = ? "
                "WHERE id = ?",
                (code, response, message_row_id),
            )
            _record_hard_bounce(conn, request, result, stamp)
            # FIX173 (R30, U2): a 5xx answer is final; without a task the case is left with nothing, silently.  The
            # task is keyed on the letter (heal.py keys its own on a contact); no stage, date or letter moves here.
            _open_task(
                conn, "dead_address", case_id=request["case_id"],
                broker_id=request["broker_id"], task_key=str(request["ref"]),
                payload={"request_ref": request["ref"], "contact_id": request["contact_id"],
                         "reason": f"the mail server rejected the letter with code {code} and it was NOT sent"},
                now=stamp)

    elif result.status == "tempfail":
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                (response, stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'failed', state_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (f"tempfail {code}", stamp, request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = ?, smtp_response = ? "
                "WHERE id = ?",
                (code, response, message_row_id),
            )
            # The last allowed attempt failed: nothing retries this letter any more, so a
            # person must decide (FIX89, I5/I11); otherwise the case would be silent.
            tries = conn.execute("SELECT attempts FROM requests WHERE id = ?",
                                 (request["id"],)).fetchone()
            if tries is not None and int(tries["attempts"]) >= MAX_TEMPFAIL_ATTEMPTS:
                _open_task(
                    conn, "dead_address", case_id=request["case_id"],
                    broker_id=request["broker_id"], task_key=str(request["ref"]),
                    payload={"request_ref": request["ref"], "contact_id": request["contact_id"],
                             "reason": f"tempfail {code} on every one of "
                                       f"{MAX_TEMPFAIL_ATTEMPTS} attempts"},
                    now=stamp)

    elif result.status == "auth_failed":
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                ("auth_failed: not transmitted", stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'drafted', state_reason = ?, "
                "updated_at = ? WHERE id = ?",
                ("smtp login refused; nothing was sent", stamp, request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = NULL, smtp_response = ? "
                "WHERE id = ?",
                ("auth_failed: not transmitted", message_row_id),
            )

    elif result.status == "refused":
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'failed', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                ("refused: not transmitted", stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'drafted', state_reason = ?, "
                "updated_at = ? WHERE id = ?",
                ("send refused by safety check; nothing was sent", stamp,
                 request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = NULL, smtp_response = ? "
                "WHERE id = ?",
                ("refused: not transmitted", message_row_id),
            )

    else:  # unknown
        with db.transaction(conn):
            conn.execute(
                "UPDATE actions SET state = 'unknown', note = ?, updated_at = ? "
                "WHERE action_key = ?",
                (response, stamp, _action_key(request)),
            )
            conn.execute(
                "UPDATE requests SET state = 'send_unknown', "
                "state_reason = 'smtp unknown outcome', updated_at = ? "
                "WHERE id = ?",
                (stamp, request["id"]),
            )
            conn.execute(
                "UPDATE messages SET smtp_code = ?, smtp_response = ? "
                "WHERE id = ?",
                (code, response, message_row_id),
            )
            transcript = util.canonical_json(result.transcript)
            _open_task(
                conn,
                "unknown_outcome",
                case_id=request["case_id"],
                broker_id=request["broker_id"],
                task_key=request["ref"],
                payload={
                    "request_ref": request["ref"],
                    "claim_time": stamp,
                    "transcript": transcript,
                },
                now=stamp,
            )


def _action_key(request) -> str:
    """Return the ``actions`` key of a claimed send (matches the claim code)."""
    body_sha256 = request["_claim_body_sha256"]
    return util.sha256_hex(
        ("send|" + str(request["ref"]) + "|" + str(body_sha256)).encode("utf-8")
    )


def _open_deadline(conn, request, receipt_date: _dt.date) -> None:
    """Open the statutory or reminder deadline for a sent message (step 5)."""
    stamp = util.utcnow_iso()
    kind = request["kind"]
    if kind in STATUTORY_KINDS:
        due = clock.response_due(receipt_date)
        deadline_kind = "statutory_response"
        basis = DEADLINE_BASIS
    elif kind == "reminder":
        due = receipt_date + _dt.timedelta(days=14)
        deadline_kind = "reminder_window"
        basis = "D13"
    else:
        return
    conn.execute(
        "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, "
        "basis, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (
            request["case_id"],
            request["id"],
            deadline_kind,
            receipt_date.isoformat(),
            due.isoformat(),
            basis,
            stamp,
            stamp,
        ),
    )


def _move_stage(conn, request, stamp: str) -> None:
    """Move the case stage for the kinds that have one (step 5)."""
    kind = request["kind"]
    if kind == "access":
        stage = "access_sent"
    elif kind in ERASURE_KINDS:
        stage = "erasure_sent"
    else:
        return
    current = conn.execute(
        "SELECT stage FROM cases WHERE id = ?", (request["case_id"],)
    ).fetchone()
    # A send never moves the stage of a closed case (FIX63); escalation_ready is kept too.
    if current is not None and (
        current["stage"] == "escalation_ready" or not drafting.case_is_open(current)
    ):
        return
    from . import followup  # lazy: followup imports routine, which imports this module

    followup._set_case(conn, {"id": request["case_id"]}, stage=stage)


def _record_hard_bounce(conn, request, result: SendResult, stamp: str) -> None:
    """Record a 5xx as a hard bounce for the broker contact (step 5)."""
    conn.execute(
        "INSERT INTO list_health_events (broker_id, contact_id, kind, "
        "detail_json, source, created_at) VALUES (?, ?, 'hard_bounce', ?, "
        "'smtp', ?)",
        (
            request["broker_id"],
            request["contact_id"],
            util.canonical_json(
                {
                    "request_ref": request["ref"],
                    "code": result.code,
                    "text": util.redact(result.text),
                }
            ),
            stamp,
        ),
    )
    if request["contact_id"] is not None:
        conn.execute(
            "UPDATE broker_contacts SET hard_bounces = hard_bounces + 1, "
            "first_hard_bounce_at = COALESCE(first_hard_bounce_at, ?), "
            "updated_at = ? WHERE id = ?",
            (stamp, stamp, request["contact_id"]),
        )


# ---------------------------------------------------------------------------
# The main entry point
# ---------------------------------------------------------------------------


def send_drafted(
    conn,
    cfg,
    safety,
    *,
    dry,
    transport=None,
    sleep=util.pace,
    now=util.now_local,
) -> dict:
    """Send (or dry-write) every sendable request, returning a small report.

    ``dry`` writes ``outbox/<ref>-<sha>.eml`` files, one ``out`` message row
    with ``dry_run=1`` and one ``outbound_eml`` receipt per request, and does
    nothing else: no ``actions`` row, no deadline, no stage change, and the
    request stays ``drafted`` so a later real run sends it.  A dry run never
    cancels or readdresses a request.  In a real run the scope check cancels
    a NEW first request (``access``, no parent) of a broker outside the scope;
    the letters of an open case are held and the case is paused, never cancelled.
    """
    result = {
        "sent": 0,
        "dry_written": 0,
        "bounced": 0,
        "unknown": 0,
        "tempfail": 0,
        "skipped": 0,
        "cancelled": 0,
        "auth_failed": 0,
        "attempted": 0,
        "warnings": [],
        "stop_reason": None,
    }

    password = None
    values = _safety_values(safety)
    if not dry:
        send_gate(conn, cfg, safety)
        password = password_from_env()

    candidates = list(_select_sendable(conn))

    # Caps are read once and incremented locally, so a rejected or unknown
    # attempt still spends the day's and the broker's budget (M8).
    msgs_today = new_today = 0
    per_broker: dict[str, int] = {}
    max_msgs = max_new = max_broker = 0
    if not dry:
        state = caps_state(conn, util.today_local(), dry=False)
        msgs_today = int(state["msgs_today"])
        new_today = int(state["new_today"])
        per_broker = dict(state["per_broker"])
        max_msgs = int(values.get("max_messages_per_day", 0) or 0)
        max_new = int(values.get("max_new_requests_per_day", 0) or 0)
        max_broker = int(values.get("max_messages_per_broker_per_week", 0) or 0)

    stop_limit = int(values.get("stop_after_auth_failures", 3) or 3)
    min_spacing = float(values.get("min_seconds_between_messages", 0) or 0)
    auth_failures = int(db.meta_get(conn, "smtp_auth_failures", "0") or 0)

    from_addr = str(cfg.get("mail", {}).get("from_address", ""))

    try:
        for index, candidate in enumerate(candidates):
            if safety_rules.kill_active():
                result["stop_reason"] = "kill"
                break

            request = _request_row(conn, candidate["id"])
            if request is None:
                continue

            # -- step 2a: the silence gate runs FIRST, so an obsolete letter never reaches the
            # recipient check (which could open a new_address task for it) (FIX83).
            broker_label = request["broker_id"]
            gate = silence_gate(conn, request)
            if gate is not None:
                action, why = gate
                if action == "cancelled" and not dry:
                    from . import followup  # lazy: followup imports routine, which imports this module
                    with db.transaction(conn):
                        _cancel_request(conn, request, f"send gate: {why}", util.utcnow_iso())
                        if why == followup.READDRESS_BY_HAND:  # R45 (rule 1): the person re-sends it, by hand
                            contact = None if request["contact_id"] is None else conn.execute(
                                "SELECT value FROM broker_contacts WHERE id = ?", (request["contact_id"],)).fetchone()
                            followup.by_hand_task(conn, followup._case_row(conn, request["case_id"]), request,
                                                  None if contact is None else contact["value"])
                    result["cancelled"] += 1
                    result["warnings"].append(f"cancelled {request['ref']}: {why}")
                else:  # held, or a dry run, which never cancels
                    result["skipped"] += 1
                    result["warnings"].append(
                        f"{'would cancel' if action == 'cancelled' else 'held'} "
                        f"{request['ref']}: {why}")
                continue

            # -- step 2a: recipient re-check (real and dry runs) ------------
            try:
                outcome = _recipient_check(conn, cfg, request, dry=dry)
            except UsageError as exc:
                # One candidate's scope problem never aborts the others.
                result["warnings"].append(
                    f"skipped {broker_label}: recipient check failed: {exc}"
                )
                result["skipped"] += 1
                continue
            request = _request_row(conn, request["id"])
            if outcome == "skipped":
                result["warnings"].append(
                    f"skipped {broker_label}: not eligible at send time"
                )
                result["skipped"] += 1
                continue
            if outcome == "held":
                result["warnings"].append(
                    f"held {broker_label}: broker not in scope, its case is paused"
                )
                result["skipped"] += 1
                continue
            if outcome == "cancelled" or request is None:
                from . import followup  # lazy: followup imports routine, which imports this module
                if request is not None and request["state_reason"] == followup.READDRESS_BY_HAND:
                    # R47b: the retry was handed to the person; the report says so, as the send gate does
                    result["warnings"].append(f"cancelled {request['ref']}: {followup.READDRESS_BY_HAND}")
                else:
                    result["warnings"].append(
                        f"cancelled {broker_label}: not eligible at send time"
                    )
                result["cancelled"] += 1
                continue

            would_readdress = outcome == "would_readdress"
            if would_readdress:
                # Dry run only: show the letter as sent to the replacement contact; the
                # copy is never written back.
                request = dict(request)
                request["contact_id"] = brokers.pick_contact(
                    conn, request["broker_id"])["id"]

            # -- step 2b: a dry run applies the released-draft check too, but only reports
            # the refusal (nothing is cancelled or reopened, and no letter is published).
            if dry:
                changed = _released_draft_change(conn, request)
                if changed is not None:
                    result["warnings"].append(
                        f"would refuse {broker_label}: the released erasure draft changed "
                        f"({changed[1]}); a real run would send nothing and reopen the draft task")
                    result["skipped"] += 1
                    continue

            # -- step 2b: real sends only ----------------------------------
            if not dry:
                ok, reason = consent.valid(conn, request["subject_id"], cfg)
                if not ok:
                    label = _subject_label(conn, request["subject_id"])
                    result["warnings"].append(
                        f"no valid consent for subject {label}: {reason}"
                    )
                    result["skipped"] += 1
                    continue

                changed = _released_draft_change(conn, request)
                if changed is not None:
                    _refuse_released_draft(conn, request, *changed)
                    result["warnings"].append(
                        f"refused {broker_label}: the released erasure draft changed "
                        f"({changed[1]}); nothing was sent and the draft task is open again")
                    result["skipped"] += 1
                    continue

                if drafting.redraft_if_unapproved(conn, request):
                    request = _request_row(conn, request["id"])

                if (
                    msgs_today >= max_msgs
                    or (request["kind"] == "access" and new_today >= max_new)
                    or per_broker.get(request["broker_id"], 0) >= max_broker
                ):
                    result["skipped"] += 1
                    continue

            # -- step 3: fresh render and hash check -----------------------
            subject, body = drafting.render(conn, dict(request), dry=dry)
            body_sha256 = util.sha256_hex(body.encode("utf-8"))
            if body_sha256 != (request["body_sha256"] or "") and not would_readdress:
                template_sha = drafting.template_sha256(
                    request["language"] or "en", request["kind"]
                )
                with db.transaction(conn):
                    conn.execute(
                        "UPDATE requests SET template_sha256 = ?, body_sha256 = ?, "
                        # R42: a letter waiting for its retry keeps the tempfail mark that makes it
                        # retryable; a skip after this step must not lose it
                        "state_reason = CASE WHEN state_reason LIKE 'tempfail%' "
                        "THEN state_reason ELSE ? END, updated_at = ? "
                        "WHERE id = ? AND state IN ('drafted', 'failed')",
                        (
                            template_sha,
                            body_sha256,
                            "redrafted: template changed",
                            util.utcnow_iso(),
                            request["id"],
                        ),
                    )
                request = _request_row(conn, request["id"])

            contact = None
            if request["contact_id"] is not None:
                contact = conn.execute(
                    "SELECT value FROM broker_contacts WHERE id = ?",
                    (request["contact_id"],),
                ).fetchone()
            if contact is None:
                # ``_recipient_check`` guarantees an active contact; be strict.
                raise SafetyRefusal("request has no recipient contact")
            to_addr = str(contact["value"])
            if not to_addr or "," in to_addr or ";" in to_addr:
                raise SafetyRefusal("one recipient per message")

            # -- dry run: write the file, never an action ------------------
            if dry:
                name = f"{request['ref']}-{body_sha256[:12]}.eml"
                if (paths.home() / "outbox" / name).exists():
                    result["skipped"] += 1
                    continue
                message_id = drafting.message_id_for(request["ref"], from_addr)
                eml = drafting.build_eml(
                    from_addr, to_addr, subject, body, message_id
                )
                message = {
                    "from_addr": from_addr,
                    "to_addr": to_addr,
                    "subject": subject,
                    "eml": eml,
                    "message_id": message_id,
                    "ref": request["ref"],
                    "body_sha256": body_sha256,
                }
                if transport is None:
                    transport = _make_transport(cfg, None, dry=True)
                transport.send(message)
                seq = receipts.store(
                    conn,
                    "outbound_eml",
                    eml,
                    {
                        "request_ref": request["ref"],
                        "dry_run": True,
                        "to_addr": to_addr,
                        "message_id": message_id,
                    },
                    ref_table="requests",
                    ref_id=request["id"],
                    ext="eml",
                )
                conn.execute(
                    "INSERT INTO messages (direction, dry_run, request_id, "
                    "case_id, broker_id, message_id_hdr, from_addr, to_addr, "
                    "subject_line, received_at, eml_receipt_seq, size_bytes, "
                    "smtp_code, smtp_response, created_at) "
                    "VALUES ('out', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 250, "
                    "'dry-run', ?)",
                    (
                        request["id"],
                        request["case_id"],
                        request["broker_id"],
                        message_id,
                        from_addr,
                        to_addr,
                        subject,
                        util.utcnow_iso(),
                        seq,
                        len(eml),
                        util.utcnow_iso(),
                    ),
                )
                result["dry_written"] += 1
                continue

            # -- step 4: claim before transmit ----------------------------
            action_key = util.sha256_hex(
                ("send|" + str(request["ref"]) + "|" + body_sha256).encode("utf-8")
            )
            message_id = drafting.message_id_for(request["ref"], from_addr)
            eml = drafting.build_eml(from_addr, to_addr, subject, body, message_id)
            message = {
                "from_addr": from_addr,
                "to_addr": to_addr,
                "subject": subject,
                "eml": eml,
                "message_id": message_id,
                "ref": request["ref"],
                "body_sha256": body_sha256,
            }
            if transport is None:
                transport = _make_transport(cfg, password, dry=False)

            claimed_message_id = None
            try:
                with db.transaction(conn):
                    existing = conn.execute(
                        "SELECT state FROM actions WHERE action_key = ?",
                        (action_key,),
                    ).fetchone()
                    if existing is not None and existing["state"] in (
                        "done",
                        "unknown",
                        "claimed",
                    ):
                        raise _SkipClaim

                    stamp = util.utcnow_iso()
                    cursor = conn.execute(
                        "UPDATE requests SET state = 'sending', "
                        "attempts = attempts + 1, updated_at = ? WHERE id = ? "
                        "AND state IN ('drafted', 'failed')",
                        (stamp, request["id"]),
                    )
                    if cursor.rowcount != 1:
                        raise _SkipClaim

                    if existing is None:
                        conn.execute(
                            "INSERT INTO actions (action_key, kind, request_id, "
                            "state, note, created_at, updated_at) "
                            "VALUES (?, 'send', ?, 'claimed', NULL, ?, ?)",
                            (action_key, request["id"], stamp, stamp),
                        )
                    else:
                        conn.execute(
                            "UPDATE actions SET state = 'claimed', note = NULL, "
                            "updated_at = ? WHERE action_key = ?",
                            (stamp, action_key),
                        )

                    seq = receipts.store(
                        conn,
                        "outbound_eml",
                        eml,
                        {
                            "request_ref": request["ref"],
                            "dry_run": False,
                            "to_addr": to_addr,
                            "message_id": message_id,
                        },
                        ref_table="requests",
                        ref_id=request["id"],
                        ext="eml",
                    )
                    msg_cursor = conn.execute(
                        "INSERT INTO messages (direction, dry_run, request_id, "
                        "case_id, broker_id, message_id_hdr, from_addr, to_addr, "
                        "subject_line, received_at, eml_receipt_seq, size_bytes, "
                        "smtp_code, smtp_response, created_at) "
                        "VALUES ('out', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
                        "'claimed', ?)",
                        (
                            request["id"],
                            request["case_id"],
                            request["broker_id"],
                            message_id,
                            from_addr,
                            to_addr,
                            subject,
                            stamp,
                            seq,
                            len(eml),
                            stamp,
                        ),
                    )
                    claimed_message_id = int(msg_cursor.lastrowid)
            except _SkipClaim:
                result["skipped"] += 1
                continue

            # -- step 5: transmit, then record the outcome ----------------
            claimed_request = dict(request)
            claimed_request["_claim_body_sha256"] = body_sha256
            try:
                send_result = transport.send(message)
            except SafetyRefusal as exc:
                # Nothing was transmitted: record it, then stop the run (exit 40).
                _record_result(
                    conn,
                    claimed_request,
                    SendResult("refused", 0, util.redact(str(exc)), {}),
                    claimed_message_id,
                    now=now,
                )
                raise
            except Exception as exc:  # a transport bug is never retried
                text = util.redact(str(exc))
                logger.error("transport error: %s", text)
                send_result = SendResult("unknown", 0, text, {"error": text})

            if send_result.status == "auth_failed":
                auth_failures += 1
                result["auth_failed"] += 1
                db.meta_set(conn, "smtp_auth_failures", str(auth_failures))
            else:
                result["attempted"] += 1
                msgs_today += 1
                if request["kind"] == "access":
                    new_today += 1
                per_broker[request["broker_id"]] = (
                    per_broker.get(request["broker_id"], 0) + 1
                )

            _record_result(
                conn, claimed_request, send_result, claimed_message_id, now=now
            )

            if send_result.status == "sent":
                result["sent"] += 1
            elif send_result.status == "rejected":
                result["bounced"] += 1
            elif send_result.status == "tempfail":
                result["tempfail"] += 1
            elif send_result.status == "unknown":
                result["unknown"] += 1

            if (
                send_result.status == "auth_failed"
                and stop_limit > 0
                and auth_failures >= stop_limit
            ):
                _create_kill(f"smtp auth failed {auth_failures} times")
                result["stop_reason"] = "auth"
                break

            # -- step 6: spacing between real messages --------------------
            if index < len(candidates) - 1 and min_spacing > 0:
                sleep(min_spacing)
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:  # a close error changes nothing that was sent
                pass

    return result


__all__ = [
    "DEADLINE_BASIS",
    "KIND_ORDER",
    "OutboxTransport",
    "SendResult",
    "SmtpTransport",
    "caps_state",
    "password_from_env",
    "recover_interrupted",
    "send_drafted",
    "send_gate",
]
