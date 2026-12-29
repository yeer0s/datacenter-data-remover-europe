"""Complaint packs for the data protection authority (PLAN.md WP15b).

For each case in the stage ``escalation_ready`` this module prepares a folder the
human files with the authority of the subject's habitual residence (D18).  The
program never sends the complaint and never opens the authority's site (R15).
The text states facts only: it never says that the broker broke the law.

A pack is built once per (case, reason).  Every file is written with
:func:`util.atomic_write`; the database rows are written only after the files.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import re
import string
from pathlib import Path

from . import authorities, db, drafting, followup, paths, receipts, routine, safety, util
from .errors import BrError, UsageError

logger = logging.getLogger(__name__)

#: ``cases.stage_reason`` values that map to a complaint reason; anything else is ``other``.
REASONS = ("silence_access", "silence_erasure", "refusal", "id_wall", "other")

_KIND_LABEL = {
    "en": {"access": "access request", "erasure_objection": "erasure and objection request",
           "reminder": "reminder", "id_wall_reply": "reply to a request for identification",
           "readdress": "request re-sent to a new address", "objection_dm": "objection to direct marketing",
           "withdraw_consent": "withdrawal of consent"},
    "pt": {"access": "pedido de acesso", "erasure_objection": "pedido de apagamento e oposição",
           "reminder": "lembrete", "id_wall_reply": "resposta a um pedido de identificação",
           "readdress": "pedido reenviado para outro endereço",
           "objection_dm": "oposição ao marketing direto", "withdraw_consent": "retirada do consentimento"},
}

_FACT = {
    "en": {
        "sent": "{date}: I sent this to {to}: {kind} (reference {ref}).",
        "reply": "{date}: a reply was received{ref}; it was recorded as: {cls}.",
        "unclassified": "not yet classified",
        "deadline": "The time limit for {ref} ({kind}) ended on {due}; {outcome}.",
        "deadline_ahead": "The time limit for {ref} ({kind}) was set for {due}; {outcome}.",
        "met": "a reply was recorded in time",
        "missed": "no substantive reply had been recorded by that date",
        "answered_late": "no substantive reply had been recorded by that date; "
                         "a reply came late, on {reply}",
        "before_resend": "a reply to the request this letter repeats was recorded on {reply}, "
                         "before this letter was re-sent",
        "open": "the time limit had not yet been closed",
        "cancelled": "the time limit was cancelled",
        "extended": "the broker gave notice in time that it needed longer; the extended time limit is listed separately",
        "paused_line": "The time limit for {ref} ({kind}) has been suspended since {since}, "
                       "because the broker asked for identification; it has neither ended nor been missed.",
        # R45 (rule 2, the owner's choice): a date a pause or a web form changed (confirmed or not, every row of the
        # chain): the text states no date and never says it was missed, ended with no reply or was answered late
        "deadline_changed": "The time limit for {ref} ({kind}): {outcome}.",
        "date_changed": "its response date is not stated here, because it was changed by a pause or a web form",
        "none": "No facts are recorded for this case.",
    },
    "pt": {
        "sent": "{date}: enviei para {to}: {kind} (referência {ref}).",
        "reply": "{date}: foi recebida uma resposta{ref}; ficou registada como: {cls}.",
        "unclassified": "ainda sem classificação",
        "deadline": "O prazo do pedido {ref} ({kind}) terminou em {due}; {outcome}.",
        "deadline_ahead": "O prazo do pedido {ref} ({kind}) estava fixado para {due}; {outcome}.",
        "met": "foi registada uma resposta dentro do prazo",
        "missed": "não estava registada nenhuma resposta substancial nessa data",
        "answered_late": "não estava registada nenhuma resposta substancial nessa data; "
                         "chegou uma resposta tardia, em {reply}",
        "before_resend": "foi registada uma resposta ao pedido que esta carta repete, em {reply}, "
                         "antes de esta carta ser reenviada",
        "open": "o prazo ainda não tinha sido encerrado",
        "cancelled": "o prazo foi cancelado",
        "extended": "a entidade comunicou a tempo que precisava de mais tempo; o prazo prorrogado consta separadamente",
        "paused_line": "O prazo do pedido {ref} ({kind}) está suspenso desde {since}, porque a entidade "
                       "pediu identificação; não terminou nem foi ultrapassado.",
        "deadline_changed": "O prazo do pedido {ref} ({kind}): {outcome}.",
        "date_changed": "a data de resposta não é indicada aqui, porque foi alterada por uma suspensão ou por um "
                        "formulário web",
        "none": "Não há factos registados para este caso.",
    },
}

_DEADLINE_LABEL = {
    "en": {"statutory_response": "one month", "extended_response": "extended", "reminder_window": "after the reminder",
           "rescan_due": "re-check"},
    "pt": {"statutory_response": "um mês", "extended_response": "prorrogado",
           "reminder_window": "após o lembrete", "rescan_due": "nova verificação"},
}


@contextlib.contextmanager
def _transaction(conn):
    """Use the caller's transaction, or open one for this operation."""
    if getattr(conn, "in_transaction", False):
        yield conn
        return
    with db.transaction(conn):
        yield conn


