"""The ``auto`` routine: one idempotent run of every step (PLAN.md WP09b).

``run(send=...)`` takes the run lock, opens one run row, runs the fixed step
order, anchors the receipt chain, writes the run report and returns the exit
code.  Only ``auto --send`` (the OS scheduler's command) may transmit mail;
without ``--send`` every letter is written to ``outbox/`` instead.

The steps are looked up through :data:`STEP_IMPL`.  A module that a later work
package has not created yet is a no-op recorded as ``{"skipped": "not built"}``,
so WP09 works end to end before inbound mail and the follow-up machine exist.

Two rules from the plan shape this module:

* **A run that could not read or process replies never sends** (M9): if
  ``ingest``, ``classify``, ``followup`` or ``heal`` recorded an error the
  ``send`` step records ``{"skipped": "earlier step failed: <names>"}`` and no
  message leaves.  ``pages`` and ``report`` still run.
* **Only :func:`insert_planned` inserts a request row** (N16).  WP09, WP13 and
  WP14 all call it inside their own transaction; the ``UNIQUE`` constraint is
  what makes a second run safe.

No network connection is opened here: ``ctx.network`` tells later steps whether
they may use the network, and the only sending module is :mod:`brokerrights.mailer`.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import importlib
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

from . import (
    brokers,
    config,
    consent,
    db,
    drafting,
    mailer,
    receipts,
    report,
    safety,
    util,
)
from .errors import BrError, NotReady, Paused, SafetyRefusal, UsageError

logger = logging.getLogger(__name__)

#: The fixed order of one run (PLAN.md WP09).
STEP_ORDER = [
    "preflight",
    "ingest",
    "classify",
    "followup",
    "heal",
    "refresh",
    "plan_new",
    "draft",
    "send",
    "pages",
    "report",
]

#: Step name -> ``module:attribute``.  Later work packages only add the module
#: with a ``step(ctx) -> dict`` function; they never change this table.
STEP_IMPL = {
    "preflight": "brokerrights.routine:preflight",
    "ingest": "brokerrights.inbound:step",
    "classify": "brokerrights.classify:step",
    "followup": "brokerrights.followup:step",
    "heal": "brokerrights.heal:step",
    "refresh": "brokerrights.refresh:step",
    "plan_new": "brokerrights.routine:plan_new",
    "draft": "brokerrights.routine:draft_step",
    "send": "brokerrights.routine:send_step",
    "pages": "brokerrights.pages:step",
    "report": "brokerrights.report:step",
}

#: Steps whose failure forbids sending in the same run (M9).
BLOCKING_STEPS = ("ingest", "classify", "followup", "heal")

#: At most this many new ``web_form`` tasks are opened by one ``plan_new`` run.
MAX_NEW_FORM_TASKS = 10

_FORM_CONTACT_KINDS = ("form_url",)
_EMAIL_CONTACT_KINDS = ("dpo_email", "privacy_email")


# ---------------------------------------------------------------------------
# The run context and small helpers
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class RunContext:
    """Everything one run's steps share.

    ``results`` maps a step name to the dict the step returned (or
    ``{"error": ...}`` / ``{"skipped": ...}``).  ``usable_subjects`` is filled
    by :func:`preflight`: the active subjects, narrowed to those with a live
    consent in send mode.
    """

    conn: Any
    cfg: dict
    safety: dict | None
    send: bool
    today: _dt.date
    run_id: int
    results: dict[str, dict] = dataclasses.field(default_factory=dict)
    warnings: list[str] = dataclasses.field(default_factory=list)
    stop_reason: str | None = None
    network: bool = False
    started_at: str | None = None
    exit_code: int | None = None
    usable_subjects: list = dataclasses.field(default_factory=list)


class _RollbackException(Exception):
    """Internal marker: roll the current transaction back and skip the broker."""


def _local_date(value) -> _dt.date | None:
    """Turn a stored UTC ISO timestamp into its local calendar date."""
    if not value:
        return None
    try:
        when = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.astimezone().date()


def _resolve(target):
    """Return the callable named by *target* (a ``module:attr`` string or callable)."""
    if callable(target):
        return target
    if not isinstance(target, str) or ":" not in target:
        return None
    module_name, _sep, attribute = target.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return None
    return getattr(module, attribute, None)


def _recorded_error(result) -> bool:
    return isinstance(result, dict) and bool(result.get("error"))


def _active_subjects(conn) -> list:
    return conn.execute(
        "SELECT * FROM subjects WHERE active = 1 ORDER BY id"
    ).fetchall()


def _email_contact(conn, broker_id):
    """Return the active email contact for *broker_id*, or ``None``."""
    return brokers.pick_contact(conn, broker_id)


def _form_contact(conn, broker_id):
    """Return the active ``form_url`` contact for *broker_id*, or ``None``."""
    placeholders = ", ".join("?" for _ in _FORM_CONTACT_KINDS)
    return conn.execute(
        "SELECT * FROM broker_contacts WHERE broker_id = ? AND status = 'active' "
        "AND offdomain = 0 AND kind IN (" + placeholders + ") "
        "ORDER BY id LIMIT 1",
        (broker_id, *_FORM_CONTACT_KINDS),
    ).fetchone()


# ---------------------------------------------------------------------------
# Request insertion (N16) and the shared-address guard (M12, N11)
# ---------------------------------------------------------------------------


def insert_planned(
    conn,
    *,
    case_row,
    broker_row,
    kind,
    parent_ref,
    contact_id,
    dry,
    state="planned",
    state_reason=None,
) -> int | None:
    """Insert the one request row for a case; return its id or ``None``.

    The caller owns the transaction.  ``None`` means the ``UNIQUE`` constraint
    for this subject, broker, kind, round and parent already had a row (a
    second run on the same day); any other integrity error is raised.
    """
    case_id = int(case_row["id"])
    case_ref = str(case_row["ref"])
    next_sequence = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM requests WHERE case_id = ?", (case_id,)
            ).fetchone()[0]
        )
        + 1
    )
    ref = f"{case_ref}-{next_sequence:02d}"

    language = drafting.letter_language(broker_row, conn, dry=bool(dry))
    template_id = f"{language}/{kind}"
    template_sha256 = drafting.template_sha256(language, kind)
    now = util.utcnow_iso()

    try:
        cursor = conn.execute(
            "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, "
            "round, parent_ref, contact_id, language, template_id, "
            "template_sha256, body_sha256, state, state_reason, attempts, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 0, ?, ?)",
            (
                ref,
                case_id,
                int(case_row["subject_id"]),
                str(case_row["broker_id"]),
                kind,
                int(case_row["round"]),
                parent_ref or "",
                contact_id,
                language,
                template_id,
                template_sha256,
                state,
                state_reason,
                now,
                now,
            ),
        )
    except sqlite3.IntegrityError as exc:
        if "requests.subject_id" in str(exc):
            return None
        raise
    return int(cursor.lastrowid)


def shared_address_taken(conn, subject_id, broker_id, contact_value) -> str | None:
    """Return a broker that already got a letter at *contact_value*, or ``None``.

    Looks at every request of *subject_id* that is not ``cancelled`` (no time
    window) addressed through a contact whose value equals *contact_value*
    case-insensitively.  Another broker sharing that address means the alias
    must never be contacted as well (M12, N11).
    """
    row = conn.execute(
        "SELECT r.broker_id FROM requests r "
        "JOIN broker_contacts c ON c.id = r.contact_id "
        "WHERE r.subject_id = ? AND r.broker_id <> ? AND r.state <> 'cancelled' "
        "AND lower(c.value) = lower(?) "
        "ORDER BY r.id LIMIT 1",
        (subject_id, broker_id, contact_value),
    ).fetchone()
    return str(row[0]) if row is not None else None


# ---------------------------------------------------------------------------
# Case helpers
# ---------------------------------------------------------------------------


def _current_round(conn, subject_id, broker_id) -> int | None:
    row = conn.execute(
        "SELECT MAX(round) FROM cases WHERE subject_id = ? AND broker_id = ?",
        (subject_id, broker_id),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _has_case_in_current_round(conn, subject_id, broker_id) -> bool:
    current = _current_round(conn, subject_id, broker_id)
    if current is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM cases WHERE subject_id = ? AND broker_id = ? AND round = ?",
        (subject_id, broker_id, current),
    ).fetchone()
    return row is not None


def _insert_case(conn, subject_id, broker_id, *, stage, round_no=1):
    """Insert one case and return its row, or ``None`` on a duplicate."""
    now = util.utcnow_iso()
    for _attempt in range(5):
        ref = util.new_ref()
        try:
            cursor = conn.execute(
                "INSERT INTO cases (ref, subject_id, broker_id, round, stage, "
                "opened_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ref, subject_id, broker_id, round_no, stage, now, now),
            )
        except sqlite3.IntegrityError as exc:
            message = str(exc)
            if "cases.ref" in message:
                continue
            if "cases.subject_id" in message:
                return None
            raise
        return conn.execute(
            "SELECT * FROM cases WHERE id = ?", (int(cursor.lastrowid),)
        ).fetchone()
    raise SafetyRefusal("could not allocate a case reference")


def _insert_web_form_task(conn, *, case_id, broker_id, request_row, form_url, now):
    payload = {
        "broker_id": broker_id,
        "form_url": form_url,
        "request_id": int(request_row["id"]),
        "request_ref": str(request_row["ref"]),
        "kind": str(request_row["kind"]),
        "origin": "first_contact",
    }
    conn.execute(
        "INSERT OR IGNORE INTO human_tasks "
        "(kind, case_id, broker_id, task_key, payload_json, status, created_at) "
        "VALUES ('web_form', ?, ?, ?, ?, 'open', ?)",
        (
            case_id,
            broker_id,
            str(request_row["ref"]),
            util.canonical_json(payload),
            now,
        ),
    )


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def preflight(ctx: RunContext) -> dict:
    """Every check before a run's steps (PLAN.md WP09, step 1-7)."""
    if not util.lock_held_by_me():
        raise NotReady("run lock not held")

    db.migrate(ctx.conn)
    if not db.integrity_ok(ctx.conn):
        raise SafetyRefusal("database integrity check failed")

    recovered = mailer.recover_interrupted(ctx.conn)

    safety_values = safety.load_safety()
    ctx.safety = safety_values

    verification = receipts.verify(ctx.conn, check_files=False)
    if not verification.get("ok"):
        raise SafetyRefusal("receipt chain does not verify")

    if safety.kill_active():
        raise Paused("kill switch is active")

    active = _active_subjects(ctx.conn)
    if not active:
        raise NotReady("no subject: a human must run 'subject add'")

    only = brokers._scope_only(ctx.cfg)
    if only:
        try:
            brokers._check_only(brokers._evaluate(ctx.conn, ctx.cfg), only)
        except UsageError as exc:
            # Only new requests to that broker are skipped; ingest, classify
            # and the follow-ups of every other case carry on.
            ctx.warnings.append(f"{exc}; new requests to it are skipped")

    usable = active
    if ctx.send:
        mailer.send_gate(ctx.conn, ctx.cfg, safety_values)

        consenting = []
        for subject_row in active:
            ok, reason = consent.valid(ctx.conn, int(subject_row["id"]), ctx.cfg)
            if ok:
                consenting.append(subject_row)
            else:
                ctx.warnings.append(
                    f"subject {subject_row['label']} skipped: no valid consent ({reason})"
                )
        if not consenting:
            raise NotReady("no subject with valid consent")
        usable = consenting

    ctx.usable_subjects = list(usable)
    return {
        "recovered_unknown": int(recovered),
        "subjects": len(ctx.usable_subjects),
        "network": bool(ctx.network),
    }


