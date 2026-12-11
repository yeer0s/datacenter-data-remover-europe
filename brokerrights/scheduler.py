"""``scheduler-setup``: the human-only command that makes the scheduler token.

It writes a random token to ``$BR_HOME/scheduler.token`` and records its
SHA-256 in a hash-chained ``scheduler_setup`` receipt (FIX35).  The send gate
checks the presented token against the LATEST such receipt, so a hand-made
token file with no receipt proves nothing, and a second setup retires the old
token.  The command then prints the scheduled-task line that points
``BR_HOME`` and ``BR_SCHEDULER_TOKEN_FILE`` at the home and the token.  It
registers nothing.  The token and its path are printed only to a person at a
terminal; the command refuses under ``BR_AGENT`` and without a terminal,
before it prints anything.

The proof stops accidental sends and an agent that follows its instructions.
It is not a wall against a process running as the same user; the real
separation is that the mail password is not in the agent's environment.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import shlex
import sqlite3
import sys
from pathlib import Path

from . import db, paths, receipts, safety, util

TOKEN_NAME = "scheduler.token"
STAGING_NAME = "scheduler.token.new"
PHRASE = "INSTALL SCHEDULER"
RECEIPT_KIND = "scheduler_setup"
#: ``meta`` key set when a non-agent send was refused for want of proof (H022).
REFUSED_KEY = "scheduler_refused_on"
#: ``schtasks /TR`` accepts at most 261 characters.
SCHTASKS_TR_LIMIT = 261
_BACKSLASH = chr(92)


def token_path():
    return paths.home() / TOKEN_NAME


def _staging_path():
    return paths.home() / STAGING_NAME


def _write_private(path, data: bytes) -> None:
    """``util.atomic_write`` (0600) plus a ``chmod``; Windows does not enforce the mode."""
    util.atomic_write(path, data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


SEND_REFUSED_MESSAGE = (
    "sending is for the person or the installed scheduler only; "
    "do not retry; ask the person"
)


def latest_setup():
    """The latest ``scheduler_setup`` receipt as ``{"token_sha256", "date"}``, or ``None``.

    Reads the database only if it already exists (it never creates one) and
    answers ``None`` on any database error, so a missing or old database means
    "never set up".
    """
    db_file = db.default_path()
    if not db_file.exists():
        return None
    try:
        conn = db.connect(db_file)
    except (sqlite3.Error, OSError):
        return None
    try:
        row = conn.execute(
            "SELECT meta_json, created_at FROM receipts WHERE kind = ? "
            "ORDER BY seq DESC LIMIT 1", (RECEIPT_KIND,)).fetchone()
        if row is None:
            return None
        digest = str(json.loads(row[0])["token_sha256"])
        return {"token_sha256": digest, "date": str(row[1])[:10]}
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return None
    finally:
        conn.close()


def setup_text() -> str:
    """One line for ``status`` and the report: the set-up date, or ``never set up``."""
    info = latest_setup()
    if info is None:
        return "scheduler proof never set up"
    return f"scheduler proof set up on {info['date']}"


def send_proof() -> str:
    """Who may send now: ``person``, ``scheduler`` or ``none``.

    The one function behind both the send gate and ``status``.  ``BR_AGENT``
    always gives ``none``.  The scheduler proof is a readable file named by
    ``BR_SCHEDULER_TOKEN_FILE`` whose SHA-256 equals the hash in the latest
    ``scheduler_setup`` receipt.
    """
    if os.environ.get("BR_AGENT"):
        return "none"
    if safety.person_possible():
        return "person"
    named = os.environ.get("BR_SCHEDULER_TOKEN_FILE")
    if not named:
        return "none"
    try:
        token = Path(named).read_bytes().strip()
    except (OSError, ValueError):
        return "none"
    info = latest_setup()
    if info is None or not token:
        return "none"
    if hmac.compare_digest(util.sha256_hex(token).encode("ascii"),
                           info["token_sha256"].encode("ascii", "replace")):
        return "scheduler"
    return "none"


def note_send_result(conn, proof: str) -> None:
    """Record a refusal for health (H022) on the next run; clear it on a good scheduler proof."""
    try:
        if proof == "none" and not os.environ.get("BR_AGENT"):
            db.meta_set(conn, REFUSED_KEY, util.today_local().isoformat())
        elif proof == "scheduler":
            conn.execute("DELETE FROM meta WHERE key = ?", (REFUSED_KEY,))
    except sqlite3.Error:
        pass


def _drop(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def install_token(conn, token: str) -> bool:
    """Make *token* the scheduler token; return ``True`` when one was replaced.

    Order that never leaves a mismatched pair: stage the token file, store the
    receipt, then rename the staged file over the token file.  If the receipt
    cannot be stored, the staged file is removed and nothing else has changed.
    If the final rename fails, a receipt restating the old token's hash puts
    the pair back in step.
    """
    target = token_path()
    staging = _staging_path()
    data = token.encode("ascii")
    old_hash = None
    try:
        old_hash = util.sha256_hex(target.read_bytes().strip())
    except OSError:
        pass
    try:
        _write_private(staging, data)
        receipts.store(conn, RECEIPT_KIND, None,
                       {"token_sha256": util.sha256_hex(data),
                        "set_up_on": util.today_local().isoformat()})
    except BaseException:
        _drop(staging)
        raise
    try:
        os.replace(staging, target)
    except BaseException:
        _drop(staging)
        if old_hash is not None:
            try:
                receipts.store(conn, RECEIPT_KIND, None,
                               {"token_sha256": old_hash, "restored": True,
                                "set_up_on": util.today_local().isoformat()})
            except Exception:
                pass
        raise
    return old_hash is not None


def task_lines(token_file) -> list[str]:
    """The scheduled-task lines for the person to register (the form in SKILL.md).

    Both lines carry ``BR_HOME`` and ``BR_SCHEDULER_TOKEN_FILE``.  When the
    ``schtasks /TR`` value would pass 261 characters, a wrapper ``.cmd`` file
    is printed instead and the task runs that.
    """
    home = paths.home()
    log = home / "reports" / "cron.log"
    bs = _BACKSLASH
    project = _project_dir()
    cron_quote = lambda value: shlex.quote(str(value)).replace("%", bs + "%")  # noqa: E731
    cron = (f"  0 9 * * * cd {cron_quote(project)} && BR_HOME={cron_quote(home)} "
            f"BR_SCHEDULER_TOKEN_FILE={cron_quote(token_file)} "
            f"python -m brokerrights auto --send --json >> {cron_quote(log)} 2>&1")
    run = f'python -m brokerrights auto --send --json >> "{log}" 2>&1'
    direct = (f"cmd /c cd /d {_cmd_path(project)} && {_cmd_set('BR_HOME', home)}&& "
              f"{_cmd_set('BR_SCHEDULER_TOKEN_FILE', token_file)}&& {run}")
    # Inner quotes are escaped so a path with a space does not split the /TR value.
    direct_tr = direct.replace('"', bs + '"')
    lines = ["cron:", cron, "Windows Task Scheduler:"]
    if len(direct_tr) <= SCHTASKS_TR_LIMIT:
        lines.append(f'  schtasks /Create /SC DAILY /ST 09:00 /TN brokerrights /TR "{direct_tr}"')
        return lines
    wrapper = f"%USERPROFILE%{bs}brokerrights-auto.cmd"
    wrapper_tr = f'{bs}"{wrapper}{bs}"'
    # cmd expands %USERPROFILE% before schtasks sees it: measure the real path.
    profile = os.environ.get("USERPROFILE") or f"C:{bs}Users{bs}<name>"
    real_tr = f'{bs}"{profile}{bs}brokerrights-auto.cmd{bs}"'
    lines += [
        f"  The one-line task would pass {SCHTASKS_TR_LIMIT} characters, so use a wrapper file.",
        f"  Create {wrapper} with these lines:",
        "    @echo off",
        f"    cd /d {_cmd_path(project, always=True)}",
        f"    {_cmd_set('BR_HOME', home)}",
        f"    {_cmd_set('BR_SCHEDULER_TOKEN_FILE', token_file)}&& {run}",
        f'  schtasks /Create /SC DAILY /ST 09:00 /TN brokerrights /TR "{wrapper_tr}"',
    ]
    if len(real_tr) > SCHTASKS_TR_LIMIT:
        lines.append(f"  Even the wrapper path passes {SCHTASKS_TR_LIMIT} characters: "
                     "create the wrapper in a shorter folder and point /TR at it.")
    return lines


def _project_dir() -> Path:
    """The folder ``python -m brokerrights`` runs from (the one holding ``brokerrights/``)."""
    return Path(__file__).resolve().parent.parent


def _cmd_unsafe(value: str) -> bool:
    return any(ch in value for ch in ' &|<>^%()!"')


def _cmd_path(path, always: bool = False) -> str:
    text = str(path)
    return f'"{text}"' if always or _cmd_unsafe(text) else text


def _cmd_set(name: str, value) -> str:
    text = str(value)
    return f'set "{name}={text}"' if _cmd_unsafe(text) else f"set {name}={text}"


def cmd_scheduler_setup(args) -> dict:
    safety.refuse_unless_person_possible("scheduler-setup")
    safety.require_human("scheduler setup", PHRASE)
    target = token_path()
    token = secrets.token_urlsafe(32)
    conn = db.connect()
    try:
        db.migrate(conn)
        rotated = install_token(conn, token)
    finally:
        conn.close()

    out = sys.stderr if getattr(args, "json", False) else sys.stdout
    verb = "replaced" if rotated else "written"
    print(f"Token file {verb}: {target}", file=out)
    print("The file holds a secret. Windows does not enforce the file mode; keep the folder private.",
          file=out)
    print("This proof stops accidental sends and an agent that follows its instructions. "
          "It is not a wall against a process running as you.", file=out)
    print("Keep BR_SMTP_PASSWORD out of your login shell and the agent's environment: "
          "set it only for the scheduled task or one command.", file=out)
    print("Register this line yourself, for the person only. This command does not register anything:",
          file=out)
    for line in task_lines(target):
        print(line, file=out)
    return {"token_file_written": True, "rotated": rotated}


def register(subparsers) -> None:
    from . import cli

    parser = subparsers.add_parser(
        "scheduler-setup", help="write the scheduler token file (human only)",
        parents=[cli.common_parser()])
    parser.set_defaults(func=cmd_scheduler_setup, command="scheduler-setup")