# ---------------------------------------------------------------------------
# Gathering the facts of a case
# ---------------------------------------------------------------------------


def _reason(case) -> str:
    reason = str(case["stage_reason"] or "")
    return reason if reason in REASONS else "other"


def _subject_email(conn, subject_id) -> str:
    row = conn.execute(
        "SELECT value FROM subject_identifiers WHERE subject_id = ? AND kind = 'email' "
        "AND send_policy = 'always' ORDER BY id LIMIT 1", (subject_id,)).fetchone()
    return "" if row is None else str(row["value"])


def _sent_requests(conn, case_id) -> list:
    return conn.execute(
        "SELECT r.*, c.value AS contact_value FROM requests r "
        "LEFT JOIN broker_contacts c ON c.id = r.contact_id "
        "WHERE r.case_id = ? AND r.sent_at IS NOT NULL ORDER BY r.id", (case_id,)).fetchall()


def _request_date(request):
    return routine._local_date(request["sent_at"]) or routine._local_date(request["receipt_date"])


def _replies(conn, case_id) -> list:
    return conn.execute(
        "SELECT m.*, r.ref AS request_ref FROM messages m LEFT JOIN requests r ON r.id = m.request_id "
        "WHERE m.case_id = ? AND m.direction = 'in' AND m.dry_run = 0 "
        "AND IFNULL(m.classification, '') != 'self_copy' ORDER BY m.id", (case_id,)).fetchall()


def _deadlines(conn, case_id) -> list:
    return conn.execute(
        "SELECT d.*, r.ref AS request_ref FROM deadlines d LEFT JOIN requests r ON r.id = d.request_id "
        "WHERE d.case_id = ? ORDER BY d.id", (case_id,)).fetchall()


def _contacts(requests) -> list[str]:
    seen: list[str] = []
    for request in requests:
        value = request["contact_value"]
        if value and value not in seen:
            seen.append(str(value))
    return seen


def _reply_before_resend(conn, deadline):
    """The local day of the first substantive reply recorded before a readdress letter left, for its response row.

    Wording only: the readdress letter keeps its date, and nothing here holds back a letter, a reminder or a pack.
    """
    if deadline["request_id"] is None or deadline["kind"] not in ("statutory_response", "extended_response"):
        return None
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (deadline["request_id"],)).fetchone()
    if request is None or request["kind"] != "readdress" or not request["sent_at"]:
        return None
    root = followup._chain_root(conn, request)
    if root is None or int(root["id"]) == int(request["id"]):
        return None
    days = sorted(day for day in (routine._local_date(at) for at in followup._substantive_replies(
        conn, int(request["case_id"]), root) if followup._arrived_before(at, request["sent_at"])) if day is not None)
    return days[0] if days else None