def _new_planned_today(conn, today: _dt.date) -> int:
    """Count today's ``access`` requests in ``planned`` or ``drafted`` (N17)."""
    rows = conn.execute(
        "SELECT created_at FROM requests WHERE kind = 'access' "
        "AND state IN ('planned', 'drafted')"
    ).fetchall()
    count = 0
    for row in rows:
        if _local_date(row[0]) == today:
            count += 1
    return count


def _max_new_requests(ctx: RunContext) -> int:
    values = ctx.safety or safety.load_safety()
    return int(values.get("max_new_requests_per_day", 0) or 0)


def plan_new(ctx: RunContext) -> dict:
    """Open one first-contact case per eligible broker, within the caps."""
    conn = ctx.conn
    dry = not ctx.send
    max_new = _max_new_requests(ctx)
    result = {
        "cases": 0,
        "requests": 0,
        "already_planned": 0,
        "shared_address": 0,
        "shared_address_skips": [],
        "no_contact": 0,
        "form_tasks": 0,
        "cap_reached": False,
    }

    for subject_row in ctx.usable_subjects:
        subject_id = int(subject_row["id"])
        country = subject_row["country"]
        eligible = brokers.eligible_brokers(conn, ctx.cfg, strict=False)
        ordered = brokers.plan_order(eligible, country)

        for broker_row in ordered:
            broker_id = str(broker_row["id"])
            if _has_case_in_current_round(conn, subject_id, broker_id):
                continue

            new_today = _new_planned_today(conn, ctx.today)
            cap_today = mailer.caps_state(conn, ctx.today, dry=dry)["new_today"]
            if new_today + int(cap_today) >= max_new:
                result["cap_reached"] = True
                return result

            contact = _email_contact(conn, broker_id)
            if contact is not None:
                taken_by = shared_address_taken(
                    conn, subject_id, broker_id, str(contact["value"])
                )
                if taken_by is not None:
                    result["shared_address"] += 1
                    result["shared_address_skips"].append(
                        {"broker_id": broker_id, "taken_by": taken_by}
                    )
                    continue

                try:
                    with db.transaction(conn):
                        case_row = _insert_case(
                            conn, subject_id, broker_id, stage="new"
                        )
                        if case_row is None:
                            raise _RollbackException
                        request_id = insert_planned(
                            conn,
                            case_row=case_row,
                            broker_row=broker_row,
                            kind="access",
                            parent_ref="",
                            contact_id=int(contact["id"]),
                            dry=dry,
                        )
                        if request_id is None:
                            raise _RollbackException
                except _RollbackException:
                    result["already_planned"] += 1
                    continue
                result["cases"] += 1
                result["requests"] += 1
                continue

            form_contact = _form_contact(conn, broker_id)
            if form_contact is not None:
                if result["form_tasks"] >= MAX_NEW_FORM_TASKS:
                    continue
                now = util.utcnow_iso()
                try:
                    with db.transaction(conn):
                        case_row = _insert_case(
                            conn, subject_id, broker_id, stage="awaiting_human"
                        )
                        if case_row is None:
                            raise _RollbackException
                        request_id = insert_planned(
                            conn,
                            case_row=case_row,
                            broker_row=broker_row,
                            kind="access",
                            parent_ref="",
                            contact_id=int(form_contact["id"]),
                            dry=dry,
                            state="form_pending",
                        )
                        if request_id is None:
                            raise _RollbackException
                        request_row = conn.execute(
                            "SELECT * FROM requests WHERE id = ?", (request_id,)
                        ).fetchone()
                        _insert_web_form_task(
                            conn,
                            case_id=int(case_row["id"]),
                            broker_id=broker_id,
                            request_row=request_row,
                            form_url=str(form_contact["value"]),
                            now=now,
                        )
                except _RollbackException:
                    result["already_planned"] += 1
                    continue
                result["cases"] += 1
                result["requests"] += 1
                result["form_tasks"] += 1
                continue

            result["no_contact"] += 1

    return result


