"""Templates, letter rendering, minimisation and sample approval (WP07).

Every automatic letter is rendered from a fixed UTF-8 template under
``brokerrights/templates/<lang>/<kind>.txt`` with :class:`string.Template`.
Only the identifiers a subject marked ``send_policy='always'`` may leave, and
:func:`leak_guard` refuses anything that looks like an identity document, an
IBAN, a phone number or a date of birth.  Dates in letters are written with
month names (:func:`format_date`) so they cannot match the date-of-birth
pattern.

The language of a letter is decided twice: at drafting time
(:func:`letter_language`) and again at send time
(:func:`redraft_if_unapproved`), because a dry-run draft may be sent later and
because a changed template invalidates every approval.

The module also registers the ``samples`` command group: ``samples`` renders
one access letter per template language plus one erasure letter into
``$BR_HOME/outbox/samples``; ``samples approve --lang ...`` is human-only and
records which languages a speaker has read.
"""

from __future__ import annotations

import datetime as _dt
import email
import email.message
import email.utils
import json
import logging
import os
import re
import secrets
import string
from pathlib import Path

from . import brokers, cli, clock, config, db, paths, receipts, safety, subjects, util
from .errors import SafetyRefusal, UsageError

logger = logging.getLogger(__name__)

#: Folder holding ``index.json`` and one subfolder per language.  Tests patch
#: this module attribute to a temporary copy (N17).
TEMPLATES_DIR: Path = Path(__file__).resolve().parent / "templates"

#: The only placeholders a letter template may use (PLAN.md WP07).
LETTER_PLACEHOLDERS = frozenset(
    {
        "ref",
        "broker_name",
        "full_name",
        "identifier_block",
        "scope_sentence",
        "parent_ref",
        "parent_sent_date",
        "parent_to",
        "due_date",
        "original_text",
        "today",
        "from_address",
    }
)

#: The placeholders ``complaint.txt`` may use instead (WP15, WP20; N26).
COMPLAINT_PLACEHOLDERS = frozenset(
    {
        "full_name",
        "contact_email",
        "broker_name",
        "broker_domains",
        "broker_address",
        "facts",
        "authority_name",
        "today",
    }
)

#: Kinds that may never be sent automatically without a human task.
HUMAN_ONLY_KINDS = ("objection_dm", "withdraw_consent")

#: The one "case is open" rule for every draft and send selector (FIX63).  A case is closed for
#: sending in any ``closed_*`` stage and in ``complaint_filed``: once a complaint is filed,
#: nothing automatic goes to the broker.  Pause is a separate hold; it is not a closed stage.
CLOSED_SENDING_STAGES = ("complaint_filed",)
_OPEN_CASE_SQL = "stage NOT LIKE 'closed%' AND stage != 'complaint_filed'"


def case_is_open(case_or_stage) -> bool:
    """True when automatic letters may still be drafted or sent for this case (or stage)."""
    stage = case_or_stage if isinstance(case_or_stage, str) else case_or_stage["stage"]
    return not str(stage).startswith("closed") and str(stage) not in CLOSED_SENDING_STAGES


def case_id_is_open(conn, case_id) -> bool:
    """The one "may a task, deadline move or letter be created for this case id" check (FIX83).

    Reads the CURRENT stage (never a caller's possibly stale row). A missing case id (a task with
    no case) is open; an id with no row is closed.
    """
    if case_id is None:
        return True
    row = conn.execute("SELECT stage FROM cases WHERE id = ?", (int(case_id),)).fetchone()
    return row is not None and case_is_open(row)


def open_case_ids_sql(*, and_not_paused=False) -> str:
    """SQL subquery of the ids of open cases (the SQL twin of :func:`case_is_open`)."""
    extra = " AND paused_at IS NULL" if and_not_paused else ""
    return f"SELECT id FROM cases WHERE {_OPEN_CASE_SQL}{extra}"

#: The exact Article 3 sentence used for non-EU/EEA brokers (D07, L14, B06).
SCOPE_SENTENCE = (
    " I make this request to the extent that Regulation (EU) 2016/679 "
    "applies to your processing under its Article 3."
)

#: Language -> month names, in the order January..December (E4).
_MONTHS = {
    "en": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "pt": (
        "janeiro", "fevereiro", "março", "abril", "maio", "junho",
        "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
    ),
    "es": (
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ),
    "fr": (
        "janvier", "février", "mars", "avril", "mai", "juin",
        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
    ),
    "de": (
        "Januar", "Februar", "März", "April", "Mai", "Juni",
        "Juli", "August", "September", "Oktober", "November", "Dezember",
    ),
    "it": (
        "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
        "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
    ),
    "nl": (
        "januari", "februari", "maart", "april", "mei", "juni",
        "juli", "augustus", "september", "oktober", "november", "december",
    ),
}