def _chain_date_changed(conn, deadline) -> bool:
    """R45 (rule 2): is *deadline* a row of a request whose chain date a pause or a web form changed?  The request of the
    row (a reminder's window row reads its reminder), its chain root (``followup._chain_root``), and
    ``followup.date_changed`` of that root: confirmed or not, every row of the chain, superseded and cancelled ones
    included.  A re-check row (``rescan_due``) and a row with no request are not."""
    if deadline["kind"] == "rescan_due" or deadline["request_id"] is None:
        return False
    request = conn.execute("SELECT * FROM requests WHERE id = ?", (int(deadline["request_id"]),)).fetchone()
    if request is None:
        return False
    return followup.date_changed(conn, followup._chain_root(conn, request) or request)


def _outcome(conn, deadline, today=None):
    """``(outcome, reply_day)`` of a deadline as a pack states it: ``followup.deadline_outcome``, except that every row of
    a request whose date a pause or a web form changed (``_chain_date_changed``) is ``date_changed``, whatever its status
    and whether a person confirmed it or not (R45, rule 2, the owner's choice; it replaces R44d's ``not_confirmed``):
    the pack then states that its response date is not stated, and never that it was missed, ended with no reply or was
    answered late.  The text and the timeline read it here, so they never disagree.  The pack itself is not held, and
    nothing else reads this: the date arithmetic and the confirmation gate are unchanged."""
    if _chain_date_changed(conn, deadline):
        return "date_changed", None
    return followup.deadline_outcome(conn, deadline, today)


def _facts(conn, case, requests, lang: str, today=None) -> str:
    """The dated list of facts, in date order, in the language of the complaint."""
    words = _FACT[lang]
    dated = []
    for request in requests:
        day = _request_date(request)
        label = _KIND_LABEL[lang].get(str(request["kind"]), str(request["kind"]))
        dated.append((day.isoformat() if day else "", 0, words["sent"].format(
            date=drafting.format_date(day, lang) if day else "?", kind=label, ref=request["ref"],
            to=request["contact_value"] or "?")))
    for reply in _replies(conn, int(case["id"])):
        day = routine._local_date(reply["received_at"])
        ref = f" ({reply['request_ref']})" if reply["request_ref"] else ""
        dated.append((day.isoformat() if day else "", 1, words["reply"].format(
            date=drafting.format_date(day, lang) if day else "?", ref=ref,
            cls=reply["classification"] or words["unclassified"])))
    for deadline in _deadlines(conn, int(case["id"])):
        if deadline["kind"] == "rescan_due":
            continue
        due = routine._local_date(deadline["due_date"])
        status, reply_day = _outcome(conn, deadline, today)
        outcome = words.get(status, status).format(
            reply=drafting.format_date(reply_day, lang) if reply_day else "?")
        before = _reply_before_resend(conn, deadline)
        if before is not None and status in ("met", "missed", "answered_late"):
            outcome += "; " + words["before_resend"].format(reply=drafting.format_date(before, lang))
        kind = _DEADLINE_LABEL[lang].get(str(deadline["kind"]), str(deadline["kind"]))
        if status == "date_changed":
            # R45 (rule 2): no date in the line; it is placed by the first day of the time limit, which is a fact
            dated.append((str(deadline["start_date"] or ""), 2, words["deadline_changed"].format(
                ref=deadline["request_ref"] or str(case["ref"]), kind=kind, outcome=outcome)))
            continue
        if status == "paused":
            since = routine._local_date(deadline["paused_from"])
            dated.append((str(deadline["due_date"]), 2, words["paused_line"].format(
                ref=deadline["request_ref"] or str(case["ref"]), kind=kind,
                since=drafting.format_date(since, lang) if since else str(deadline["paused_from"]))))
            continue
        # No text says a limit "ended" on a date after today, whatever its outcome (FIX71, FIX83).
        ahead = due is not None and due > (today or util.today_local())
        dated.append((str(deadline["due_date"]), 2, words["deadline_ahead" if ahead else "deadline"].format(
            ref=deadline["request_ref"] or str(case["ref"]), kind=kind,
            due=drafting.format_date(due, lang) if due else str(deadline["due_date"]), outcome=outcome)))
    dated.sort(key=lambda item: (item[0], item[1]))
    if not dated:
        return words["none"]
    return "\n".join(f"- {line}" for _day, _order, line in dated)