def draft_step(ctx: RunContext) -> dict:
    """Draft every planned request (PLAN.md WP09)."""
    drafted = drafting.draft_pending(
        ctx.conn, ctx.cfg, ctx.safety, dry=not ctx.send
    )
    return {"drafted": int(drafted)}


def send_step(ctx: RunContext) -> dict:
    """Write the dry-run outbox, or send for real when ``ctx.send`` is true."""
    return mailer.send_drafted(
        ctx.conn, ctx.cfg, ctx.safety, dry=not ctx.send
    )


# ---------------------------------------------------------------------------
# The run itself
# ---------------------------------------------------------------------------


def _run_row(conn, *, started_at: str, mode: str) -> int:
    cursor = conn.execute(
        "INSERT INTO runs (started_at, mode) VALUES (?, ?)",
        (started_at, mode),
    )
    return int(cursor.lastrowid)


def _execute(*, send, home=None, allow_network=False, offline=False):
    """Run one routine and return ``(exit_code, report_data, report_path)``."""
    previous_home = os.environ.get("BR_HOME")
    if home is not None:
        os.environ["BR_HOME"] = str(Path(home).expanduser())

    send = bool(send)
    mode = "send" if send else "dry"

    try:
        util.acquire_run_lock()
    except BrError as exc:
        message = util.redact(exc.msg)
        logger.error("auto did not start: %s", message)
        if home is not None:
            _restore_home(previous_home)
        return exc.exit_code, {"error": message}, None

    conn = None
    ctx: RunContext | None = None
    report_path: str | None = None

    try:
        conn = db.connect()
        db.migrate(conn)
        started_at = util.utcnow_iso()
        run_id = _run_row(conn, started_at=started_at, mode=mode)

        ctx = RunContext(
            conn=conn,
            cfg=config.load_config(),
            safety=None,
            send=send,
            today=util.today_local(),
            run_id=run_id,
            results={},
            warnings=[],
            stop_reason=None,
            network=(send or bool(allow_network)) and not bool(offline),
            started_at=started_at,
        )

        stopped = False
        for name in STEP_ORDER:
            if stopped:
                break

            if name == "send":
                failed = [
                    step
                    for step in BLOCKING_STEPS
                    if _recorded_error(ctx.results.get(step))
                ]
                if failed:
                    ctx.results["send"] = {
                        "skipped": "earlier step failed: " + ", ".join(failed)
                    }
                    continue

            implementation = _resolve(STEP_IMPL.get(name))
            if implementation is None:
                if name in BLOCKING_STEPS:
                    # Every module exists: a failed import is a broken install,
                    # not an unbuilt step, so it must block sending (M9).
                    message = util.redact(
                        f"step module failed to import: {STEP_IMPL.get(name)}"
                    )
                    logger.error("step %s: %s", name, message)
                    ctx.results[name] = {"error": message}
                else:
                    ctx.results[name] = {"skipped": "not built"}
                continue

            if name == "report":
                ctx.exit_code = report.exit_code(ctx)
                try:
                    receipts.anchor(conn, run_id)
                except Exception as exc:  # an anchor failure must not lose the report
                    message = util.redact(str(exc))
                    logger.error("receipts anchor failed: %s", message)
                    ctx.warnings.append(f"receipts anchor failed: {message}")

            try:
                result = implementation(ctx)
            except BrError as exc:
                message = util.redact(exc.msg)
                logger.error("step %s stopped the run: %s", name, message)
                ctx.results[name] = {
                    "error": message,
                    "exit_code": int(exc.exit_code),
                }
                ctx.exit_code = int(exc.exit_code)
                ctx.stop_reason = message
                stopped = True
            except Exception as exc:
                message = util.redact(str(exc))
                logger.error("step %s failed: %s", name, message)
                logger.debug("step %s traceback", name, exc_info=True)
                ctx.results[name] = {"error": message}
                if name == "preflight":
                    # No chain or integrity check ran: the run must not go on.
                    ctx.stop_reason = message
                    stopped = True
            else:
                if result is None:
                    result = {}
                elif not isinstance(result, dict):
                    result = {"value": result}
                ctx.results[name] = result
                if name == "report":
                    report_path = str(result.get("path") or "") or None

        if ctx.exit_code is None:
            ctx.exit_code = report.exit_code(ctx)
        if report_path is None:
            try:
                ctx.exit_code = (
                    ctx.exit_code if ctx.exit_code is not None else report.exit_code(ctx)
                )
                written = report.write(ctx)
                report_path = str(written)
            except Exception as exc:
                message = util.redact(str(exc))
                logger.error("report could not be written: %s", message)
                ctx.warnings.append(f"report could not be written: {message}")

        data = _report_data(ctx, report_path)
        _finish_run(
            conn=conn,
            run_id=run_id,
            exit_code=ctx.exit_code,
            report_path=report_path,
            results=ctx.results,
        )
        return int(ctx.exit_code), data, report_path

    except BrError as exc:
        message = util.redact(exc.msg)
        logger.error("auto stopped: %s", message)
        return int(exc.exit_code), {"error": message}, report_path
    except Exception as exc:
        message = util.redact(str(exc))
        logger.error("auto failed: %s", message)
        logger.debug("auto traceback", exc_info=True)
        return 1, {"error": "unexpected error, see log"}, report_path
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        util.release_run_lock()
        if home is not None:
            _restore_home(previous_home)


