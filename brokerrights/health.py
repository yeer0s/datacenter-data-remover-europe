"""Health checks and the ``health`` / ``doctor`` command (PLAN.md WP16d).

``check(conn, cfg)`` returns one finding per problem found, each
``{"code", "level", "message", "fix"}``.  Nothing here changes state: the
checks read the database, the home folder and the environment, and the
environment is only tested for presence, never printed.  Messages hold no
email address and no secret.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil

from . import (brokers, config, consent, db, drafting, errors, followup, legal, paths, receipts, safety,
               scheduler, util)
from .errors import BrError

_SECRET_ENV = ("BR_SMTP_PASSWORD", "BR_IMAP_PASSWORD", "BR_HIBP_API_KEY")
_EMAIL_KINDS = ("dpo_email", "privacy_email")

#: Thresholds named in the plan table.
BROKER_LIST_MAX_DAYS = 90
DEAD_SHARE_OVER = 0.15
TASK_MAX_DAYS = 14
AUTO_RUN_MAX_DAYS = 3
MIN_FREE_BYTES = 500 * 1024 * 1024
RECEIPT_KEEP_DAYS = 36 * 31 + 1  # 36 months, counted generously
ADCHOICES_REMINDER_MONTHS = 6


def _finding(code: str, level: str, message: str, fix: str) -> dict:
    return {"code": code, "level": level, "message": message, "fix": fix}


def _day(value) -> _dt.date | None:
    """The date part of a stored ISO timestamp or date, or ``None``."""
    try:
        return _dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _seed_built() -> _dt.date | None:
    meta_path = brokers.SEED_PATH.with_name("brokers.seed.meta.json")
    try:
        return _day(json.loads(meta_path.read_text(encoding="utf-8")).get("built"))
    except (OSError, ValueError, AttributeError):
        return None


def _read_first_line(path) -> str:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                return line.strip()
    except OSError:
        pass
    return ""


# ---------------------------------------------------------------------------
# The checks, one function per group of codes
# ---------------------------------------------------------------------------


def _integrity(conn, out: list) -> None:
    if not db.integrity_ok(conn):
        evidence = db.evidence_link_only(conn)
        if evidence:
            out.append(_finding("H001", "error", db.evidence_link_message(evidence),
                                "a person runs 'db repair-dangling --evidence', or restore the "
                                "newest file in backups/ (see 'db check')"))
        else:
            out.append(_finding("H001", "error", "the database failed its integrity check",
                                "restore the newest file in backups/ (see 'db check')"))
    result = receipts.verify(conn, check_files=True)
    if not result["ok"]:
        first = result["errors"][0]
        out.append(_finding(
            "H002", "error",
            f"the receipt chain is broken: {len(result['errors'])} problem(s), "
            f"first at seq {first['seq']}: {first['problem']}",
            "run 'receipts verify'; restore the receipts folder or database from a backup"))


def _consent(conn, cfg, out: list) -> None:
    try:
        safety.load_safety()
    except BrError as exc:
        out.append(_finding("H003", "error", f"the safety file is not valid: {util.redact(exc.msg)}",
                            "(person only) fix the safety file, or restore the shipped defaults and consent again"))
        return
    subjects = conn.execute(
        "SELECT id, label FROM subjects WHERE active = 1 ORDER BY id").fetchall()
    for subject in subjects:
        ok, reason = consent.valid(conn, int(subject["id"]), cfg)
        if ok:
            continue
        if "changed since consent" in reason:
            out.append(_finding(
                "H003", "error", f"subject {subject['label']}: {reason}",
                "(person only) undo the change, or run 'consent' again to approve the new values"))
        else:
            out.append(_finding(
                "H004", "warn", f"subject {subject['label']} has no valid consent ({reason})",
                "(person only) run 'consent' (human only) before the first send"))


def _secrets(out: list) -> None:
    present = [name for name in _SECRET_ENV if os.environ.get(name)]
    if os.environ.get("BR_AGENT"):
        if present:
            out.append(_finding(
                "H005", "warn",
                "an agent shell holds secrets: " + ", ".join(present) + " (values not shown)",
                "unset them in the agent's shell; only the scheduler task may hold them"))
    elif not os.environ.get("BR_SMTP_PASSWORD"):
        out.append(_finding(
            "H005", "warn", "BR_SMTP_PASSWORD is not set in this shell",
            "set it for the scheduler task only; without it 'auto --send' cannot log in"))


def _freshness(conn, today: _dt.date, out: list) -> None:
    refreshed = _day(db.meta_get(conn, "last_refresh")) or _seed_built()
    if refreshed is None:
        out.append(_finding("H006", "warn", "the broker list has no known refresh date",
                            "run 'refresh'"))
    elif (today - refreshed).days > BROKER_LIST_MAX_DAYS:
        out.append(_finding(
            "H006", "warn",
            f"the broker list is {(today - refreshed).days} days old "
            f"(limit {BROKER_LIST_MAX_DAYS})", "run 'refresh'"))

    for subject in conn.execute(
            "SELECT label, country FROM subjects WHERE active = 1 ORDER BY id").fetchall():
        code = str(subject["country"] or "").strip().upper()
        if conn.execute("SELECT 1 FROM authorities WHERE code = ?", (code,)).fetchone() is None:
            out.append(_finding(
                "H007", "warn",
                f"no data protection authority entry for country {code} (subject {subject['label']})",
                "a complaint pack for this country needs an authority entry; add one first"))

    total, dead = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(c.status = 'dead'), 0) FROM broker_contacts c "
        "JOIN brokers b ON b.id = c.broker_id WHERE b.scope = 'in_scope' "
        f"AND c.kind IN ({', '.join('?' for _ in _EMAIL_KINDS)})", _EMAIL_KINDS).fetchone()
    if total and dead / total > DEAD_SHARE_OVER:
        out.append(_finding(
            "H008", "warn",
            f"{dead} of {total} email contacts of in-scope brokers are dead "
            f"({dead / total:.0%}, limit {DEAD_SHARE_OVER:.0%})",
            "run 'refresh' and work the 'dead_address' tasks; one about a letter that never left closes as usual while something "
            "else follows its case; only when it is refused, do as H009 says"))

    try:
        if legal.review_overdue(today):
            out.append(_finding("H012", "warn", "the legal register's review date has passed",
                                "have the register reviewed and update review_by"))
    except (OSError, ValueError, KeyError):
        out.append(_finding("H012", "warn", "the legal register cannot be read",
                            "restore data/laws/eu-gdpr.json"))


def _held_reminder_owed(conn, case_id: int) -> bool:
    for marker in conn.execute("SELECT key FROM meta WHERE key LIKE ?",
                               (followup._HELD_REMINDER_PREFIX + "%",)).fetchall():
        tail = str(marker["key"])[len(followup._HELD_REMINDER_PREFIX):]
        deadline = conn.execute("SELECT * FROM deadlines WHERE id = ?",
                                (int(tail) if tail.isdigit() else -1,)).fetchone()
        if (deadline is not None and int(deadline["case_id"]) == case_id
                and followup._held_reminder_due(conn, deadline)):
            return True
    return False


def _work(conn, today: _dt.date, out: list) -> None:
    old = [row for row in conn.execute(
        "SELECT created_at FROM human_tasks WHERE status = 'open'").fetchall()
        if (_day(row["created_at"]) or today) <= today - _dt.timedelta(days=TASK_MAX_DAYS)]
    if old:
        out.append(_finding("H009", "warn",
                            f"{len(old)} human task(s) open for more than {TASK_MAX_DAYS} days",
                            "run 'tasks list' and finish or dismiss them; a 'dead_address' task of a letter that never left is refused while nothing "
                            "else follows its case: first work the other open tasks of that case, if any ('tasks list' shows them); then let "
                            "the next real run happen ('auto --send' or the scheduled daily run) after fixing what this check shows stops a run "
                            "before the follow-up step (H014, H004, H005, H015, H022, or an error finding), check that the latest run "
                            "report names no failed step (H010 also warns when runs keep failing), and try the task again; "
                            "close the case only when the refusal itself names 'cases close' (no other sentence of the refusal is a "
                            "signal to close, for example one saying the complaint pack could not be built): then run 'cases show REF', "
                            "write to the broker yourself, close the case with "
                            "'cases close REF --reason TEXT' (a closed case cannot be opened again), then finish the task"))

    last = conn.execute(
        "SELECT MAX(finished_at) FROM runs WHERE finished_at IS NOT NULL AND exit_code IN (?, ?)",
        (errors.OK, errors.HUMAN_WAITING)).fetchone()[0]
    # Fires only once a success has gone stale, or when the first run itself is
    # older than the limit; a first failed run alone is not a scheduler fault.
    first = conn.execute("SELECT MIN(started_at) FROM runs").fetchone()[0]
    if first is not None:
        last_day = _day(last) if last else None
        reference = last_day if last_day is not None else _day(first)
        if reference is not None and (today - reference).days > AUTO_RUN_MAX_DAYS:
            out.append(_finding(
                "H010", "warn",
                f"no successful 'auto' run in the last {AUTO_RUN_MAX_DAYS} days",
                "check the scheduler task and the latest report in reports/, "
                "or the first run has not happened yet"))

    refused = db.meta_get(conn, scheduler.REFUSED_KEY)
    if refused:
        out.append(_finding(
            "H022", "warn",
            f"last scheduled send was refused: no valid scheduler proof (on {refused})",
            "(person only) run 'scheduler-setup', update the task line it prints, "
            "and check BR_HOME and BR_SCHEDULER_TOKEN_FILE in the task"))

    # R42: a case in stage ``new`` counts too (before R42 it was left out, so a first letter lost after a redraft was
    # silent and unnamed).  The one ``new`` case that something still follows is the one whose first letter the scope
    # check cancelled: ``routine`` plans it again once its broker is back in scope (FIX143).
    silent_ids = [int(row["id"]) for row in conn.execute(
        "SELECT c.id FROM cases c WHERE c.id IN (" + drafting.open_case_ids_sql() + ") "
        "AND c.stage != 'escalation_ready' "
        "AND NOT (c.stage = 'new' AND EXISTS (SELECT 1 FROM requests f WHERE f.case_id = c.id AND f.kind = 'access' "
        "AND f.parent_ref = '' AND f.state = 'cancelled' AND f.state_reason = ?)) "
        "AND c.paused_at IS NULL "
        "AND c.held_at IS NULL "  # a held case is not silent: a person took it over (R23)
        "AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.case_id = c.id "
        "AND (r.state IN ('planned', 'drafted', 'sending', 'send_unknown') "
        "OR (r.state = 'failed' AND r.state_reason LIKE 'tempfail%' AND r.attempts < 3))) "  # awaits its retry (FIX77)
        "AND NOT EXISTS (SELECT 1 FROM human_tasks t WHERE t.case_id = c.id "
        "AND t.status = 'open') "
        # a classified reply (a reviewed one too) that no run has applied yet: the next run follows up (FIX77)
        "AND NOT EXISTS (SELECT 1 FROM messages x WHERE x.case_id = c.id AND x.direction = 'in' "
        "AND x.classification IS NOT NULL AND x.needs_review = 0 AND x.handled_at IS NULL)",
        (followup.routine.SCOPE_CANCELLED,)).fetchall()
        # An open deadline follows a case up unless its outcome says it is already answered (FIX71), or that an
        # extended row of the same chain has taken its date over: the chain's current row follows the case (16b-1).
        if not any(followup.deadline_outcome(conn, d, today)[0] not in ("met", "answered_late", "extended")
                   for d in conn.execute(
                       "SELECT * FROM deadlines WHERE case_id = ? AND status = 'open'",
                       (int(row["id"]),)).fetchall())]
    # A resumed case whose held reminder is still owed is not silent: the next run plans it.  R44: nor is a case whose
    # changed date waits for a person: the next run opens its confirm_date task, and H025 names it until then.
    silent = sum(1 for case_id in silent_ids if not _held_reminder_owed(conn, case_id)
                 and not followup.pending_confirmations(conn, case_id, today))
    if silent:
        out.append(_finding(
            "H023", "warn",
            f"{silent} open case(s) have no open deadline, no pending request and no open "
            "human task: nothing will ever follow them up",
            "run 'cases show REF' on each open case; close it with 'cases close REF --reason TEXT' only if nothing is left to do, "
            "otherwise follow it yourself (no command re-opens a deadline); report it as a bug if it happened without "
            "your doing"))

    # A dismissed (not done) more_info task never resumes the deadline (_resume_date accepts only
    # 'done'), and the open deadline hides it from H023: name it here (FIX68).
    marks = ", ".join("?" for _ in followup._RESPONSE_KINDS)
    frozen = sum(1 for row in conn.execute(
        "SELECT d.* FROM deadlines d JOIN cases c ON c.id = d.case_id WHERE d.status = 'open' "
        "AND d.paused_from IS NOT NULL AND d.kind IN (" + marks + ") AND c.id IN (" + drafting.open_case_ids_sql() + ") "
        "AND c.paused_at IS NULL AND NOT EXISTS (SELECT 1 FROM human_tasks t WHERE "
        "t.case_id = d.case_id AND t.kind = 'more_info' AND t.status = 'open') "
        "AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.case_id = d.case_id "
        "AND r.kind = 'id_wall_reply' AND (r.state NOT IN ('sent', 'cancelled', 'failed', 'bounced') "
        "OR (r.state = 'failed' AND r.state_reason LIKE 'tempfail%' AND r.attempts < 3)))",
        followup._RESPONSE_KINDS).fetchall() if followup._resume_date(conn, row) is None)
    if frozen:
        out.append(_finding(
            "H024", "warn",
            f"{frozen} response deadline(s) are paused for an ID demand with no open task to "
            "answer it: the clock will never restart",
            "run 'cases show' on the case; unless a more_info task of this pause was dismissed (then no ID answer "
            "restarts it), create the answer "
            "so the deadline resumes, or close the case, but if a 'dead_address' task of the case is refused, "
            "only once that refusal names 'cases close'"))

    # R44 (the owner's ruling, design 7): a date a pause or a web form changed waits for a person, and nothing asks
    # them (the confirm_date task was dismissed, or no run has opened it yet).  Never silent: name each case.
    unasked = []
    for case in conn.execute("SELECT * FROM cases WHERE id IN (" + drafting.open_case_ids_sql() + ") "
                             "AND paused_at IS NULL AND held_at IS NULL ORDER BY id").fetchall():
        for root in followup.pending_confirmations(conn, int(case["id"]), today):
            if followup._confirm_blocked(conn, root):
                continue  # paused now: the pause and its own task (H024) hold the date
            if conn.execute("SELECT 1 FROM human_tasks WHERE kind = 'confirm_date' AND case_id = ? AND task_key = ? "
                            "AND status = 'open'", (int(case["id"]), str(root["ref"]))).fetchone() is None:
                unasked.append(f"{case['ref']} ({root['ref']})")
    if unasked:
        out.append(_finding(
            "H025", "warn",
            f"{len(unasked)} changed response date(s) wait for a person and have no open confirm_date task "
            f"(no reminder, erasure letter or silence pack goes until confirmed): " + ", ".join(unasked),
            "the next real run ('python -m brokerrights auto --send' or the scheduled run) opens the task again; then "
            "'python -m brokerrights tasks list', check the date with 'cases show REF --reply', and run yourself "
            "'tasks done ID --outcome confirmed' or 'tasks done ID --outcome corrected --date YYYY-MM-DD'"))

    # R45 (rule 1, the owner's choice): the program never re-sends a reminder or an erasure letter planned on silence to a
    # new address by itself; a new_address task hands it to the person.  A dismissed one leaves nothing else that shows
    # the letter was not re-sent, so name each such case until it is closed or a task for the same letter ends it.
    # R46 (the owner's ruling): only an open task, or one done LATER than the dismissal, ends it; a task done before
    # (a first "we moved" reply the person wrote to) says nothing about the later address the dismissed task named.
    # One open task per key (``one_open_task``), so a task with a higher id was opened after this one was closed.
    unsent = []
    for task in conn.execute(
            "SELECT t.* FROM human_tasks t JOIN cases c ON c.id = t.case_id WHERE t.kind = 'new_address' "
            "AND t.status = 'dismissed' AND c.held_at IS NULL AND c.id IN (" + drafting.open_case_ids_sql() + ") "
            "ORDER BY t.id").fetchall():
        if conn.execute("SELECT 1 FROM human_tasks WHERE kind = 'new_address' AND case_id = ? AND task_key = ? "
                        "AND (status = 'open' OR (status = 'done' AND id > ?))",
                        (int(task["case_id"]), str(task["task_key"]), int(task["id"]))).fetchone():
            continue
        try:
            ref = str((json.loads(task["payload_json"] or "{}") or {}).get("request_ref") or "")
        except (TypeError, ValueError, AttributeError):
            continue
        letter = conn.execute("SELECT * FROM requests WHERE case_id = ? AND ref = ?",
                              (int(task["case_id"]), ref)).fetchone()
        if letter is None or not followup.silence_letter(conn, letter):
            continue
        case_ref = conn.execute("SELECT ref FROM cases WHERE id = ?", (int(task["case_id"]),)).fetchone()["ref"]
        label = f"{case_ref} ({ref})"
        if label not in unsent:
            unsent.append(label)
    if unsent:
        out.append(_finding(
            "H026", "warn",
            f"{len(unsent)} letter(s) that exist because of silence were not re-sent to a new address and their "
            "new_address task was dismissed: " + ", ".join(unsent),
            "the program never re-sends such a letter by itself. Run 'cases show REF --reply' to check the new address; "
            "if you want the letter re-sent, write it yourself to that address; when nothing is left to do for the "
            "case, close it with 'cases close REF --reason TEXT' (a closed case cannot be opened again)"))

    stuck = conn.execute(
        "SELECT (SELECT COUNT(*) FROM actions WHERE state IN ('unknown', 'claimed')), "
        "(SELECT COUNT(*) FROM requests WHERE state IN ('sending', 'send_unknown'))").fetchone()
    if stuck[0] or stuck[1]:
        out.append(_finding(
            "H017", "warn",
            f"{stuck[0]} action(s) in 'unknown'/'claimed' and {stuck[1]} request(s) in "
            "'sending'/'send_unknown'",
            "the next 'auto' turns crash leftovers into send_unknown; then settle each via 'tasks'"))


def _home(conn, today: _dt.date, out: list) -> None:
    root = paths.home()
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = None
    if free is not None and free < MIN_FREE_BYTES:
        out.append(_finding("H011", "warn", f"only {free // (1024 * 1024)} MB free in the home folder",
                            "free disk space; at least 500 MB is advised"))

    lock = root / paths.LOCK_NAME
    if lock.exists() and util._lock_is_stale(lock):
        out.append(_finding("H013", "warn", "run.lock is stale (its run is gone)",
                            "(person only) run 'unlock' (human only)"))

    kill = root / paths.KILL_NAME
    if kill.exists():
        reason = _read_first_line(kill)
        out.append(_finding("H014", "info", "KILL is present: all sending is paused"
                            + (f" ({reason})" if reason else ""),
                            "(person only) check the cause, then run 'resume' (human only)"))

    reviews = conn.execute("SELECT templates_sha256 FROM sample_reviews").fetchall()
    if reviews and drafting.templates_sha256() not in {row[0] for row in reviews}:
        out.append(_finding("H015", "warn", "the templates changed since the last sample review",
                            "run 'samples', read them, then 'samples approve'"))

    out.append(_finding("H016", "info", "keep the home folder on an encrypted disk",
                        "turn on BitLocker, FileVault or LUKS for the drive holding BR_HOME"))

    cutoff = today - _dt.timedelta(days=RECEIPT_KEEP_DAYS)
    kept = 0
    for case in conn.execute(
            "SELECT id, closed_at FROM cases WHERE closed_at IS NOT NULL").fetchall():
        closed = _day(case["closed_at"])
        if closed is None or closed >= cutoff:
            continue
        seqs = receipts._case_receipt_seqs(conn, case["id"])
        kept += sum(1 for row in receipts._rows_for_seqs(conn, seqs)
                    if row["content_path"] and (root / row["content_path"]).exists())
    if kept:
        out.append(_finding("H018", "info",
                            f"{kept} receipt file(s) of cases closed over 36 months ago remain",
                            "(person only) consider 'receipts purge --closed-before <date>' (human only)"))


def _adchoices(conn, today: _dt.date, out: list) -> None:
    """One reminder line, only when the advertising opt-out was run and is old.

    Reads the receipt only; it never starts the command and says nothing when
    the command was never run.  The kind name matches ``adchoices.KIND``.
    """
    row = conn.execute(
        "SELECT MAX(created_at) FROM receipts WHERE kind = 'adchoices_optout'").fetchone()
    last = _day(row[0]) if row and row[0] else None
    if last is not None and today > util.add_months(last, ADCHOICES_REMINDER_MONTHS):
        out.append(_finding(
            "H021", "warn",
            f"advertising opt-out is older than {ADCHOICES_REMINDER_MONTHS} months: "
            "run `adchoices` again",
            "(person only) run 'adchoices' in a terminal (guided by default); nothing starts it for you"))


def _mail(cfg, out: list) -> None:
    if not str((cfg.get("mail") or {}).get("trusted_authserv_id", "")).strip():
        out.append(_finding(
            "H019", "warn",
            "[mail] trusted_authserv_id is empty: no reply can pass sender authentication, "
            "so every reply goes to human review",
            "set it to your mail provider's authserv-id (see the Authentication-Results header)"))
    if (cfg.get("routine") or {}).get("inbound") == "maildrop":
        out.append(_finding(
            "H020", "warn",
            "inbound is 'maildrop': the program reads no mailbox; replies are seen only if "
            "you drop .eml files into inbox-drop/",
            "set [routine] inbound = \"imap\" and the imap_* keys to read a mailbox"))


def check(conn, cfg) -> list[dict]:
    """Run every check and return the findings (empty list: all clear)."""
    today = util.today_local()
    out: list[dict] = []
    _integrity(conn, out)
    _consent(conn, cfg, out)
    _secrets(out)
    _freshness(conn, today, out)
    _work(conn, today, out)
    _home(conn, today, out)
    _adchoices(conn, today, out)
    _mail(cfg, out)
    return sorted(out, key=lambda finding: finding["code"])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_health(args) -> tuple[dict, int]:
    """Print the findings; exit 40 when any is an error."""
    from . import cli

    conn = db.connect()
    try:
        db.migrate(conn)
        try:
            cfg = config.load_config()
        except BrError as exc:
            findings = [_finding("H003", "error", f"config.toml is not valid: {util.redact(exc.msg)}",
                                 "fix config.toml, or delete it to use the defaults")]
        else:
            findings = check(conn, cfg)
    finally:
        conn.close()

    counts = {level: sum(1 for f in findings if f["level"] == level)
              for level in ("error", "warn", "info")}
    if not cli._wants_json(args):
        for finding in findings:
            print(f"{finding['level']:5} {finding['code']} {finding['message']}")
            print(f"      fix: {finding['fix']}")
        print(f"{counts['error']} error(s), {counts['warn']} warning(s), {counts['info']} note(s)")
    code = errors.SAFETY_REFUSAL if counts["error"] else errors.OK
    return {"findings": findings, "counts": counts}, code


def register(subparsers) -> None:
    """Register ``health`` and its alias ``doctor`` (PLAN.md WP16)."""
    from . import cli

    common = cli.common_parser()
    for name in ("health", "doctor"):
        parser = subparsers.add_parser(
            name, help="check the home folder, database and settings (read-only)",
            parents=[common])
        parser.set_defaults(func=cmd_health, command=name)