#: Language -> month name, without a digit for the month (E4).
_LANG_COUNTRY = {
    "en": "IE",
    "pt": "PT",
    "es": "ES",
    "fr": "FR",
    "de": "DE",
    "it": "IT",
    "nl": "NL",
}

#: Request references are removed before the leak patterns run (E4, N4).
_REF_RE = re.compile(r"BR-[A-Z2-7]{8}(?:-\d{2})?|BR-SAMPLE\d{2}")
_IBAN_RE = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}")
_PHONE_RE = re.compile(r"\+?\d[\d \-]{8,}\d")
_DOB_RE = re.compile(r"\b\d{1,2}[./-]\d{1,2}[./-](19|20)\d{2}\b")

_SUBJECT_PREFIX = "Subject:"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _row_value(row, name, default=None):
    """Read *name* from a ``sqlite3.Row`` or a plain dict."""
    if isinstance(row, dict):
        return row.get(name, default)
    try:
        return row[name]
    except (IndexError, KeyError, TypeError):
        return default


def _as_date(value) -> _dt.date:
    """Turn a date, datetime or ISO-8601 string into a date."""
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value)
    if "T" in text:
        text = text.split("T", 1)[0]
    elif " " in text:
        text = text.split(" ", 1)[0]
    return _dt.date.fromisoformat(text)


def _safety_values(safety_value):
    """Return the safety dict from a dict, the safety module or ``None``."""
    if safety_value is None:
        return safety.load_safety()
    if isinstance(safety_value, dict):
        return safety_value
    loader = getattr(safety_value, "load_safety", None)
    if callable(loader):
        return loader()
    return dict(safety_value)


def _template_path(lang: str, kind: str) -> Path:
    return Path(TEMPLATES_DIR) / lang / f"{kind}.txt"


def template_exists(lang) -> bool:
    """True when *lang* has at least one letter template (dry-run choice)."""
    if not isinstance(lang, str) or not lang:
        return False
    folder = Path(TEMPLATES_DIR) / lang
    try:
        return any(entry.suffix == ".txt" for entry in folder.iterdir())
    except OSError:
        return False


def languages_with_templates() -> list[str]:
    """Return every language folder holding at least one ``.txt`` template."""
    root = Path(TEMPLATES_DIR)
    found: list[str] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if template_exists(entry.name):
            found.append(entry.name)
    return sorted(found)


def template_sha256(lang: str, kind: str) -> str:
    """Return the SHA-256 of one template's raw bytes."""
    path = _template_path(lang, kind)
    try:
        return util.sha256_hex(path.read_bytes())
    except OSError as exc:
        raise SafetyRefusal(f"template cannot be read: {lang}/{kind}: {exc}") from exc


# ---------------------------------------------------------------------------
# Dates (E4)
# ---------------------------------------------------------------------------


def format_date(d: _dt.date, lang: str) -> str:
    """Format *d* for letters: ``5 March 2027`` / ``5 de março de 2027``.

    The month is always a word, never a digit, so the date cannot look like a
    date of birth to :func:`leak_guard`.  An unknown language falls back to
    English (E4).
    """
    if isinstance(d, _dt.datetime):
        d = d.date()
    if not isinstance(d, _dt.date):
        d = _as_date(d)

    language = lang if lang in _MONTHS else "en"
    month = _MONTHS[language][d.month - 1]
    day = d.day
    year = d.year

    if language == "pt":
        return f"{day} de {month} de {year}"
    if language == "es":
        return f"{day} de {month} de {year}"
    if language == "fr":
        return f"{day} {month} {year}"
    if language == "de":
        return f"{day}. {month} {year}"
    if language == "it":
        return f"{day} {month} {year}"
    if language == "nl":
        return f"{day} {month} {year}"
    return f"{day} {month} {year}"


# ---------------------------------------------------------------------------
# Hashes and approvals
# ---------------------------------------------------------------------------


def _template_pairs() -> list[list[str]]:
    """Return ``[relative path, sha256]`` for every template file, sorted."""
    root = Path(TEMPLATES_DIR)
    files: list[Path] = []
    try:
        for entry in root.rglob("*"):
            try:
                if entry.is_file():
                    files.append(entry)
            except OSError:
                continue
    except OSError:
        return []

    pairs = []
    for entry in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        rel = entry.relative_to(root).as_posix()
        try:
            digest = util.sha256_hex(entry.read_bytes())
        except OSError:
            continue
        pairs.append([rel, digest])
    return pairs


def templates_sha256() -> str:
    """Hash every template file plus ``index.json`` (sorted path pairs)."""
    return util.sha256_hex(util.canonical_json(_template_pairs()).encode("utf-8"))