def _restore_home(previous: str | None) -> None:
    if previous is None:
        os.environ.pop("BR_HOME", None)
    else:
        os.environ["BR_HOME"] = previous


def _report_data(ctx: RunContext, report_path: str | None) -> dict:
    """Read the report JSON just written (or rebuild it if writing failed)."""
    if report_path:
        try:
            return json.loads(Path(report_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    try:
        return report.snapshot(ctx)
    except Exception:
        return {}


def _finish_run(*, conn, run_id, exit_code, report_path, results) -> None:
    """Close the ``runs`` row (a failure here changes nothing that was done)."""
    try:
        summary = util.canonical_json(
            {
                "exit_code": int(exit_code),
                "steps": sorted(str(name) for name in (results or {})),
            }
        )
        conn.execute(
            "UPDATE runs SET finished_at = ?, exit_code = ?, report_path = ?, "
            "summary_json = ? WHERE id = ?",
            (util.utcnow_iso(), int(exit_code), report_path, summary, run_id),
        )
    except Exception as exc:
        logger.error("could not update the run row: %s", util.redact(str(exc)))


def run(*, send: bool, home=None, allow_network: bool = False, offline: bool = False) -> int:
    """Run one routine and return its exit code (PLAN.md WP09)."""
    exit_code, _data, _path = _execute(
        send=send,
        home=home,
        allow_network=allow_network,
        offline=offline,
    )
    return exit_code


# ---------------------------------------------------------------------------
# CLI: ``auto``
# ---------------------------------------------------------------------------


def cmd_auto(args) -> tuple[dict, int]:
    """Run the routine, print a short human summary, return report + exit code."""
    from . import cli

    exit_code, data, report_path = _execute(
        send=bool(getattr(args, "send", False)),
        home=None,
        allow_network=bool(getattr(args, "allow_network", False)),
        offline=bool(getattr(args, "offline", False)),
    )

    if not cli._wants_json(args):
        print(f"auto: mode={'send' if getattr(args, 'send', False) else 'dry'} "
              f"exit={exit_code}")
        if report_path:
            print(f"report: {report_path}")
        if data.get("scope"):
            print(brokers.scope_summary_line(data["scope"]))
            for line in brokers.unclassified_lines(data["scope"].get("unclassified_ids")):
                print(line)
        for name, result in (data.get("steps") or {}).items():
            if isinstance(result, dict) and result.get("error"):
                print(f"  {name}: error")
            elif isinstance(result, dict) and result.get("skipped"):
                print(f"  {name}: skipped")

    return data, exit_code


def register(subparsers) -> None:
    """Register the ``auto`` command (PLAN.md WP09)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "auto", help="run the daily routine", parents=[common]
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="transmit mail (scheduler task only; refuses under BR_AGENT)",
    )
    parser.add_argument(
        "--allow-network",
        action="store_true",
        dest="allow_network",
        help="allow network steps in a dry run",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="never use the network (sending still works)",
    )
    parser.set_defaults(func=cmd_auto, command="auto")


__all__ = [
    "BLOCKING_STEPS",
    "MAX_NEW_FORM_TASKS",
    "RunContext",
    "STEP_IMPL",
    "STEP_ORDER",
    "cmd_auto",
    "draft_step",
    "insert_planned",
    "plan_new",
    "preflight",
    "register",
    "run",
    "send_step",
    "shared_address_taken",
]
