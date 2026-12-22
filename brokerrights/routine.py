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
import hashlib
import importlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import (
    brokers,
    clock,
    config,
    consent,
    db,
    drafting,
    mailer,
    paths,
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
    if not drafting.case_id_is_open(conn, case_id):
        return None  # no letter is planned on a closed case (FIX83)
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


SCOPE_CANCELLED = "not eligible at send time"  # the reason ``mailer._recipient_check`` gives a first letter it cancels


def _revive_scope_cancelled(conn, subject_id, broker_id) -> int:
    """Plan again the first letter that the scope check cancelled, once its broker is back in scope (R23, I11).

    A case that never sent a letter (stage ``new``) is not paused when its broker leaves the scope: the
    first request is cancelled at send time.  Nothing else ever planned that letter again, so the case sat in
    ``new`` for good.  Only that reason is revived, never a letter the person cancelled; the caller owns the
    transaction and only calls it for a broker that is eligible now.  Returns the number of letters revived.
    """
    current = _current_round(conn, subject_id, broker_id)
    if current is None:
        return 0
    revived = 0
    for case in conn.execute(
        "SELECT id FROM cases WHERE subject_id = ? AND broker_id = ? AND round = ? "
        "AND stage = 'new' AND paused_at IS NULL",
        (subject_id, broker_id, current),
    ).fetchall():
        if conn.execute(
            "SELECT 1 FROM requests WHERE case_id = ? AND state != 'cancelled'", (int(case["id"]),)
        ).fetchone() is not None:
            continue  # a letter is still on its way, or the person's own act cancelled the rest
        row = conn.execute(
            "SELECT id FROM requests WHERE case_id = ? AND kind = 'access' AND parent_ref = '' "
            "AND state = 'cancelled' AND state_reason = ? ORDER BY id DESC LIMIT 1",
            (int(case["id"]), SCOPE_CANCELLED),
        ).fetchone()
        if row is None:
            continue
        conn.execute(
            "UPDATE requests SET state = 'planned', state_reason = NULL, attempts = 0, body_sha256 = NULL, "
            "updated_at = ? WHERE id = ?",
            (util.utcnow_iso(), int(row["id"])),
        )
        revived += 1
    return revived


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
        evidence = db.evidence_link_only(ctx.conn)
        raise SafetyRefusal(db.evidence_link_message(evidence) if evidence
                            else "database integrity check failed")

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
        "planned": [],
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
                if not dry:
                    with db.transaction(conn):
                        _revive_scope_cancelled(conn, subject_id, broker_id)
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
                result["planned"].append(
                    {"broker_id": broker_id, "kind": "access", "state": "planned"}
                )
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
                result["planned"].append(
                    {"broker_id": broker_id, "kind": "access", "state": "form_pending"}
                )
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


# A dry run works in a throwaway copy of the home folder (FIX43), so nothing it does to the
# database or to any file can reach the real state.  Only the dry outbox and the run report
# are copied back.  Not copied in: backups, the run lock (the copy takes its own) and the
# scheduler token.
_DRY_SENTINEL = ".br-dry-copy"  # FIX64: marks a copy as ours; never copied back to the real home
_SANDBOX_SKIP = {"backups", paths.LOCK_NAME, "scheduler.token", _DRY_SENTINEL}
_SANDBOX_OUTPUTS = ("outbox", "reports")
# FIX53: dry letters carry random case references, so every dry run makes new ones.  The real
# outbox takes at most this many dry letters; further ones are not published (never deleted).
MAX_DRY_LETTERS = 200
# FIX59: the dry letters a dry run published are listed here (name and hash), so the next dry
# run replaces exactly those and nothing else in the real outbox.
_DRY_MARKER = "outbox/.dry-published.json"


_DRY_PREFIX = "br-dry-"
_STALE_COPY_SECONDS = 24 * 3600


_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a Windows junction or symlink


def _is_link(path: str | os.PathLike) -> bool:
    """True for a symlink or a Windows junction / reparse point (looked at, never followed)."""
    try:
        if os.path.islink(path):
            return True
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        return True  # cannot tell: treat it as a link, so nothing is walked or changed


def _drop_link(path: str) -> None:
    """Remove the link itself, never its target."""
    try:
        os.rmdir(path)  # a junction or directory symlink
    except OSError:
        try:
            os.unlink(path)  # a file symlink
        except OSError:
            pass


def _clear_tree(folder: str) -> None:
    """Make files writable and remove every link under ``folder``; never goes through a link."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if _is_link(entry.path):
            _drop_link(entry.path)
            continue
        try:
            linked = not entry.is_dir(follow_symlinks=False) and os.lstat(entry.path).st_nlink > 1
        except OSError:
            linked = False
        if not linked:  # a hard link shares its inode with a file outside the copy: leave its mode
            try:
                os.chmod(entry.path, 0o700)
            except OSError:
                pass
        if entry.is_dir(follow_symlinks=False):
            _clear_tree(entry.path)


def _remove_tree(root: Path) -> None:
    """Delete a folder tree; receipts are read-only, so clear that first. Never raises.

    A link at any depth is removed itself and never followed, so its target keeps its files and
    their read-only flags. ``root`` itself being a link is left alone.
    """
    if _is_link(root):
        return
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    _clear_tree(str(root))
    shutil.rmtree(root, ignore_errors=True)


def sweep_stale_copies(now: float | None = None) -> int:
    """FIX61/FIX64: remove stale dry-run copies a killed dry run left in the temp area; return how many.

    Only a real folder (not a symlink or junction) in the temp area whose name starts with
    ``br-dry-``, that holds the sentinel file a dry run writes into its own copy, and that was
    last changed over a day ago; a copy of a run still alive is younger. A ``br-dry-*`` folder
    without the sentinel (someone else's) is never touched. Never raises.
    """
    import time
    cutoff = (time.time() if now is None else now) - _STALE_COPY_SECONDS
    removed = 0
    try:
        found = sorted(Path(tempfile.gettempdir()).glob(_DRY_PREFIX + "*"))
    except OSError:
        return 0
    for item in found:
        try:
            if (_is_link(item) or not item.is_dir() or item.stat().st_mtime >= cutoff
                    or _is_link(item / _DRY_SENTINEL) or not (item / _DRY_SENTINEL).is_file()):
                continue
        except OSError:
            continue
        _remove_tree(item)
        removed += not item.exists()
    return removed


class _DrySandbox:
    """The throwaway home of one dry run; the real home is protected while it lives."""

    def __init__(self) -> None:
        self.real_home = paths.home()
        self.real_env = os.environ.get("BR_HOME")
        sweep_stale_copies()
        self.root = Path(tempfile.mkdtemp(prefix=_DRY_PREFIX))
        util.atomic_write(self.root / _DRY_SENTINEL, b"dry-run copy\n")
        self.active = False
        self.copied: set[Path] = set()

    def _skip(self, relative: Path) -> bool:
        name = relative.parts[0]
        if name in _SANDBOX_SKIP or name.startswith(paths.DB_NAME):
            return True
        return relative.name.startswith("brokerrights.log") or ".tmp-" in relative.name

    def enter(self) -> None:
        source = self.real_home / paths.DB_NAME
        if source.is_file():
            origin = db.connect(source)
            try:
                target = sqlite3.connect(str(self.root / paths.DB_NAME))
                try:
                    origin.backup(target)
                finally:
                    target.close()
            finally:
                origin.close()
        # FIX66: the last dry run's letters are not copied in, so this run writes them again
        # (fresh) instead of skipping their names; a letter that is not one of them stays.
        earlier = {path.relative_to(self.real_home) for path in self._removable()}
        for folder, _dirs, names in os.walk(self.real_home):
            for name in names:
                path = Path(folder) / name
                relative = path.relative_to(self.real_home)
                if not self._skip(relative) and relative not in earlier:
                    util.atomic_write(self.root / relative, path.read_bytes())
                    self.copied.add(relative)
        for name in paths.SUBFOLDERS:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        paths.protect(self.real_home)
        self.active = True
        os.environ["BR_HOME"] = str(self.root)

    def leave(self) -> None:
        """Point the process back at the real home and lift the guard (safe to repeat)."""
        if not self.active:
            return
        self.active = False
        paths.unprotect()
        if self.real_env is None:
            os.environ.pop("BR_HOME", None)
        else:
            os.environ["BR_HOME"] = self.real_env

    def _publishable(self, relative: Path) -> bool:
        """Only a file the dry run created itself: a dry letter in ``outbox/`` or a report."""
        if self._skip(relative) or relative in self.copied:
            return False
        if relative.parts[0] == "outbox":
            return len(relative.parts) == 2 and relative.suffix == ".eml"
        return True

    def _previous_dry_letters(self) -> dict[str, str]:
        """Letters the last dry run published, from its marker: ``{file name: sha256}``."""
        try:
            raw = json.loads((self.real_home / _DRY_MARKER).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items()}

    def _removable(self) -> list[Path]:
        """Earlier dry letters still unchanged on disk; a real or edited letter never matches."""
        found = []
        for name, digest in self._previous_dry_letters().items():
            path = self.real_home / "outbox" / name
            if Path(name).name != name or not name.endswith(".eml") or not path.is_file():
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                found.append(path)
        return found

    def _new_letters(self) -> list[Path]:
        letters = []
        earlier = set(self._removable())  # FIX66: replaced by this run, so they count as new
        for item in sorted((self.root / "outbox").glob("*.eml")):
            relative = item.relative_to(self.root)
            real = self.real_home / relative
            if self._publishable(relative) and (not real.exists() or real in earlier):
                letters.append(item)
        return letters

    def cap_warning(self) -> str | None:
        """The warning for letters the cap will withhold, or None; read before the report."""
        kept = len(list((self.real_home / "outbox").glob("*.eml"))) - len(self._removable())
        withheld = len(self._new_letters()) - max(MAX_DRY_LETTERS - kept, 0)
        if withheld <= 0:
            return None
        return (f"{withheld} dry letter(s) were not written to the outbox: the cap is "
                f"{MAX_DRY_LETTERS} letters; remove old letters or raise the cap")

    def publish(self, data, report_path):
        """Copy the dry letters and the run report home; return both with real paths.

        Never overwrites: a real-home file that exists is left alone, so a copy made at the
        start of the run can never replace what a human command changed meanwhile (FIX53).
        The previous dry run's letters (named in a marker this method writes) are removed
        first, so the outbox holds the latest dry letters only (FIX59).
        """
        self.leave()
        for old in self._removable():
            old.unlink()
        room = MAX_DRY_LETTERS - len(list((self.real_home / "outbox").glob("*.eml")))
        published: dict[str, str] = {}
        for name in _SANDBOX_OUTPUTS:
            for folder, _dirs, names in os.walk(self.root / name):
                for item in sorted(names):
                    path = Path(folder) / item
                    relative = path.relative_to(self.root)
                    target = self.real_home / relative
                    if not self._publishable(relative) or target.exists():
                        continue
                    content = path.read_bytes()
                    if name == "outbox":
                        if room <= 0:
                            continue
                        room -= 1
                        published[item] = hashlib.sha256(content).hexdigest()
                    util.atomic_write(target, content)
        util.atomic_write(self.real_home / _DRY_MARKER,
                          json.dumps(published, sort_keys=True).encode("utf-8"))
        return self._remap(data), self._remap(report_path)

    def _remap(self, value):
        if isinstance(value, str):
            return value.replace(str(self.root), str(self.real_home))
        if isinstance(value, dict):
            return {key: self._remap(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._remap(item) for item in value]
        return value

    def discard(self) -> None:
        """Delete the copy; receipts are read-only, so clear that first. Raise if it stays."""
        self.leave()
        _remove_tree(self.root)
        if self.root.exists():
            raise OSError(f"dry-run copy could not be removed: {self.root}")


def _execute(*, send, home=None, allow_network=False, offline=False):
    """Run one routine and return ``(exit_code, report_data, report_path)``."""
    leftover: list[str] = []
    outcome = _execute_run(send=send, home=home, allow_network=allow_network,
                           offline=offline, leftover=leftover)
    if leftover:
        # loud, not swallowed: the copy holds personal data outside the private home.  A person
        # gets the reason and the path on stderr; the agent view and --json get the reason only.
        from . import agentview

        reason, _sep, where = leftover[0].partition(": ")
        if agentview.is_person():
            print(f"{reason}: {where}", file=sys.stderr)
        else:
            print(reason, file=sys.stderr)
        data = dict(outcome[1]) if isinstance(outcome[1], dict) else {}
        earlier = str(data.get("error") or "")
        data["error"] = f"{earlier}; {reason}" if earlier else reason
        code = int(outcome[0])
        # a copy left behind is an error whatever the run's own code was (0, 10, 20, 30, 40,
        # 50): exit 1 (documented)
        code = 1
        if "exit_code" in data:
            data["exit_code"] = code
        return code, data, outcome[2]
    return outcome


def _execute_run(*, send, home, allow_network, offline, leftover):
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
    sandbox: _DrySandbox | None = None

    try:
        if not send:
            sandbox = _DrySandbox()
            sandbox.enter()
            util.acquire_run_lock()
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
                if sandbox is not None:
                    cap_note = sandbox.cap_warning()
                    if cap_note:
                        ctx.warnings.append(cap_note)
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
                if name == "followup" and ctx.send and _followup_clean(result):
                    _mark_followup(conn, run_id)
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
        if sandbox is not None:
            data, report_path = sandbox.publish(data, report_path)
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
        if sandbox is not None:
            try:
                sandbox.discard()
            except OSError as exc:
                leftover.append(util.redact(str(exc)))
                # the path goes to a person on stderr (``_execute``), never into the log stream
                logger.error("auto: %s", leftover[0].partition(": ")[0])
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


def _followup_clean(result) -> bool:
    """R35: did the followup step return without failing there?  No ``error`` of the step, and no ``error`` of the complaint
    hook (``followup.step`` ``hooks``, key ``brokerrights.complaints``).  R36 (review 35, finding 1): the hook's ``failed``
    count is not read.  ``complaints.build_ready`` counts a pack that could not be built over every case of the run, so one
    case whose pack fails on every run would keep every run unmarked and hold back the closing advice of every other case.
    A pack still owed is a property of its own case instead (``complaints.pack_owed``, read by ``tasks._stuck_advice``).
    The breach hook is not read: a failed breach lookup leaves no work on a case."""
    if not isinstance(result, dict) or _recorded_error(result):
        return False
    hooks = result.get("hooks") or {}
    packs = hooks.get("brokerrights.complaints") if isinstance(hooks, dict) else None
    if isinstance(packs, dict) and packs.get("error"):
        return False
    return True


def _mark_followup(conn, run_id: int) -> None:
    """R35: mark the run row once its followup step returned without an error in a send run (``followup_ok = 1``, migration
    0010; the steps list in ``summary_json`` also names a failed step).  ``tasks._run_reached_followup`` reads it with the
    run's ``started_at``: a stuck letter's task advises ``cases close`` only after such a run started after the case last
    changed.  A failure here is logged and leaves the flag 0, which only delays that advice."""
    try:
        conn.execute("UPDATE runs SET followup_ok = 1 WHERE id = ?", (run_id,))
    except Exception as exc:
        logger.error("could not mark the run row: %s", util.redact(str(exc)))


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