def approved_langs(conn) -> set[str]:
    """Union of the languages of every review for the current templates.

    A row counts only while its ``templates_sha256`` equals the hash of the
    files on disk now, so editing any template lapses every approval (E5).
    """
    current = templates_sha256()
    approved: set[str] = set()
    try:
        rows = conn.execute(
            "SELECT approved_langs_json FROM sample_reviews "
            "WHERE templates_sha256 = ?",
            (current,),
        ).fetchall()
    except Exception:
        return approved
    for row in rows:
        try:
            values = json.loads(row[0])
        except (TypeError, ValueError):
            continue
        if isinstance(values, list):
            for value in values:
                if isinstance(value, str):
                    approved.add(value)
    return approved


def letter_language(broker_row, conn, *, dry: bool) -> str:
    """Choose the letter language for *broker_row*.

    ``dry=False`` requires an approval covering the broker's language (EN is
    every letter's fallback).  ``dry=True`` uses the broker's language whenever
    templates exist for it, so samples and dry runs show the real letters.
    The ``dry`` keyword is required (there is no default).
    """
    language = _row_value(broker_row, "language", None)
    if not isinstance(language, str) or not language:
        return "en"
    if dry:
        return language if template_exists(language) else "en"
    return language if language in approved_langs(conn) else "en"


# ---------------------------------------------------------------------------
# Identifiers and the leak guard
# ---------------------------------------------------------------------------


def identifiers_for(conn, subject_id, safety_value) -> list[tuple[str, str]]:
    """Return ``("Name", full name)`` plus every ``always`` email.

    Emails are ordered by their ``subject_identifiers.id``.  A count above
    ``max_identifiers_per_letter`` raises :class:`SafetyRefusal` before any
    letter is built.
    """
    row = conn.execute(
        "SELECT full_name FROM subjects WHERE id = ?", (subject_id,)
    ).fetchone()
    if row is None:
        raise UsageError(f"subject not found: {subject_id}")

    values: list[tuple[str, str]] = [("Name", row[0])]
    emails = conn.execute(
        "SELECT value FROM subject_identifiers "
        "WHERE subject_id = ? AND kind = 'email' AND send_policy = 'always' "
        "ORDER BY id",
        (subject_id,),
    ).fetchall()
    for email_row in emails:
        values.append(("Email", email_row[0]))

    limit = int(_safety_values(safety_value).get("max_identifiers_per_letter", 4))
    if len(values) > limit:
        raise SafetyRefusal(
            f"letter would carry {len(values)} identifiers, above the "
            f"maximum of {limit}"
        )
    return values


def leak_guard(text: str, conn, subject_id) -> None:
    """Refuse a rendered text that carries a forbidden identifier or pattern.

    Request references are removed from a copy first, because a ref such as
    ``BR-A2345672-01`` matches the phone-number pattern.  The original text is
    never changed (E4).
    """
    scrubbed = _REF_RE.sub("", text)

    rows = conn.execute(
        "SELECT value FROM subject_identifiers "
        "WHERE subject_id = ? AND send_policy = 'never'",
        (subject_id,),
    ).fetchall()
    for row in rows:
        value = row[0]
        if value and value in scrubbed:
            raise SafetyRefusal(
                "letter text contains a name variant marked 'never'"
            )

    if _IBAN_RE.search(scrubbed):
        raise SafetyRefusal("letter text contains something that looks like an IBAN")
    if _PHONE_RE.search(scrubbed):
        raise SafetyRefusal(
            "letter text contains something that looks like a phone number"
        )
    if _DOB_RE.search(scrubbed):
        raise SafetyRefusal(
            "letter text contains something that looks like a date of birth"
        )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _load_template(lang: str, kind: str) -> tuple[str, str]:
    """Return ``(subject template, body template)`` for *lang*/*kind*."""
    path = _template_path(lang, kind)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SafetyRefusal(
            f"template not found: {lang}/{kind}: {util.redact(str(exc))}"
        ) from exc

    first, _newline, rest = text.partition("\n")
    if not first.startswith(_SUBJECT_PREFIX):
        raise SafetyRefusal(f"template {lang}/{kind} has no subject line")
    subject = first[len(_SUBJECT_PREFIX):].strip()

    if rest.startswith("\r\n"):
        rest = rest[2:]
    elif rest.startswith("\n"):
        rest = rest[1:]
    return subject, rest


def _identifier_block(conn, subject_id, safety_value) -> str:
    lines = [
        f"- {label}: {value}"
        for label, value in identifiers_for(conn, subject_id, safety_value)
    ]
    return "\n".join(lines)


