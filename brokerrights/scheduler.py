"""``scheduler-setup``: the human-only command that makes the scheduler token (FIX28).

It writes a random token to ``$BR_HOME/scheduler.token`` and its SHA-256 to
``$BR_HOME/scheduler.token.sha256``, then prints the scheduled-task line that
points ``BR_SCHEDULER_TOKEN_FILE`` at the token file.  It registers nothing.
The token and its path are printed only to a person at a terminal; the command
refuses under ``BR_AGENT`` and without a terminal, before it prints anything.
"""

from __future__ import annotations

import hmac
import os
import secrets
import sys
from pathlib import Path

from . import paths, safety, util

TOKEN_NAME = "scheduler.token"
HASH_NAME = "scheduler.token.sha256"
PHRASE = "INSTALL SCHEDULER"


def token_path():
    return paths.home() / TOKEN_NAME


def hash_path():
    return paths.home() / HASH_NAME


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


def send_proof() -> str:
    """Who may send now: ``person``, ``scheduler`` or ``none``.

    The one function behind both the send gate and ``status``.  ``BR_AGENT``
    always gives ``none``.  The scheduler proof is a readable file named by
    ``BR_SCHEDULER_TOKEN_FILE`` whose SHA-256 equals the stored hash.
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
        stored = hash_path().read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return "none"
    if token and hmac.compare_digest(util.sha256_hex(token).encode("ascii"),
                                     stored.encode("ascii", "replace")):
        return "scheduler"
    return "none"


def task_lines(token_file) -> list[str]:
    """The scheduled-task lines for the person to register (the form in SKILL.md)."""
    return [
        "cron:",
        f"  0 9 * * * cd /path && BR_SCHEDULER_TOKEN_FILE={token_file} "
        "python -m brokerrights auto --send --json >> ~/.brokerrights/reports/cron.log 2>&1",
        "Windows Task Scheduler:",
        '  schtasks /Create /SC DAILY /ST 09:00 /TN brokerrights /TR "cmd /c cd /d C:\\path && '
        f"set BR_SCHEDULER_TOKEN_FILE={token_file}&& python -m brokerrights auto --send --json "
        '>> %USERPROFILE%\\.brokerrights\\reports\\cron.log 2>&1"',
    ]


def cmd_scheduler_setup(args) -> dict:
    safety.refuse_unless_person_possible("scheduler-setup")
    safety.require_human("scheduler setup", PHRASE)
    target = token_path()
    rotated = target.exists()
    token = secrets.token_urlsafe(32)
    _write_private(target, token.encode("ascii"))
    _write_private(hash_path(), (util.sha256_hex(token.encode("ascii")) + "\n").encode("ascii"))

    out = sys.stderr if getattr(args, "json", False) else sys.stdout
    verb = "replaced" if rotated else "written"
    print(f"Token file {verb}: {target}", file=out)
    print("The file holds a secret. Windows does not enforce the file mode; keep the folder private.",
          file=out)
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
