"""The consent screen, the consent pin and revocation (PLAN.md WP05b).

Consent is the human's answer to one question: may this program send letters
from the person's own mailbox, to the brokers listed on the screen, with the
identifiers shown?  The screen is built by :func:`build_summary`; the answer is
recorded by the ``consent`` command after the human types ``SEND <n>``.

The answer is *pinned*: the ``consents`` row stores the SHA-256 of the raw
``safety.toml`` bytes and ``config.consent_sha256(cfg)`` (the ``[mail]`` and
``[scope]`` tables).  :func:`valid` is true only while both still match, so
editing the rules or moving the mailbox blocks sending until a new consent
(D21, B4).  Revoking is always allowed, including for an agent: stopping sends
is the safe direction.  Revocation marks *every* non-revoked consent of the
subject, so an older row that still matched cannot silently become valid again
(N12).
"""

from __future__ import annotations

import contextlib
import logging
import math

from . import brokers, config, db, receipts, safety as safety_rules, util
from .errors import UsageError

logger = logging.getLogger(__name__)

#: Third-party identifiers stored in ``consents.third_parties_json``.  These
#: are the stable names later code checks (WP19 looks for ``hibp``); the
#: human-readable strings live in :func:`build_summary`.
BASE_THIRD_PARTIES = ("cloudflare-dns", "google-dns", "github-raw")

#: Numeric safety values shown on the consent screen.
CAP_KEYS = (
    "max_new_requests_per_day",
    "max_messages_per_day",
    "min_seconds_between_messages",
    "max_messages_per_broker_per_week",
    "max_identifiers_per_letter",
)

#: What the program never sends.  Fixed text, not configuration.
WHAT_IS_NEVER_SENT = [
    "your mailbox password or any other secret",
    "copies of identity documents or passport scans",
    "your email addresses to brokers that only offer a web form",
    "anything to a broker outside the scope rules shown on this screen "
    "(brokers you add yourself later with `brokers include`, `brokers add` "
    "or `brokers import` are covered by this consent; a broker you include "
    "or add needs a country, `--country <CC>`, to become eligible)",
]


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


def _connect():
    """Open and migrate the database for one CLI command."""
    conn = db.connect()
    db.migrate(conn)
    return conn


def _safety_values(safety):
    """Return the safety values from a dict, a module, or ``None``."""
    if safety is None:
        return safety_rules.load_safety()
    if isinstance(safety, dict):
        return safety
    loader = getattr(safety, "load_safety", None)
    if callable(loader):
        return loader()
    return dict(safety)


def _scope_flag(cfg, key: str) -> bool:
    scope = cfg.get("scope") if isinstance(cfg, dict) else None
    return bool((scope or {}).get(key, False))


def _subject_row(conn, label=None):
    """Resolve the subject row named *label*, or the only subject."""
    if label:
        row = conn.execute(
            "SELECT * FROM subjects WHERE label = ?", (label,)
        ).fetchone()
        if row is None:
            raise UsageError(f"subject not found: {label}")
        return row

    rows = conn.execute("SELECT * FROM subjects ORDER BY label").fetchall()
    if not rows:
        raise UsageError(
            "no subject yet: the person adds one with `subject add` in their own "
            "terminal; do not retry"
        )
    if len(rows) > 1:
        labels = ", ".join(str(item["label"]) for item in rows)
        raise UsageError(f"more than one subject ({labels}); pass --subject LABEL")
    return rows[0]