def _subject_row(conn, subject_id):
    return conn.execute(
        "SELECT * FROM subjects WHERE id = ?", (subject_id,)
    ).fetchone()


def _broker_row(conn, broker_id):
    return conn.execute(
        "SELECT * FROM brokers WHERE id = ?", (broker_id,)
    ).fetchone()


def _parent_request(conn, parent_ref):
    if not parent_ref:
        return None
    return conn.execute(
        "SELECT * FROM requests WHERE ref = ?", (parent_ref,)
    ).fetchone()


def _delivered_parent(conn, parent):
    """The letter of the chain the broker actually received (FIX105 m4).

    An erasure letter follows the first letter of its case; when that letter bounced and a ``readdress``
    letter went to the new address, the broker never saw the first one, so the text cites the last
    readdress letter that went out.  With no such letter the parent stays as it is.
    """
    if parent is None or _row_value(parent, "state", "") == "sent":
        return parent
    best, frontier, seen = parent, [_row_value(parent, "ref", "")], set()
    while frontier:
        ref = frontier.pop()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        for row in conn.execute(
                "SELECT * FROM requests WHERE parent_ref = ? AND kind = 'readdress' ORDER BY id", (ref,)):
            frontier.append(row["ref"])
            if row["state"] == "sent":
                best = row
    return best


def _parent_sent_date(parent) -> _dt.date | None:
    if parent is None:
        return None
    raw = _row_value(parent, "receipt_date", None)
    if not raw:
        raw = _row_value(parent, "sent_at", None)
    if not raw:
        return None
    try:
        return _as_date(raw)
    except (TypeError, ValueError):
        return None


def _parent_due_date(conn, parent) -> _dt.date | None:
    if parent is None:
        return None
    parent_id = _row_value(parent, "id", None)
    if parent_id is not None:
        row = conn.execute(
            "SELECT due_date FROM deadlines WHERE request_id = ? "
            "AND status <> 'cancelled' "
            "ORDER BY CASE kind WHEN 'extended_response' THEN 0 "
            "WHEN 'statutory_response' THEN 1 ELSE 2 END, id DESC "
            "LIMIT 1",
            (parent_id,),
        ).fetchone()
        if row is not None and row[0]:
            try:
                return _as_date(row[0])
            except (TypeError, ValueError):
                pass
    sent = _parent_sent_date(parent)
    if sent is None:
        return None
    return clock.response_due(sent)


def _parent_to(conn, parent) -> str:
    if parent is None:
        return ""
    parent_id = _row_value(parent, "id", None)
    if parent_id is not None:
        row = conn.execute(
            "SELECT to_addr FROM messages WHERE request_id = ? "
            "AND direction = 'out' ORDER BY id DESC LIMIT 1",
            (parent_id,),
        ).fetchone()
        if row is not None and row[0]:
            return row[0]

    contact_id = _row_value(parent, "contact_id", None)
    if contact_id is not None:
        row = conn.execute(
            "SELECT kind, value FROM broker_contacts WHERE id = ?",
            (contact_id,),
        ).fetchone()
        if row is not None and row[1]:
            return row[1]
    return ""


def _eml_text(data: bytes) -> str:
    """Return the text/plain body of an ``.eml`` byte string."""
    message = email.message_from_bytes(data)
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() != "text/plain":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, "replace")
        return ""
    payload = message.get_payload(decode=True)
    if payload is None:
        raw = message.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = message.get_content_charset() or "utf-8"
    return payload.decode(charset, "replace")


def _original_text(conn, parent) -> str:
    """The body of the parent's latest real ``outbound_eml`` receipt (N21)."""
    if parent is None:
        return ""
    parent_id = _row_value(parent, "id", None)

    seq = None
    if parent_id is not None:
        row = conn.execute(
            "SELECT eml_receipt_seq FROM messages WHERE request_id = ? "
            "AND direction = 'out' AND dry_run = 0 "
            "AND eml_receipt_seq IS NOT NULL ORDER BY id DESC LIMIT 1",
            (parent_id,),
        ).fetchone()
        if row is not None and row[0] is not None:
            seq = int(row[0])

    if seq is None and parent_id is not None:
        row = conn.execute(
            "SELECT seq FROM receipts WHERE kind = 'outbound_eml' "
            "AND ref_table = 'requests' AND ref_id = ? ORDER BY seq DESC LIMIT 1",
            (str(parent_id),),
        ).fetchone()
        if row is not None:
            seq = int(row[0])

    if seq is not None:
        row = conn.execute(
            "SELECT content_path FROM receipts WHERE seq = ?", (seq,)
        ).fetchone()
        if row is not None and row[0]:
            try:
                data = (paths.home() / row[0]).read_bytes()
            except OSError:
                data = None
            if data is not None:
                return _eml_text(data)

    # A parent submitted by web form has no ``out`` message: re-render it.
    try:
        _subject, body = render(conn, parent, dry=True)
    except Exception:
        return ""
    return body