def _timeline_csv(conn, case, requests, today=None) -> str:
    rows = []
    for request in requests:
        day = _request_date(request)
        rows.append((day.isoformat() if day else "", 0, "out", str(request["kind"]), str(request["ref"]), "",
                     f"to {request['contact_value'] or '?'}; state {request['state']}"))
    for reply in _replies(conn, int(case["id"])):
        day = routine._local_date(reply["received_at"])
        rows.append((day.isoformat() if day else "", 1, "in", "reply", str(reply["request_ref"] or ""),
                     str(reply["classification"] or ""), str(reply["excerpt"] or "")))
    for deadline in _deadlines(conn, int(case["id"])):
        status = _outcome(conn, deadline, today)[0]
        if status == "date_changed":  # R45 (rule 2): the response date is not stated; the row stands at its first day
            rows.append((str(deadline["start_date"] or ""), 2, "deadline", str(deadline["kind"]),
                         str(deadline["request_ref"] or ""), "",
                         "response date not stated: changed by a pause or a web form; date_changed"))
            continue
        rows.append((str(deadline["due_date"]), 2, "deadline", str(deadline["kind"]),
                     str(deadline["request_ref"] or ""), "", f"due {deadline['due_date']}; {status}"))
    rows.sort(key=lambda item: (item[0], item[1]))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["date", "direction", "kind", "ref", "class", "detail"])
    for day, _order, direction, kind, ref, cls, detail in rows:
        writer.writerow([day, direction, kind, ref, cls, detail])
    return out.getvalue()


# ---------------------------------------------------------------------------
# The pack
# ---------------------------------------------------------------------------


def _complaint_language(conn, authority) -> str:
    """The authority's language when its template is approved, else English (B14)."""
    approved = drafting.approved_langs(conn)
    for lang in json.loads(authority["languages_json"]):
        if lang in approved and lang in _FACT and drafting._template_path(lang, "complaint").is_file():
            return lang
    return "en"


def _render_text(conn, case, authority, requests, subject, lang: str, today=None) -> str:
    template = drafting._template_path(lang, "complaint").read_text(encoding="utf-8")
    broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (case["broker_id"],)).fetchone()
    domains = ", ".join(json.loads(broker["domains_json"] or "[]"))
    values = {
        "full_name": subject["full_name"],
        "contact_email": _subject_email(conn, int(subject["id"])),
        "broker_name": broker["name"],
        "broker_domains": domains,
        "broker_address": "; ".join(_contacts(requests)) or "(no address on record)",
        "facts": _facts(conn, case, requests, lang, today),
        "authority_name": authority["name"],
        "today": drafting.format_date(today or util.today_local(), lang),
    }
    return string.Template(template).substitute(values)


def _readme(authority, lang: str, name: str) -> str:
    lines = [
        f"Complaint pack {name}",
        "",
        "This folder holds a complaint for the data protection authority and the evidence behind it.",
        "Note: the program did not file this complaint. You file it yourself.",
        "",
        f"Authority: {authority['name']} ({authority['acronym'] or authority['code']})",
        f"Where to file: {authority['complaint_url'] or authority['website']}",
        f"Postal address: {authority['postal_address'] or '(none on record)'}",
        "",
        "How to file:",
        "1. Read complaint.txt and timeline.csv. Check every fact against your own records.",
        "2. Your task: check the identifier mailboxes for broker replies before filing. A broker may have "
        "answered to one of your own addresses instead of the sending mailbox, which the program does not read.",
        "3. Open the complaint page above and paste or attach complaint.txt.",
        "4. When you file, attach the .eml files from the eml folder (the emails sent and received).",
        "5. Keep receipts_verify.txt: it shows that the evidence chain was intact when this pack was built.",
        "6. Then run: python -m brokerrights complaint mark-filed <REF> --authority-ref <the number you were given>",
    ]
    if lang != json.loads(authority["languages_json"])[0]:
        lines += [
            "",
            f"Language: complaint.txt is in English, not in the authority's language. The Portuguese text is "
            f"not approved yet. Whether {authority['acronym'] or 'the authority'} accepts English is not "
            "verified (B14); check this before you file.",
        ]
    return "\n".join(lines) + "\n"