def _email_values(conn, subject_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT value FROM subject_identifiers "
        "WHERE subject_id = ? AND kind = 'email' ORDER BY id",
        (subject_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _third_party_ids(cfg) -> list[str]:
    """Stable third-party names for ``consents.third_parties_json``."""
    values = list(BASE_THIRD_PARTIES)
    routine = cfg.get("routine") if isinstance(cfg, dict) else None
    if (routine or {}).get("breach_source") == "hibp":
        values.append("hibp")
    return values


def _third_party_text(cfg) -> list[str]:
    """The human-readable third-party list shown before consenting."""
    values = [
        "your mail provider (SMTP/IMAP)",
        "cloudflare-dns (DoH lookups of broker domains only)",
        "google-dns (same)",
        "raw.githubusercontent.com (list refresh)",
    ]
    routine = cfg.get("routine") if isinstance(cfg, dict) else None
    if (routine or {}).get("breach_source") == "hibp":
        values.append("haveibeenpwned.com (your email addresses)")
    return values


def _has_form(conn, broker_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM broker_contacts WHERE broker_id = ? "
        "AND kind = 'form_url' AND status = 'active' LIMIT 1",
        (broker_id,),
    ).fetchone()
    return row is not None


def _receipt_meta(summary: dict, summary_sha256: str) -> dict:
    """The receipt copy of the screen: no identifier values, no from address."""
    meta = {
        key: value
        for key, value in summary.items()
        if key != "identifier_values"
    }
    mail_server = str(meta.get("mail_server", ""))
    if ", from " in mail_server:
        meta["mail_server"] = mail_server.split(", from ", 1)[0]
    meta["summary_sha256"] = summary_sha256
    return meta


# ---------------------------------------------------------------------------
# Library interface
# ---------------------------------------------------------------------------


def build_summary(conn, subject_id, cfg, safety=None) -> dict:
    """Build the exact facts the human sees before giving consent.

    ``safety`` may be the loaded safety dict or the safety module; ``None``
    loads ``$BR_HOME/safety.toml``.  The returned dict carries personal values
    in ``identifier_values``; callers that store it outside the local database
    remove that key and the ``from`` part of ``mail_server`` first.
    """
    row = conn.execute(
        "SELECT * FROM subjects WHERE id = ?", (subject_id,)
    ).fetchone()
    if row is None:
        raise UsageError(f"subject not found: {subject_id}")

    values = _safety_values(safety)
    emails = _email_values(conn, int(row["id"]))

    scope = brokers.scope_summary(conn, cfg)
    # A bad ``only`` id is shown on the screen; ``record`` and ``cmd_consent`` refuse.
    eligible = [] if scope["only_errors"] else brokers.eligible_brokers(conn, cfg)
    with_email = 0
    form_only = 0
    for broker in eligible:
        if brokers.pick_contact(conn, broker["id"]) is not None:
            with_email += 1
        elif _has_form(conn, broker["id"]):
            form_only += 1

    max_new = int(values.get("max_new_requests_per_day", 0) or 0)
    if max_new > 0:
        first_days = int(math.ceil(with_email / max_new))
    else:
        first_days = with_email

    mail = cfg.get("mail", {})
    mail_server = (
        f"{mail.get('smtp_host', '')}:{mail.get('smtp_port', '')} "
        f"({mail.get('smtp_security', '')}), "
        f"from {mail.get('from_address', '')}"
    )

    return {
        "subject_label": row["label"],
        "identifiers_sent": [
            "full name",
            f"{len(emails)} email address" + ("" if len(emails) == 1 else "es"),
        ],
        "identifier_values": [row["full_name"], *emails],
        "brokers_in_scope": len(eligible),
        "brokers_with_email": with_email,
        "brokers_form_only": form_only,
        "first_days_estimate": first_days,
        "caps": {key: values.get(key) for key in CAP_KEYS if key in values},
        "mail_server": mail_server,
        "scope_flags": {
            "include_unknown": _scope_flag(cfg, "include_unknown"),
            "include_non_eu": _scope_flag(cfg, "include_non_eu"),
            "international": _scope_flag(cfg, "international"),
            "only": list(brokers._scope_only(cfg)),
        },
        "scope_groups": scope["groups"],
        "unclassified_ids": list(scope["unclassified_ids"]),
        "only_errors": list(scope["only_errors"]),
        "open_cases_paused": [
            {"case": str(row["ref"]), "broker_id": str(row["broker_id"])}
            for row in brokers.open_cases_out_of_scope(conn, cfg)
        ],
        "config_sha256": config.consent_sha256(cfg),
        "unseen_erasure_letters": (
            "drafted for you to release"
            if (cfg.get("routine") or {}).get("draft_erasure_on_silence", False)
            else "sent automatically"),
        "third_parties": _third_party_text(cfg),
        "what_is_never_sent": list(WHAT_IS_NEVER_SENT),
        "safety_sha256": safety_rules.safety_sha256(),
    }


def _refuse_only_errors(summary: dict) -> None:
    errors = summary.get("only_errors") or []
    if errors:
        raise UsageError(
            "consent refused until config.toml [scope] only is fixed: "
            + " ".join(errors)
        )


def record(conn, subject_id, summary: dict, cfg) -> dict:
    """Store one consent row and its receipt, returning their identifiers."""
    _refuse_only_errors(summary)
    summary_json = util.canonical_json(summary)
    summary_sha256 = util.sha256_hex(summary_json.encode("utf-8"))
    granted_at = util.utcnow_iso()

    with _transaction(conn):
        cursor = conn.execute(
            "INSERT INTO consents (subject_id, granted_at, safety_sha256, "
            "config_sha256, summary_json, summary_sha256, third_parties_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                subject_id,
                granted_at,
                summary["safety_sha256"],
                summary["config_sha256"],
                summary_json,
                summary_sha256,
                util.canonical_json(_third_party_ids(cfg)),
            ),
        )
        consent_id = int(cursor.lastrowid)

        meta = _receipt_meta(summary, summary_sha256)
        receipt_seq = receipts.store(
            conn,
            "consent",
            None,
            meta,
            ref_table="consents",
            ref_id=consent_id,
        )

    logger.info("consent %s recorded for subject %s", consent_id, subject_id)
    return {
        "consent_id": consent_id,
        "granted_at": granted_at,
        "summary_sha256": summary_sha256,
        "receipt_seq": receipt_seq,
    }


def valid(conn, subject_id, cfg) -> tuple[bool, str]:
    """Return ``(True, "")`` only for a live consent matching both pins.

    A consent is live while ``revoked_at`` is NULL.  It stops matching when
    ``safety.toml`` bytes change or when the ``[mail]``/``[scope]`` values of
    ``config.toml`` change; editing a comment or ``[routine]`` does not count
    (D21, B4).  The reason is the text shown to the human and used in warnings.
    """
    rows = conn.execute(
        "SELECT safety_sha256, config_sha256, revoked_at FROM consents "
        "WHERE subject_id = ? ORDER BY id",
        (subject_id,),
    ).fetchall()

    if not rows:
        return False, "no consent"

    live = [row for row in rows if row["revoked_at"] is None]
    if not live:
        return False, "consent revoked"

    current_safety = safety_rules.safety_sha256()
    current_config = config.consent_sha256(cfg)

    for row in live:
        if (
            row["safety_sha256"] == current_safety
            and row["config_sha256"] == current_config
        ):
            return True, ""

    if any(row["safety_sha256"] != current_safety for row in live):
        return False, "safety.toml changed since consent"
    return False, "config.toml [mail]/[scope]/draft_erasure_on_silence changed since consent"


def revoke(conn, subject_id, when=None) -> int:
    """Mark every non-revoked consent of *subject_id* as revoked (N12)."""
    stamp = util.utcnow_iso() if when is None else when
    with _transaction(conn):
        cursor = conn.execute(
            "UPDATE consents SET revoked_at = ? "
            "WHERE subject_id = ? AND revoked_at IS NULL",
            (stamp, subject_id),
        )
        return int(cursor.rowcount)


# ---------------------------------------------------------------------------
# Readable screen
# ---------------------------------------------------------------------------


def _print_summary(summary: dict) -> None:
    print(f"subject: {summary['subject_label']}")
    print("identifiers sent: " + ", ".join(summary["identifiers_sent"]))
    for value in summary["identifier_values"]:
        print(f"  {value}")
    print(f"brokers in scope: {summary['brokers_in_scope']}")
    print(
        "  (this count can grow when you add brokers with `brokers include`, "
        "`brokers add` or `brokers import`; this consent covers them; a broker "
        "you include or add needs a country, `--country <CC>`, to become eligible)"
    )
    print(f"brokers with an email address: {summary['brokers_with_email']}")
    print(f"brokers with a web form only: {summary['brokers_form_only']}")
    print(f"first days estimate: {summary['first_days_estimate']}")
    print("caps:")
    for key, value in summary["caps"].items():
        print(f"  {key}: {value}")
    print(f"mail server: {summary['mail_server']}")
    scope = summary["scope_flags"]
    print(
        "scope: include_unknown="
        f"{str(scope['include_unknown']).lower()}, "
        f"include_non_eu={str(scope['include_non_eu']).lower()}, "
        f"international={str(scope['international']).lower()}, "
        f"only={','.join(scope['only']) or '(all)'}"
    )
    groups = summary["scope_groups"]
    print(
        f"  eu brokers: {groups['eu']}, "
        f"international brokers: {groups['international']}"
    )
    for line in brokers.unclassified_lines(summary.get("unclassified_ids")):
        print(f"  {line}")
    for message in summary.get("only_errors") or []:
        print(f"ONLY ERROR: {message}")
    for item in summary.get("open_cases_paused") or []:
        print(f"OPEN CASE PAUSED: {item['case']} ({item['broker_id']}) is outside this scope; "
              "nothing is sent to it until the broker is back in scope; "
              f"cases resume {item['case']} while it is still out of scope is paused again "
              f"on the next run; to close: cases close {item['case']} --reason TEXT")
    print("unseen erasure letters: "
          f"{summary.get('unseen_erasure_letters', 'sent automatically')}")
    print("third parties:")
    for value in summary["third_parties"]:
        print(f"  {value}")
    print("never sent:")
    for value in summary["what_is_never_sent"]:
        print(f"  {value}")


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def cmd_consent(args) -> dict:
    """Human-only: show the screen, ask for ``SEND <n>``, record the consent."""
    from . import cli

    safety_rules.refuse_unless_person_possible("consent")
    conn = _connect()
    try:
        cfg = config.load_config()
        summary = build_summary(
            conn,
            _subject_row(conn, getattr(args, "subject", None))["id"],
            cfg,
            safety_rules.load_safety(),
        )
        if not cli._wants_json(args):
            _print_summary(summary)
        _refuse_only_errors(summary)

        safety_rules.require_human(
            "consent", f"SEND {summary['brokers_with_email']}"
        )

        subject = _subject_row(conn, getattr(args, "subject", None))
        data = record(conn, int(subject["id"]), summary, cfg)
        data["subject_label"] = subject["label"]
        data["brokers_with_email"] = summary["brokers_with_email"]
    finally:
        conn.close()

    if not cli._wants_json(args):
        print(
            f"consent recorded for {data['subject_label']} "
            f"({data['brokers_with_email']} broker(s) with email)"
        )
    return data


def cmd_revoke(args) -> dict:
    """Revoke every live consent of one subject.  Always allowed."""
    from . import cli

    conn = _connect()
    try:
        subject = _subject_row(conn, getattr(args, "subject", None))
        count = revoke(conn, int(subject["id"]))
        data = {
            "subject_label": subject["label"],
            "revoked": count,
            "revoked_at": util.utcnow_iso(),
        }
    finally:
        conn.close()

    if not cli._wants_json(args):
        print(f"revoked {data['revoked']} consent(s) for {data['subject_label']}")
    return data


def register(subparsers) -> None:
    """Register ``consent`` and ``consent revoke`` (PLAN.md WP05b)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "consent", help="show the consent screen and record consent (human only)",
        parents=[common],
    )
    parser.add_argument(
        "--subject", metavar="LABEL", default=None,
        help="subject label (default: the only subject)",
    )
    parser.set_defaults(func=cmd_consent, command="consent")

    subparsers_consent = parser.add_subparsers(
        dest="consent_command", metavar="SUBCOMMAND"
    )
    revoke_parser = subparsers_consent.add_parser(
        "revoke", help="revoke every live consent of a subject", parents=[common]
    )
    revoke_parser.add_argument(
        "--subject", metavar="LABEL", default=None,
        help="subject label (default: the only subject)",
    )
    revoke_parser.set_defaults(func=cmd_revoke, command="consent revoke")

    if _status_provider not in cli.status_providers:
        cli.status_providers.append(_status_provider)


# ---------------------------------------------------------------------------
# ``status`` provider
# ---------------------------------------------------------------------------


def _status_provider() -> dict:
    """Return the subject count and consent validity per subject (WP05)."""
    try:
        if not db.default_path().is_file():
            return {"subjects": 0, "consents": {}}
        conn = db.connect()
    except Exception:
        return {"subjects": 0, "consents": {}}

    try:
        try:
            rows = conn.execute("SELECT * FROM subjects ORDER BY label").fetchall()
        except Exception:
            return {"subjects": 0, "consents": {}}

        try:
            cfg = config.load_config()
        except Exception:
            cfg = None

        consents: dict[str, dict] = {}
        for row in rows:
            if cfg is None:
                consents[row["label"]] = {
                    "valid": False,
                    "reason": "config.toml missing or invalid",
                }
                continue
            try:
                ok, reason = valid(conn, int(row["id"]), cfg)
            except Exception as exc:
                ok, reason = False, util.redact(str(exc))
            consents[row["label"]] = {"valid": ok, "reason": reason}
        return {"subjects": len(rows), "consents": consents}
    finally:
        conn.close()


__all__ = [
    "BASE_THIRD_PARTIES",
    "CAP_KEYS",
    "WHAT_IS_NEVER_SENT",
    "build_summary",
    "record",
    "register",
    "revoke",
    "valid",
]