def render(conn, request_row, *, dry: bool) -> tuple[str, str]:
    """Render one letter, returning ``(subject line, body)``.

    ``dry`` never changes the text (N17); it is required so every caller states
    its mode.  Templates are read from :data:`TEMPLATES_DIR` at call time and
    the result passes :func:`leak_guard`.
    """
    language = _row_value(request_row, "language", None) or "en"
    kind = _row_value(request_row, "kind", None)
    if not kind:
        raise SafetyRefusal("request has no kind")

    broker = _row_value(request_row, "_broker", None)
    if broker is None:
        broker_id = _row_value(request_row, "broker_id", None)
        broker = _broker_row(conn, broker_id)
    if broker is None:
        raise SafetyRefusal(f"broker not found: {_row_value(request_row, 'broker_id')}")

    subject_row = _row_value(request_row, "_subject", None)
    if subject_row is None:
        subject_id = _row_value(request_row, "subject_id", None)
        subject_row = _subject_row(conn, subject_id)
    if subject_row is None:
        raise SafetyRefusal(
            f"subject not found: {_row_value(request_row, 'subject_id')}"
        )
    subject_id = _row_value(subject_row, "id", None)

    # ``draft_pending`` may pass the safety values it already loaded (for
    # example from a preflight), so the identifier ceiling is the one the
    # caller checked against.  Without them the file is read again.
    safety_value = _row_value(request_row, "_safety", None)

    from_address = config.load_config()["mail"]["from_address"]
    parent_ref = _row_value(request_row, "parent_ref", "") or ""
    parent = _parent_request(conn, parent_ref)
    if kind == "erasure_objection" and parent is not None:
        parent = _delivered_parent(conn, parent)
        parent_ref = _row_value(parent, "ref", "") or parent_ref

    parent_sent = _parent_sent_date(parent)
    due = _parent_due_date(conn, parent)

    scope_sentence = "" if brokers.broker_group(broker) == "eu" else SCOPE_SENTENCE

    values = {
        "ref": _row_value(request_row, "ref", "") or "",
        "broker_name": _row_value(broker, "name", "") or "",
        "full_name": _row_value(subject_row, "full_name", "") or "",
        "identifier_block": _identifier_block(conn, subject_id, safety_value),
        "scope_sentence": scope_sentence,
        "parent_ref": parent_ref,
        "parent_sent_date": format_date(parent_sent, language) if parent_sent else "",
        "parent_to": _parent_to(conn, parent),
        "due_date": format_date(due, language) if due else "",
        "original_text": _original_text(conn, parent),
        "today": format_date(util.today_local(), language),
        "from_address": from_address,
    }

    subject_template, body_template = _load_template(language, kind)
    subject = string.Template(subject_template).substitute(values)
    body = string.Template(body_template).substitute(values)

    leak_guard(subject + "\n" + body, conn, subject_id)
    return subject, body


# ---------------------------------------------------------------------------
# Redraft and draft-pending
# ---------------------------------------------------------------------------


def redraft_if_unapproved(conn, request_row) -> bool:
    """Move an unapproved-language draft to EN, in place, and return True.

    Only requests in state ``drafted`` or ``failed`` are touched.  The request
    keeps its id and ref, so no UNIQUE constraint can fire.  An EN request or a
    language that is approved now is left unchanged (M13).

    R42: a ``failed`` letter waiting for its retry keeps its ``tempfail`` reason,
    because the retry is selected by ``state_reason LIKE 'tempfail%'`` (mailer,
    followup, health, tasks).  Before R42 the redraft wrote its own reason over
    it, so a skip after the redraft (a full cap) lost the letter for good.
    """
    state = _row_value(request_row, "state", None)
    if state not in ("drafted", "failed"):
        return False

    language = _row_value(request_row, "language", None)
    if language == "en" or language in approved_langs(conn):
        return False

    request_id = _row_value(request_row, "id", None)
    if request_id is None:
        raise SafetyRefusal("request has no id")

    kind = _row_value(request_row, "kind", None)
    if not kind:
        raise SafetyRefusal("request has no kind")

    old_language = language or ""
    fresh = dict(request_row) if isinstance(request_row, dict) else dict(request_row)
    fresh["language"] = "en"
    subject, body = render(conn, fresh, dry=False)
    body_sha256 = util.sha256_hex(body.encode("utf-8"))
    template_sha256_value = template_sha256("en", kind)
    reason = f"redrafted: {old_language} not approved"

    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE requests SET language = 'en', template_id = ?, "
            "template_sha256 = ?, body_sha256 = ?, "
            # R42: a letter waiting for its retry keeps the tempfail mark that makes it retryable
            "state_reason = CASE WHEN state_reason LIKE 'tempfail%' THEN state_reason ELSE ? END, "
            "updated_at = ? WHERE id = ? AND state IN ('drafted', 'failed')",
            (
                f"en/{kind}",
                template_sha256_value,
                body_sha256,
                reason,
                util.utcnow_iso(),
                request_id,
            ),
        )
        changed = cursor.rowcount == 1

    if changed:
        logger.info(
            "request %s redrafted from %s to en", _row_value(request_row, "ref"), old_language
        )
    return changed