def _verify_text(conn, eml_dir: Path) -> str:
    result = receipts.verify(conn)
    lines = [f"ok: {result['ok']}", f"rows: {result['rows']}", f"head: {result['head']}"]
    lines += [f"error: seq {e['seq']}: {e['problem']}" for e in result["errors"]]
    excerpt = (eml_dir / "chain_excerpt.json").read_text(encoding="utf-8")
    return "\n".join(lines) + "\n\nchain excerpt:\n" + excerpt + "\n"


def _index(pack: Path) -> bytes:
    files = [{"path": p.relative_to(pack).as_posix(), "sha256": util.sha256_hex(p.read_bytes())}
             for p in sorted(pack.rglob("*")) if p.is_file() and p.name != "index.json"]
    return (json.dumps({"files": files}, indent=2, sort_keys=True) + "\n").encode("utf-8")


def build_pack(conn, case, authority) -> Path:
    """Write the pack folder, then the ``complaints`` row, its receipt and the human task."""
    reason = _reason(case)
    name = f"{case['ref']}-{reason}"
    pack = paths.home() / "complaints" / name
    subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (case["subject_id"],)).fetchone()
    requests = _sent_requests(conn, int(case["id"]))
    lang = _complaint_language(conn, authority)
    today = util.today_local()  # one date for the text and the timeline: they cannot disagree

    kept_dir = None
    if pack.exists() and conn.execute(
            "SELECT 1 FROM complaints WHERE case_id = ? AND reason = ? AND status = 'closed'",
            (int(case["id"]), reason)).fetchone() is not None:
        # a new silence rebuilds the pack an extension withdrew: the withdrawn pack may already be filed
        # outside the tool, so its folder is kept under its own name, never overwritten (FIX105 m2)
        n = 1
        while pack.with_name(f"{name}-withdrawn-{n}").exists():
            n += 1
        kept_dir = f"complaints/{name}-withdrawn-{n}"
        pack.rename(pack.with_name(f"{name}-withdrawn-{n}"))

    util.atomic_write(pack / "complaint.txt",
                      _render_text(conn, case, authority, requests, subject, lang,
                                   today).encode("utf-8"))
    util.atomic_write(pack / "timeline.csv", _timeline_csv(conn, case, requests, today).encode("utf-8"))
    eml_dir = receipts.export(conn, int(case["id"]), pack / "eml")
    util.atomic_write(pack / "receipts_verify.txt", _verify_text(conn, eml_dir).encode("utf-8"))
    util.atomic_write(pack / "README.txt", _readme(authority, lang, name).encode("utf-8"))
    index = _index(pack)
    util.atomic_write(pack / "index.json", index)
    pack_sha256 = util.sha256_hex(index)

    now = util.utcnow_iso()
    pack_dir = f"complaints/{name}"
    with _transaction(conn):
        withdrawn = conn.execute(
            "SELECT id FROM complaints WHERE case_id = ? AND reason = ? AND status = 'closed'",
            (int(case["id"]), reason)).fetchone()
        if withdrawn is not None and kept_dir is not None:
            # the kept folder keeps its own row, so show and mark-filed on it never touch the new pack
            conn.execute("UPDATE complaints SET status = 'withdrawn', pack_dir = ? WHERE id = ?",
                         (kept_dir, int(withdrawn["id"])))
            withdrawn = None
        if withdrawn is not None:  # no kept folder to point at: a new silence reopens the row (FIX98)
            complaint_id = int(withdrawn["id"])
            conn.execute(
                "UPDATE complaints SET authority_code = ?, pack_dir = ?, pack_sha256 = ?, "
                "status = 'ready', created_at = ? WHERE id = ?",
                (authority["code"], pack_dir, pack_sha256, now, complaint_id))
        else:
            cursor = conn.execute(
                "INSERT INTO complaints (case_id, authority_code, reason, pack_dir, pack_sha256, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, 'ready', ?)",
                (int(case["id"]), authority["code"], reason, pack_dir, pack_sha256, now))
            complaint_id = int(cursor.lastrowid)
        receipts.store(
            conn, "complaint_pack", index,
            {"case_ref": str(case["ref"]), "reason": reason, "authority": authority["code"],
             "pack_dir": pack_dir, "pack_sha256": pack_sha256, "language": lang},
            ref_table="complaints", ref_id=complaint_id, ext="json")
        conn.execute(
            "INSERT OR IGNORE INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, "
            "created_at) VALUES ('complaint_filing', ?, ?, ?, ?, 'open', ?)",
            (int(case["id"]), str(case["broker_id"]), reason,
             util.canonical_json({"complaint_ref": name, "reason": reason, "authority": authority["name"],
                                  "complaint_url": authority["complaint_url"], "pack_dir": pack_dir,
                                  "language": lang}), now))
    logger.info("complaint pack %s built", name)
    return pack


