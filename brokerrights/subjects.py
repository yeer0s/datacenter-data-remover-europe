"""Data subjects, their identifiers and the subject commands (PLAN.md WP05a).

Only the person themself may be registered in this build: every row is written
with ``mandate='self'`` (D27).  :func:`add` is the single code path that inserts
into ``subjects``; the CLI reaches it only through ``subject add``, after the
human gate has accepted the phrase ``I AM THIS PERSON``.

``subject list`` and ``subject show`` are allowed for an agent, but then they
never expose the person's name or email addresses: the JSON (and the readable
output) carries ``<redacted>`` instead (PLAN.md WP05 test 6).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3

from . import db, safety, util
from .errors import UsageError

logger = logging.getLogger(__name__)

#: EU member states plus the EEA states IS, LI and NO (B17, D07).
EU_EEA = frozenset(
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO "
    "SK SI ES SE IS LI NO".split()
)

#: The plan allows at most three email addresses per subject.
MAX_EMAILS = 3

#: What an agent sees instead of the name or an address.
REDACTED = "<redacted>"

_LOCAL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _transaction(conn):
    """Use the caller's transaction, or open one for this operation."""
    if getattr(conn, "in_transaction", False):
        yield conn
        return
    with db.transaction(conn):
        yield conn


def _text(value, name: str) -> str:
    """Return a stripped, non-empty string or raise ``UsageError``."""
    if not isinstance(value, str) or not value.strip():
        raise UsageError(f"{name} is required")
    return value.strip()


def _country(value) -> str:
    """Validate and normalise an EU/EEA country code (B17, D07)."""
    if not isinstance(value, str):
        raise UsageError("country must be a two-letter EU/EEA code")
    code = value.strip().upper()
    if code not in EU_EEA:
        raise UsageError(f"country {value!r} is not an EU/EEA state")
    return code


def _valid_email(value: str) -> bool:
    """True for a syntactically usable ``local@domain.tld`` address."""
    if not isinstance(value, str) or not value or len(value) > 254:
        return False
    if value.count("@") != 1:
        return False
    local, domain = value.split("@")
    if not local or len(local) > 64:
        return False
    if not _LOCAL_RE.fullmatch(local):
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    return all(_DOMAIN_LABEL_RE.fullmatch(label) for label in labels)


def _emails(values) -> list[str]:
    """Validate the 1-3 email addresses, preserving their spelling."""
    if isinstance(values, str):
        values = [values]
    try:
        items = list(values)
    except TypeError:
        raise UsageError("emails must be a list of addresses") from None

    if not 1 <= len(items) <= MAX_EMAILS:
        raise UsageError(
            f"a subject needs between 1 and {MAX_EMAILS} email addresses"
        )

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, str):
            raise UsageError("each email address must be a string")
        value = raw.strip()
        if not _valid_email(value):
            raise UsageError(f"not a valid email address: {raw!r}")
        key = value.casefold()
        if key in seen:
            raise UsageError(f"duplicate email address: {value}")
        seen.add(key)
        cleaned.append(value)
    return cleaned