def draft_pending(conn, cfg, safety_value, *, dry) -> int:
    """Draft every ``planned`` request, returning how many were drafted.

    The rendered text is not stored; WP08 stores the exact bytes it sends.
    ``objection_dm`` and ``withdraw_consent`` may not be drafted automatically
    unless a human task set ``state_reason='human:<task id>'`` (WP14).
    """
    rows = conn.execute(
        "SELECT * FROM requests WHERE state = 'planned' "
        f"AND case_id IN ({open_case_ids_sql()}) "
        "ORDER BY id"
    ).fetchall()

    drafted = 0
    with db.transaction(conn):
        for row in rows:
            kind = _row_value(row, "kind", None)
            reason = _row_value(row, "state_reason", "") or ""
            if kind in HUMAN_ONLY_KINDS and not str(reason).startswith("human:"):
                raise SafetyRefusal(
                    f"kind {kind} is human-only and cannot be drafted automatically"
                )

            language = _row_value(row, "language", None) or "en"
            values = dict(row)
            values["_safety"] = safety_value
            subject, body = render(conn, values, dry=dry)
            body_sha256 = util.sha256_hex(body.encode("utf-8"))
            template_sha = template_sha256(language, kind)

            conn.execute(
                "UPDATE requests SET body_sha256 = ?, template_id = ?, "
                "template_sha256 = ?, language = ?, state = 'drafted', "
                "updated_at = ? WHERE id = ? AND state = 'planned'",
                (
                    body_sha256,
                    f"{language}/{kind}",
                    template_sha,
                    language,
                    util.utcnow_iso(),
                    _row_value(row, "id", None),
                ),
            )
            drafted += 1

    return drafted


# ---------------------------------------------------------------------------
# E-mail building
# ---------------------------------------------------------------------------


def build_eml(
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    message_id: str,
) -> bytes:
    """Build one plain-text, quoted-printable message with exactly one ``To``.

    There is no ``Reply-To``, no ``Bcc`` and no attachment; the signature has
    no attachments parameter at all.
    """
    message = email.message.EmailMessage()
    message["From"] = from_addr
    message["To"] = to_addr
    message["Subject"] = subject
    message["Date"] = email.utils.formatdate(localtime=True)
    message["Message-ID"] = message_id
    message.set_content(
        body, subtype="plain", charset="utf-8", cte="quoted-printable"
    )
    return message.as_bytes(policy=email.policy.default.clone(linesep="\r\n"))


def message_id_for(request_ref: str, from_addr: str) -> str:
    """Return ``<ref.token@domain-of-from>`` for one message (WP08)."""
    domain = from_addr.rpartition("@")[2] or "localhost"
    return f"<{request_ref}.{secrets.token_hex(6)}@{domain}>"


# ---------------------------------------------------------------------------
# Samples
# ---------------------------------------------------------------------------


_SAMPLES_FOLDER = "outbox/samples"


def kinds_with_templates(lang: str) -> list[str]:
    """Return every letter kind that has a ``.txt`` template for *lang*."""
    try:
        entries = list((Path(TEMPLATES_DIR) / lang).iterdir())
    except OSError:
        return []
    return sorted(entry.stem for entry in entries if entry.suffix == ".txt")


def _render_complaint_sample(conn, request_row, subject_row, broker) -> tuple[str, str]:
    """Render ``complaint.txt`` (a pack text with no subject line) with sample facts."""
    lang = request_row["language"]
    text = _template_path(lang, "complaint").read_text(encoding="utf-8")
    domains = ", ".join(json.loads(_row_value(broker, "domains_json", "[]") or "[]"))
    values = {
        "full_name": _row_value(subject_row, "full_name", "") or "",
        "contact_email": "person@example.org",
        "broker_name": _row_value(broker, "name", "") or "",
        "broker_domains": domains,
        "broker_address": f"privacy@{domains.split(', ')[0] or 'sample.example'}",
        "facts": "(sample facts: the real pack lists the requests, replies and deadlines)",
        "authority_name": "Sample Data Protection Authority",
        "today": format_date(util.today_local(), lang),
    }
    body = string.Template(text).substitute(values)
    leak_guard(body, conn, _row_value(subject_row, "id", None))
    return f"Sample complaint text [{request_row['ref']}]", body