def _no_authority_task(conn, case, subject, reason: str) -> None:
    key = "no_authority:" + reason
    seen = conn.execute(
        "SELECT 1 FROM human_tasks WHERE kind = 'complaint_filing' AND case_id = ? AND task_key = ?",
        (int(case["id"]), key)).fetchone()
    if seen is not None:
        return
    country = str(subject["country"])
    conn.execute(
        "INSERT OR IGNORE INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, "
        "created_at) VALUES ('complaint_filing', ?, ?, ?, ?, 'open', ?)",
        (int(case["id"]), str(case["broker_id"]), key,
         util.canonical_json({"reason": reason, "country": country,
                              "note": f"no verified authority entry for {country}; add one to "
                                      "data/authorities.json from the authority's own site"}),
         util.utcnow_iso()))


def pack_owed(conn, case_id) -> bool:
    """R36 (review 35, finding 1): does ``build_ready`` still owe this case a pack, so that the next run tries to build one?

    The same selection as ``build_ready``, read only: the case is ``escalation_ready`` and not held, it has no pack for its
    reason that is not closed or withdrawn, and its subject's country has an authority entry (without one, ``build_ready``
    opens a ``no_authority`` task instead and builds nothing).  ``tasks`` reads it per case: a pack that could not be built
    holds back the closing advice of its own case only, never of another case."""
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (int(case_id),)).fetchone()
    if case is None or case["stage"] != "escalation_ready" or case["held_at"] is not None:
        return False
    if followup.silence_pack_awaits(conn, case):
        return False  # R44: the next run builds no pack while the date it rests on waits for a person
    if conn.execute("SELECT 1 FROM complaints WHERE complaints.case_id = ? AND complaints.reason = ? "
                    "AND complaints.status NOT IN ('closed', 'withdrawn')", (int(case["id"]), _reason(case))).fetchone():
        return False
    subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (case["subject_id"],)).fetchone()
    return subject is not None and authorities.for_subject(conn, subject) is not None