def _name_variants(values) -> list[str]:
    """Validate optional name variants, dropping duplicates and blanks."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    try:
        items = list(values)
    except TypeError:
        raise UsageError("name_variants must be a list of names") from None

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, str):
            raise UsageError("each name variant must be a string")
        value = raw.strip()
        if not value:
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(value)
    return cleaned


def _connect():
    """Open and migrate the database for one CLI command."""
    conn = db.connect()
    db.migrate(conn)
    return conn


def _agent_mode() -> bool:
    """Redaction fails closed: agent mode unless a person can be at a terminal."""
    return not safety.person_possible()


def _email_values(conn, subject_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT value FROM subject_identifiers "
        "WHERE subject_id = ? AND kind = 'email' ORDER BY id",
        (subject_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _subject_dict(conn, row, *, agent: bool) -> dict:
    """Build the JSON-safe representation of one subject row."""
    emails = _email_values(conn, int(row["id"]))
    data = {
        "id": int(row["id"]),
        "label": row["label"],
        "country": row["country"],
        "language": row["language"],
        "mandate": row["mandate"],
        "active": bool(row["active"]),
        "email_count": len(emails),
    }
    if agent:
        data["full_name"] = REDACTED
        data["emails"] = [REDACTED] * len(emails)
    else:
        data["full_name"] = row["full_name"]
        data["emails"] = emails
    return data


# ---------------------------------------------------------------------------
# Library interface
# ---------------------------------------------------------------------------


def add(
    conn,
    label,
    full_name,
    country,
    emails: list[str],
    language="en",
    name_variants=(),
) -> int:
    """Register one data subject and return its ``subjects.id``.

    The country must be an EU/EEA state, there must be one to three valid
    email addresses and the mandate is always ``self`` (D27).  Emails become
    ``subject_identifiers`` rows with ``send_policy='always'``; optional name
    variants are stored the same way with ``kind='name_variant'``.
    """
    label = _text(label, "label")
    full_name = _text(full_name, "full name")
    country_code = _country(country)
    email_values = _emails(emails)
    variants = _name_variants(name_variants)

    if not isinstance(language, str) or not language.strip():
        language = "en"
    else:
        language = language.strip()

    now = util.utcnow_iso()
    with _transaction(conn):
        try:
            cursor = conn.execute(
                "INSERT INTO subjects (label, full_name, country, language, "
                "mandate, active, created_at) VALUES (?, ?, ?, ?, 'self', 1, ?)",
                (label, full_name, country_code, language, now),
            )
        except sqlite3.IntegrityError as exc:
            raise UsageError(f"subject label already exists: {label}") from exc
        subject_id = int(cursor.lastrowid)

        for value in email_values:
            conn.execute(
                "INSERT INTO subject_identifiers (subject_id, kind, value, "
                "send_policy) VALUES (?, 'email', ?, 'always')",
                (subject_id, value),
            )
        for value in variants:
            conn.execute(
                "INSERT INTO subject_identifiers (subject_id, kind, value, "
                "send_policy) VALUES (?, 'name_variant', ?, 'always')",
                (subject_id, value),
            )

    logger.info("subject %s registered (id %s)", label, subject_id)
    return subject_id


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def cmd_add(args) -> dict:
    """Human-only: register the person the program acts for."""
    from . import cli

    if not cli._wants_json(args):
        print(
            "This program acts only for the person named here, with their own "
            "mailbox. You confirm you are that person."
        )
    safety.require_human("subject add", "I AM THIS PERSON")

    conn = _connect()
    try:
        subject_id = add(
            conn,
            args.label,
            args.name,
            args.country,
            args.email,
            getattr(args, "language", "en") or "en",
        )
        row = conn.execute(
            "SELECT * FROM subjects WHERE id = ?", (subject_id,)
        ).fetchone()
        data = {"subject": _subject_dict(conn, row, agent=_agent_mode())}
    finally:
        conn.close()

    if not cli._wants_json(args):
        print(f"subject: {data['subject']['label']} ({data['subject']['country']})")
        print(f"emails: {data['subject']['email_count']}")
    return data


def cmd_list(args) -> dict:
    """List subjects.  An agent sees no names or addresses."""
    from . import cli

    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM subjects ORDER BY label").fetchall()
        agent = _agent_mode()
        subjects = [_subject_dict(conn, row, agent=agent) for row in rows]
    finally:
        conn.close()

    data = {"subjects": subjects, "count": len(subjects)}
    if not cli._wants_json(args):
        for subject in subjects:
            print(
                f"{subject['label']}\t{subject['country']}\t"
                f"{subject['email_count']} email(s)\t{subject['full_name']}"
            )
    return data


def cmd_show(args) -> dict:
    """Show one subject.  An agent sees ``<redacted>`` for private values."""
    from . import cli

    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM subjects WHERE label = ?", (args.label,)
        ).fetchone()
        if row is None:
            raise UsageError(f"subject not found: {args.label}")
        agent = _agent_mode()
        subject = _subject_dict(conn, row, agent=agent)
    finally:
        conn.close()

    data = {"subject": subject}
    if not cli._wants_json(args):
        print(f"label: {subject['label']}")
        print(f"name: {subject['full_name']}")
        print(f"country: {subject['country']}")
        print(f"language: {subject['language']}")
        print(f"emails: {subject['email_count']}")
        if not agent:
            for value in subject["emails"]:
                print(f"email: {value}")
    return data


def register(subparsers) -> None:
    """Register the ``subject`` command group (PLAN.md WP05a)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "subject", help="register and inspect the data subject", parents=[common]
    )
    subparsers_subject = parser.add_subparsers(
        dest="subject_command", metavar="SUBCOMMAND"
    )

    add_parser = subparsers_subject.add_parser(
        "add", help="register the person this program acts for (human only)",
        parents=[common],
    )
    add_parser.add_argument("--label", metavar="L", required=True)
    add_parser.add_argument("--name", metavar="NAME", required=True)
    add_parser.add_argument("--country", metavar="CC", required=True)
    add_parser.add_argument(
        "--email", metavar="ADDR", action="append", required=True,
        help="an email address of the subject (repeatable, up to three)",
    )
    add_parser.add_argument("--language", metavar="xx", default="en")
    add_parser.set_defaults(func=cmd_add, command="subject add")

    list_parser = subparsers_subject.add_parser(
        "list", help="list subjects", parents=[common]
    )
    list_parser.set_defaults(func=cmd_list, command="subject list")

    show_parser = subparsers_subject.add_parser(
        "show", help="show one subject", parents=[common]
    )
    show_parser.add_argument("label", metavar="LABEL")
    show_parser.set_defaults(func=cmd_show, command="subject show")


__all__ = [
    "EU_EEA",
    "MAX_EMAILS",
    "REDACTED",
    "add",
    "register",
]