def _sample_subject(conn):
    row = conn.execute("SELECT * FROM subjects ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise UsageError(
            "no subject yet: the person adds one with `subject add` in their own "
            "terminal; do not retry"
        )
    return row


def _synthetic_broker(lang: str) -> dict:
    return {
        "id": f"sample-{lang}.example",
        "name": f"Example Broker ({lang})",
        "domains_json": json.dumps([f"sample-{lang}.example"]),
        "country": _LANG_COUNTRY.get(lang, lang.upper()),
        "language": lang,
        "scope": "in_scope",
        "scope_reason": "sample",
    }


def _sample_broker(conn, cfg, subject_row, lang: str):
    """First eligible broker of *lang* in plan order, else a synthetic one."""
    eligible = brokers.eligible_brokers(conn, cfg, strict=False)
    ordered =brokers.plan_order(eligible, _row_value(subject_row, "country", ""))
    for broker in ordered:
        if _row_value(broker, "language", None) == lang:
            return broker, False
    return _synthetic_broker(lang), True


def _sample_to_addr(conn, broker, synthetic: bool) -> str:
    if not synthetic:
        contact = brokers.pick_contact(conn, _row_value(broker, "id", ""))
        if contact is not None:
            return contact["value"]
    domains = []
    try:
        domains = json.loads(_row_value(broker, "domains_json", "[]") or "[]")
    except (TypeError, ValueError):
        domains = []
    domain = domains[0] if domains else f"sample.example"
    return f"privacy@{domain}"


def _clear_old_samples(folder: Path) -> None:
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.suffix == ".eml":
            try:
                entry.unlink()
            except OSError:
                pass