def build_ready(ctx) -> dict:
    """Build a pack for every ``escalation_ready`` case that has none for its reason (a held case builds none, R23)."""
    conn = ctx.conn
    authorities.load(conn)
    result = {"built": 0, "no_authority": 0, "failed": 0}
    cases = conn.execute("SELECT * FROM cases WHERE stage = 'escalation_ready' AND held_at IS NULL ORDER BY id").fetchall()
    for case in cases:
        reason = _reason(case)
        if conn.execute("SELECT 1 FROM complaints WHERE case_id = ? AND reason = ? "
                        "AND status NOT IN ('closed', 'withdrawn')", (int(case["id"]), reason)).fetchone():
            continue  # a withdrawn (closed) pack never blocks the pack of a new silence (FIX98)
        if followup.silence_pack_awaits(conn, case):
            # R44 (the owner's ruling): a "no reply" pack never rests on a date a pause or a web form changed until a
            # person confirmed it (``tasks done`` on the confirm_date task); an older version may have escalated already
            result["awaiting_confirmation"] = result.get("awaiting_confirmation", 0) + 1
            continue
        subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (case["subject_id"],)).fetchone()
        authority = authorities.for_subject(conn, subject)
        if authority is None:
            with _transaction(conn):
                _no_authority_task(conn, case, subject, reason)
            result["no_authority"] += 1
            getattr(ctx, "warnings", []).append(
                f"H007 no verified authority entry for {subject['country']} (case {case['ref']})")
            continue
        try:
            build_pack(conn, case, authority)
        except (BrError, OSError) as exc:
            logger.error("complaint pack for %s failed: %s", case["ref"], util.redact(str(exc)))
            getattr(ctx, "warnings", []).append(f"complaint pack for {case['ref']} failed")
            result["failed"] += 1
            continue
        result["built"] += 1
    return result


def hook(ctx) -> dict:
    """The follow-up post hook (``followup._load_hooks``)."""
    return build_ready(ctx)


# ---------------------------------------------------------------------------
# Commands: complaint list, show, mark-filed
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    _adopt_kept_packs(conn)
    return conn


def _summary(row) -> dict:
    return {"ref": Path(row["pack_dir"]).name, "case": row["case_ref"], "authority": row["authority_code"],
            "reason": row["reason"], "status": row["status"], "pack_dir": row["pack_dir"],
            "pack_sha256": row["pack_sha256"], "authority_ref": row["authority_ref"],
            "filed_at": row["filed_at"], "created_at": row["created_at"]}


_SELECT = "SELECT p.*, c.ref AS case_ref FROM complaints p JOIN cases c ON c.id = p.case_id"


_WITHDRAWN = re.compile(r"^(?P<base>.+)-withdrawn-[0-9]+$")


def _adopt_kept_packs(conn) -> None:
    """Give every kept ``<name>-withdrawn-N`` folder without a row its own row (status ``withdrawn``).

    A home built by v0.3.1 kept the pack an extension withdrew under that name but gave it no row
    (migration 0008 cannot see folders). The row carries the folder's own sha, never the live pack's."""
    root = paths.home() / "complaints"
    if not root.is_dir():
        return
    known = {Path(r["pack_dir"]).name for r in conn.execute("SELECT pack_dir FROM complaints")}
    for folder in sorted(root.iterdir()):
        kept = _WITHDRAWN.match(folder.name)
        index = folder / "index.json"
        if kept is None or folder.name in known or not folder.is_dir() or not index.is_file():
            continue
        base = conn.execute("SELECT case_id, authority_code, reason FROM complaints WHERE pack_dir = ? "
                            "ORDER BY id LIMIT 1", (f"complaints/{kept.group('base')}",)).fetchone()
        if base is None:
            continue
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO complaints (case_id, authority_code, reason, pack_dir, pack_sha256, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, 'withdrawn', ?)",
                (int(base["case_id"]), base["authority_code"], base["reason"], f"complaints/{folder.name}",
                 util.sha256_hex(index.read_bytes()), util.utcnow_iso()))


def _find(conn, ref):
    for row in conn.execute(_SELECT + " ORDER BY p.id").fetchall():
        if Path(row["pack_dir"]).name == ref:
            return row
    raise UsageError(f"no complaint {ref!r}")