def cmd_samples(args) -> dict:
    """Render every letter kind that has a template, for every template language."""
    conn = _connect()
    try:
        cfg = config.load_config()
        subject_row = _sample_subject(conn)
        subject_id = int(subject_row["id"])
        from_address = cfg["mail"]["from_address"]
        languages = languages_with_templates()
        usable = {str(row["id"]) for row in brokers.eligible_brokers(conn, cfg, strict=False)}
        warnings = [f"scope.only id {item!r} is unknown or not eligible: skipped"
                    for item in brokers._scope_only(cfg) if item not in usable]

        folder = paths.home() / _SAMPLES_FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        _clear_old_samples(folder)

        samples = []
        index = 1

        def write_sample(kind: str, lang: str, broker, synthetic: bool) -> None:
            nonlocal index
            ref = f"BR-SAMPLE{index:02d}"
            request_row = {
                "ref": ref,
                "kind": kind,
                "language": lang,
                "subject_id": subject_id,
                "broker_id": _row_value(broker, "id", ""),
                "parent_ref": "",
                "_broker": dict(broker) if not isinstance(broker, dict) else broker,
            }
            if kind == "complaint":
                subject_line, body = _render_complaint_sample(
                    conn, request_row, subject_row, broker
                )
            else:
                subject_line, body = render(conn, request_row, dry=True)
            to_addr = _sample_to_addr(conn, broker, synthetic)
            data = build_eml(
                from_address,
                to_addr,
                subject_line,
                body,
                message_id_for(ref, from_address),
            )
            path = folder / f"{kind}-{lang}.eml"
            util.atomic_write(path, data)
            samples.append(
                {
                    "ref": ref,
                    "lang": lang,
                    "kind": kind,
                    "sha256": util.sha256_hex(data),
                    "path": str(path),
                }
            )
            index += 1

        for lang in languages:
            broker, synthetic = _sample_broker(conn, cfg, subject_row, lang)
            for kind in kinds_with_templates(lang):
                write_sample(kind, lang, broker, synthetic)

        manifest = {
            "templates_sha256": templates_sha256(),
            "languages": languages,
            "samples": [
                {
                    "ref": item["ref"],
                    "lang": item["lang"],
                    "kind": item["kind"],
                    "sha256": item["sha256"],
                }
                for item in samples
            ],
        }
        manifest_path = folder / "manifest.json"
        util.atomic_write(
            manifest_path, util.canonical_json(manifest).encode("utf-8")
        )
    finally:
        conn.close()

    if os.environ.get("BR_AGENT"):
        # The samples hold the person's real name and email: show no path to an agent.
        shown = [{key: item[key] for key in ("ref", "lang", "kind", "sha256")} for item in samples]
        if not cli._wants_json(args):
            print(f"{len(samples)} samples written: for the person only, ask them to open them")
        shown_result = {"languages": languages, "samples": shown,
                        "note": "for the person only: ask them to open the samples"}
        if warnings:
            shown_result["warnings"] = warnings
        return shown_result

    if not cli._wants_json(args):
        for item in samples:
            print(item["path"])
        for line in warnings:
            print(f"warning: {line}")

    result = {
        "languages": languages,
        "samples": samples,
        "manifest": str(manifest_path),
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _read_manifest() -> dict:
    path = paths.home() / _SAMPLES_FOLDER / "manifest.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(
            f"no samples found; run 'samples' first: {util.redact(str(exc))}"
        ) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise UsageError(f"the samples manifest is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError("the samples manifest is not an object")
    return data


def cmd_samples_approve(args) -> dict:
    """Human-only: record the languages whose samples a speaker has read."""
    requested = [value for value in (getattr(args, "lang", None) or []) if value]
    given = sorted(dict.fromkeys(requested))

    safety.require_human(
        "samples approve", "APPROVE SAMPLES " + " ".join(given)
    )

    conn = _connect()
    try:
        manifest = _read_manifest()
        current = templates_sha256()
        if manifest.get("templates_sha256") != current:
            raise UsageError(
                "the samples are older than the templates; run 'samples' again"
            )

        languages = manifest.get("languages") or []
        if not isinstance(languages, list):
            languages = []

        sample_entries = manifest.get("samples") or []
        for entry in sample_entries:
            relative = entry.get("path")
            if not relative:
                continue
            if not Path(relative).is_file():
                raise UsageError(
                    f"a sample file is missing: {util.redact(str(relative))}; "
                    "run 'samples' again"
                )

        approved = [lang for lang in given if lang in languages]
        ignored = [lang for lang in given if lang not in languages]
        if not approved:
            raise UsageError(
                "none of the given languages is in the samples manifest"
            )

        already = approved_langs(conn)
        if "en" not in approved and "en" not in already:
            raise UsageError(
                "en must be approved first; it is the fallback language"
            )

        samples_json = [
            {
                "ref": entry.get("ref", ""),
                "lang": entry.get("lang", ""),
                "kind": entry.get("kind", ""),
                "sha256": entry.get("sha256", ""),
            }
            for entry in sample_entries
            if entry.get("lang") in approved
        ]
        approved_json = util.canonical_json(approved)
        approved_at = util.utcnow_iso()

        with db.transaction(conn):
            cursor = conn.execute(
                "INSERT INTO sample_reviews (approved_at, templates_sha256, "
                "approved_langs_json, samples_json) VALUES (?, ?, ?, ?)",
                (
                    approved_at,
                    current,
                    approved_json,
                    util.canonical_json(samples_json),
                ),
            )
            review_id = int(cursor.lastrowid)
            receipts.store(
                conn,
                "sample_review",
                None,
                {
                    "approved_langs": approved,
                    "ignored_langs": ignored,
                    "templates_sha256": current,
                    "samples": samples_json,
                },
                ref_table="sample_reviews",
                ref_id=review_id,
            )
    finally:
        conn.close()

    data = {
        "review_id": review_id,
        "approved_langs": approved,
        "ignored_langs": ignored,
        "templates_sha256": current,
        "approved_at": approved_at,
    }
    if not cli._wants_json(args):
        print("approved: " + " ".join(approved))
        for lang in ignored:
            print(f"ignored (not in the manifest): {lang}")
    return data


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def register(subparsers) -> None:
    """Register ``samples`` and ``samples approve`` (PLAN.md WP07)."""
    common = cli.common_parser()
    parser = subparsers.add_parser(
        "samples", help="render sample letters (agent-allowed)", parents=[common]
    )
    parser.set_defaults(func=cmd_samples, command="samples")

    subparsers_samples = parser.add_subparsers(
        dest="samples_command", metavar="SUBCOMMAND"
    )
    approve = subparsers_samples.add_parser(
        "approve", help="approve the samples of one or more languages (human only)",
        parents=[common],
    )
    approve.add_argument(
        "--lang",
        metavar="LANG",
        action="append",
        required=True,
        help="a language whose sample a speaker has read (repeatable)",
    )
    approve.set_defaults(func=cmd_samples_approve, command="samples approve")


__all__ = [
    "COMPLAINT_PLACEHOLDERS",
    "LETTER_PLACEHOLDERS",
    "SCOPE_SENTENCE",
    "TEMPLATES_DIR",
    "approved_langs",
    "build_eml",
    "draft_pending",
    "format_date",
    "identifiers_for",
    "leak_guard",
    "letter_language",
    "languages_with_templates",
    "message_id_for",
    "redraft_if_unapproved",
    "register",
    "render",
    "template_sha256",
    "templates_sha256",
]