def cmd_list(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        data = {"complaints": [_summary(r) for r in conn.execute(_SELECT + " ORDER BY p.id").fetchall()]}
    finally:
        conn.close()
    if not cli._wants_json(args):
        for item in data["complaints"]:
            print(f"{item['ref']}  {item['authority']}  {item['status']}")
    return data


def cmd_show(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        row = _find(conn, args.ref)
        authority = conn.execute("SELECT * FROM authorities WHERE code = ?", (row["authority_code"],)).fetchone()
        data = _summary(row)
        data["authority_name"] = authority["name"]
        data["complaint_url"] = authority["complaint_url"]
        data["postal_address"] = authority["postal_address"]
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"{data['ref']}  {data['status']}")
        print(f"  authority: {data['authority_name']}")
        print(f"  pack: {paths.home() / data['pack_dir']}")
        print(f"  file at: {data['complaint_url']}")
    return data


def cmd_mark_filed(args) -> dict:
    """Human-only: record that the human filed the complaint."""
    from . import cli

    safety.require_human("complaint mark-filed", "FILED")
    authority_ref = (args.authority_ref or "").strip()
    if not authority_ref:
        raise UsageError("complaint mark-filed needs --authority-ref TEXT")
    conn = _connect()
    try:
        row = _find(conn, args.ref)
        if row["status"] not in ("ready", "closed", "withdrawn"):  # a withdrawn pack the person filed is filed
            raise UsageError(f"complaint {args.ref} is {row['status']}, not ready")
        if row["filed_at"]:
            raise UsageError(f"complaint {args.ref} is already recorded as filed")
        # a withdrawn pack stays 'withdrawn' (its row never competes with the live pack's row); it
        # gets the filing fields, and the case still closes so no automatic letter goes out
        status = "withdrawn" if row["status"] == "withdrawn" else "filed_by_human"
        case = conn.execute("SELECT * FROM cases WHERE id = ?", (row["case_id"],)).fetchone()
        now = util.utcnow_iso()
        with db.transaction(conn):
            conn.execute(
                "UPDATE complaints SET status = ?, authority_ref = ?, filed_at = ? WHERE id = ?",
                (status, authority_ref, now, int(row["id"])))
            followup.close_case(conn, case, stage="complaint_filed", reason=None, human_filed=True,
                                cancel_reason="cancelled: complaint filed; nothing automatic goes to the broker")
            conn.execute(
                "UPDATE human_tasks SET status = 'done', decision_json = ?, done_at = ? "
                "WHERE kind = 'complaint_filing' AND case_id = ? AND task_key = ? AND status = 'open'",
                (util.canonical_json({"closed_by": "complaint mark-filed"}), now, int(row["case_id"]),
                 row["reason"]))
            receipts.store(
                conn, "human_decision", None,
                {"decision": "complaint_mark_filed", "case_ref": str(case["ref"]), "reason": row["reason"],
                 "authority_ref": authority_ref},
                ref_table="complaints", ref_id=int(row["id"]))
    finally:
        conn.close()
    data = {"ref": args.ref, "status": status, "authority_ref": authority_ref, "filed_at": now}
    if not cli._wants_json(args):
        print(f"{args.ref}: filed by you, authority reference {authority_ref}")
    return data


def register(subparsers) -> None:
    """Register the ``complaint`` command group (PLAN.md WP15)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser("complaint", help="complaint packs for the authority", parents=[common])
    sub = parser.add_subparsers(dest="complaint_command", metavar="SUBCOMMAND")

    leaf = sub.add_parser("list", help="list complaint packs", parents=[common])
    leaf.set_defaults(func=cmd_list, command="complaint list")

    leaf = sub.add_parser("show", help="show one complaint pack", parents=[common])
    leaf.add_argument("ref", metavar="REF")
    leaf.set_defaults(func=cmd_show, command="complaint show")

    leaf = sub.add_parser("mark-filed", help="record that you filed it (human only)", parents=[common])
    leaf.add_argument("ref", metavar="REF")
    leaf.add_argument("--authority-ref", metavar="TEXT", required=True)
    leaf.set_defaults(func=cmd_mark_filed, command="complaint mark-filed")


__all__ = ["REASONS", "build_pack", "build_ready", "hook", "register"]
