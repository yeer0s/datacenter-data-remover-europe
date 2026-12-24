"""Command-line interface, exit codes and the JSON envelope (PLAN.md WP01).

``main`` builds the parser from :data:`COMMAND_MODULES`, applies the global
``--json`` / ``--home`` flags, dispatches to the selected command and turns the
result (or a :class:`~brokerrights.errors.BrError`) into the exit code and,
with ``--json``, one JSON envelope line on stdout.

Later work packages add a command by adding one line to :data:`COMMAND_MODULES`
pointing at a module that exposes ``register(subparsers)``, and by appending a
callable to :data:`status_providers` when they have fields for ``status``.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import logging
import logging.handlers
import os
import sys
import traceback
from pathlib import Path

from . import __version__, agentview, config, db, paths, safety, util
from . import errors
from .errors import BrError, NotReady

# Top-level command name -> module path exposing ``register(subparsers)``.
# WP01 registers its own commands here; later WPs add one line each.
COMMAND_MODULES: dict[str, str] = {
    "init": "brokerrights.cli",
    "version": "brokerrights.cli",
    "stop": "brokerrights.cli",
    "resume": "brokerrights.cli",
    "unlock": "brokerrights.cli",
    "status": "brokerrights.cli",
    "db": "brokerrights.db",
    "receipts": "brokerrights.receipts",
    "brokers": "brokerrights.brokers",
    "subject": "brokerrights.subjects",
    "consent": "brokerrights.consent",
    "legal": "brokerrights.legal",
    "samples": "brokerrights.drafting",
    "report": "brokerrights.report",
    "auto": "brokerrights.routine",
    "classify": "brokerrights.classify",
    "cases": "brokerrights.followup",
    "incidents": "brokerrights.followup",
    "tasks": "brokerrights.tasks",
    "complaint": "brokerrights.complaints",
    "health": "brokerrights.health",
    "doctor": "brokerrights.health",
    "refresh": "brokerrights.refresh",
    "learn": "brokerrights.learn",
    "exposure": "brokerrights.exposure",
    "adchoices": "brokerrights.adchoices",
    "scheduler-setup": "brokerrights.scheduler",
}

# Later WPs append callables returning a dict of extra ``status`` fields.
status_providers: list = []

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_LOG_MAX_BYTES = 1_000_000
_LOG_BACKUPS = 5


class _RedactFilter(logging.Filter):
    """Run :func:`util.redact` over every log record (PLAN.md rule 9)."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = util.redact(message)
        record.args = ()
        return True


def _setup_logging() -> None:
    """Send the ``brokerrights`` log to ``$BR_HOME/reports/brokerrights.log``.

    The folder is created by ``init``; before that (or if it cannot be
    created) a ``NullHandler`` keeps the CLI quiet instead of creating a home
    folder for a read-only command.  The handler rotates at 5 x 1 MB.
    """
    package_logger = logging.getLogger("brokerrights")
    for handler in list(package_logger.handlers):
        package_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    package_logger.setLevel(logging.INFO)
    package_logger.propagate = False

    handler: logging.Handler
    root = paths.home()
    if not root.is_dir():
        handler = logging.NullHandler()
    else:
        log_dir = root / "reports"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                log_dir / "brokerrights.log",
                maxBytes=_LOG_MAX_BYTES,
                backupCount=_LOG_BACKUPS,
                encoding="utf-8",
            )
        except OSError:
            handler = logging.NullHandler()

    handler.addFilter(_RedactFilter())
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    package_logger.addHandler(handler)


def _close_logging() -> None:
    """Detach and close the file handler at the end of one CLI run.

    A command is a short-lived process, but tests call :func:`main` in-process;
    closing here releases the log file on Windows so a temporary home can be
    removed.  The next :func:`main` configures logging again.
    """
    package_logger = logging.getLogger("brokerrights")
    for handler in list(package_logger.handlers):
        package_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    package_logger.addHandler(logging.NullHandler())


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def common_parser() -> argparse.ArgumentParser:
    """Return a parent parser carrying the global flags for a subcommand.

    A subparser repeats ``--json`` and ``--home`` so both
    ``brokerrights --json version`` and ``brokerrights version --json`` work;
    ``SUPPRESS`` defaults stop the subparser from overwriting a value the main
    parser already set.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print one JSON envelope on stdout",
    )
    common.add_argument(
        "--home",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="home folder for this process (sets BR_HOME)",
    )
    return common


def _add_leaf(subparsers, name: str, help_text: str, common):
    return subparsers.add_parser(name, help=help_text, parents=[common])


def register(subparsers) -> None:
    """Register the commands that belong to WP01."""
    common = common_parser()

    parser = _add_leaf(subparsers, "init", "create the home folder and defaults", common)
    parser.set_defaults(func=cmd_init)

    parser = _add_leaf(subparsers, "version", "print the version", common)
    parser.set_defaults(func=cmd_version)

    parser = _add_leaf(subparsers, "stop", "pause every external action", common)
    parser.add_argument("--reason", metavar="TEXT", default="", help="why it stopped")
    parser.set_defaults(func=cmd_stop)

    parser = _add_leaf(subparsers, "resume", "remove the kill switch (human only)", common)
    parser.set_defaults(func=cmd_resume)

    parser = _add_leaf(subparsers, "unlock", "remove a stale run lock (human only)", common)
    parser.set_defaults(func=cmd_unlock)

    parser = _add_leaf(subparsers, "status", "show home, kill, lock and safety state", common)
    parser.set_defaults(func=cmd_status)


def build_parser() -> argparse.ArgumentParser:
    """Build the full parser from :data:`COMMAND_MODULES`.

    WP22 ``skill_lint`` walks this parser to list every registered command.
    Each module path is imported and its ``register(subparsers)`` called once,
    so several command names may point at the same module.
    """
    parser = argparse.ArgumentParser(
        prog="brokerrights",
        description="Local, human-gated data-broker opt-out assistant.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one JSON envelope on stdout",
    )
    parser.add_argument(
        "--home",
        metavar="PATH",
        default=None,
        help="home folder for this process (sets BR_HOME)",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    seen: set[str] = set()
    for module_path in COMMAND_MODULES.values():
        if module_path in seen:
            continue
        seen.add(module_path)
        module = importlib.import_module(module_path)
        module.register(subparsers)

    return parser


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _wants_json(args) -> bool:
    return bool(getattr(args, "json", False))


def _read_first_line(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                return line.strip()
    except OSError:
        pass
    return ""


def _read_pid(path: Path) -> int | None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if text.isdigit():
                return int(text)
    except OSError:
        pass
    return None


def cmd_init(args) -> dict:
    """Create the home folder, ``config.toml`` and the safety rules once."""
    root = paths.ensure_home()
    config_path = root / paths.CONFIG_NAME
    config_created = False
    if not config_path.exists():
        util.atomic_write(config_path, config.DEFAULTS_PATH.read_bytes())
        config_created = True

    safety_path = root / safety.DEFAULTS_PATH.name
    safety_created = False
    if not safety_path.exists():
        safety.write_default_safety()
        safety_created = True

    # The home now exists, so the rotating log can be attached.
    _setup_logging()

    # WP02: create/open the database and apply pending migrations.  The
    # migration takes its own backup before it changes anything.
    conn = db.connect()
    try:
        db.migrate(conn)
        # WP04: a fresh home starts with the packaged broker seed.  An
        # existing table is never touched here; `brokers import` is the
        # human-only path for a later file.
        from . import brokers

        if conn.execute("SELECT COUNT(*) FROM brokers").fetchone()[0] == 0:
            brokers.import_seed(conn)
        # WP15: the verified authority entries.
        from . import authorities

        authorities.load(conn)
    finally:
        conn.close()

    data = {
        "home": str(root),
        "config": str(config_path),
        "safety": str(safety_path),
        "created": {
            "config": config_created,
            "safety": safety_created,
        },
    }
    if not _wants_json(args):
        print(f"home: {root}")
        print(f"config: {config_path}")
        print(f"safety: {safety_path}")
    return data


def cmd_version(args) -> dict:
    """Print the package version."""
    data = {"version": __version__}
    if not _wants_json(args):
        print(__version__)
    return data


def cmd_stop(args) -> dict:
    """Create the ``KILL`` file.  Always allowed, including for agents."""
    root = paths.home()
    reason = (getattr(args, "reason", "") or "").strip()
    stamp = util.utcnow_iso()
    kill_path = root / paths.KILL_NAME
    body = f"{reason}\n{stamp}\n" if reason else f"{stamp}\n"
    util.atomic_write(kill_path, body.encode("utf-8"))

    data = {"path": str(kill_path), "reason": reason, "stopped_at": stamp}
    if not _wants_json(args):
        print(f"stopped: {kill_path}")
    return data


def cmd_resume(args) -> dict:
    """Human-only: record the resume time, then remove ``KILL``."""
    safety.require_human("resume", "RESUME")
    root = paths.home()
    stamp = util.utcnow_iso()
    resume_path = root / "last_resume"
    util.atomic_write(resume_path, f"{stamp}\n".encode("utf-8"))

    kill_path = root / paths.KILL_NAME
    removed = False
    try:
        kill_path.unlink()
        removed = True
    except FileNotFoundError:
        pass

    data = {
        "path": str(kill_path),
        "resumed_at": stamp,
        "last_resume": str(resume_path),
        "removed": removed,
    }
    if not _wants_json(args):
        print(f"resumed at {stamp}")
    return data


def cmd_unlock(args) -> dict:
    """Human-only: remove ``run.lock`` when its pid is no longer alive."""
    safety.require_human("unlock", "UNLOCK")
    lock_path = paths.home() / paths.LOCK_NAME
    if not lock_path.exists():
        data = {"path": str(lock_path), "removed": False, "reason": "no lock"}
        if not _wants_json(args):
            print("no lock")
        return data

    pid = _read_pid(lock_path)
    if pid is not None and util.pid_alive(pid):
        raise NotReady("another run is active")

    try:
        lock_path.unlink()
        removed = True
    except FileNotFoundError:
        removed = False

    data = {"path": str(lock_path), "removed": removed, "pid": pid}
    if not _wants_json(args):
        print(f"unlocked: {lock_path}")
    return data


#: The stop reasons our own code writes (``heal`` and ``mailer``), as fixed codes for an agent.
_KILL_REASON_CODES = (("bounce rate ", "bounce_rate"), ("smtp auth failed", "smtp_auth"))


def kill_reason_code(reason: str) -> str:
    """A fixed-vocabulary code for a KILL reason; any other (free) text is ``other``."""
    for prefix, code in _KILL_REASON_CODES:
        if reason.startswith(prefix):
            return code
    return "other"


def cmd_status(args) -> dict:
    """Report home, kill, lock and safety-file state, plus provider fields."""
    root = paths.home()
    kill_path = root / paths.KILL_NAME
    kill_active = kill_path.exists()
    kill_reason = _read_first_line(kill_path) if kill_active else ""

    lock_path = root / paths.LOCK_NAME
    lock_present = lock_path.exists()
    lock_pid = _read_pid(lock_path) if lock_present else None
    lock_alive = bool(lock_pid is not None and util.pid_alive(lock_pid))

    safety_info: dict = {"valid": False}
    safety_file = root / safety.DEFAULTS_PATH.name
    try:
        safety.load_safety()
    except BrError as exc:
        safety_info = {"valid": False, "error": util.redact(exc.msg),
                       "error_code": "missing" if not safety_file.exists() else "invalid"}
    else:
        safety_info = {"valid": True, "sha256": safety.safety_sha256()}

    data = {
        "home": str(root),
        "home_exists": root.is_dir(),
        "kill": {"active": kill_active, "reason": kill_reason,
                 "reason_code": kill_reason_code(kill_reason) if kill_active else "none"},
        "lock": {
            "present": lock_present,
            "pid": lock_pid,
            "alive": lock_alive,
        },
        "safety": safety_info,
        "version": __version__,
        "agent_mode": not safety.person_possible(),
        "send_proof": importlib.import_module("brokerrights.scheduler").send_proof(),
        "scheduler_setup": importlib.import_module("brokerrights.scheduler").setup_text(),
    }

    for provider in status_providers:
        try:
            extra = provider()
        except Exception as exc:  # a provider must not break status
            # R42: our own words only.  A provider reads rows that hold broker and list text, and a KeyError or a
            # value error quotes it; ``provider_errors`` is a text field an agent reads.  The log keeps the full text.
            logging.getLogger("brokerrights").error("status provider failed: %s", util.redact(str(exc)))
            name = getattr(provider, "__qualname__", None) or type(provider).__name__
            data.setdefault("provider_errors", []).append(f"{name} failed: {type(exc).__name__}")
        else:
            if isinstance(extra, dict):
                data.update(extra)

    if not _wants_json(args):
        print(f"home: {root}")
        if kill_active:
            reason = f" ({kill_reason})" if kill_reason else ""
            print(f"kill: active{reason}")
        else:
            print("kill: off")
        if lock_present:
            if lock_alive:
                print(f"lock: held by pid {lock_pid} (alive)")
            else:
                print(f"lock: stale (pid {lock_pid})")
        else:
            print("lock: free")
        if safety_info.get("valid"):
            print("safety: ok")
        else:
            print(f"safety: invalid ({safety_info.get('error', 'missing')})")
        print(data["scheduler_setup"])
        print(f"version: {__version__}")
    return data


# ---------------------------------------------------------------------------
# Dispatch and the JSON envelope
# ---------------------------------------------------------------------------


def _split_result(result) -> tuple[int, dict]:
    """Turn a command result into ``(exit_code, data)``.

    A command may return a ``dict`` of data (exit 0), an ``int`` exit code, a
    ``(data, exit_code)`` pair, or ``None``.
    """
    if isinstance(result, tuple) and len(result) == 2:
        data, code = result
        if isinstance(code, int):
            return code, data or {}
    if isinstance(result, int):
        return result, {}
    if result is None:
        return errors.OK, {}
    return errors.OK, result


def _envelope(
    command: str,
    exit_code: int,
    data: dict,
    warnings: list | None = None,
    human_tasks_open: int = 0,
) -> dict:
    return {
        "ok": exit_code == errors.OK,
        "command": command,
        "exit_code": exit_code,
        "data": data,
        "warnings": list(warnings or []),
        "human_tasks_open": int(human_tasks_open),
    }


def _emit(envelope: dict) -> None:
    # ASCII escapes keep the one-line envelope printable on consoles whose
    # encoding cannot represent a broker name (e.g. cp1252 on Windows); the
    # parsed JSON is unchanged.
    print(json.dumps(envelope, ensure_ascii=True))


def main(argv=None) -> int:
    """Run one command and return its exit code (PLAN.md WP01)."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return errors.OK
        if isinstance(code, int):
            return code
        return errors.USAGE

    home_arg = getattr(args, "home", None)
    if home_arg:
        os.environ["BR_HOME"] = str(Path(home_arg).expanduser().resolve())

    _setup_logging()

    command = getattr(args, "command", "") or ""
    want_json = _wants_json(args)
    func = getattr(args, "func", None)
    # D2: asked once, before any output is captured.  A non-person gets only what
    # ``agentview`` allowlists for the command: its own prints are discarded and its returned
    # data is rebuilt field by field.  A person at a terminal sees everything, as before.
    person = agentview.is_person()

    try:
        if func is None:
            if want_json:
                _emit(
                    _envelope(
                        command,
                        errors.USAGE,
                        {"error": "no command given"},
                    )
                )
            else:
                parser.print_help()
            return errors.USAGE

        try:
            if person:
                result = func(args)
            elif command in agentview.HUMAN_ONLY:
                # Run on the real streams, so its gate sees the real stdout and refuses when
                # it is piped; returning normally means a person confirmed it: nothing is hidden.
                result = func(args)
                person = True
            else:
                shown_out, shown_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(shown_out), contextlib.redirect_stderr(shown_err):
                    result = func(args)
            exit_code, data = _split_result(result)
        except BrError as exc:
            message = util.redact(exc.msg)
            if not person:
                message = agentview.scrub_text(message)
            logging.getLogger("brokerrights").error("%s", message)
            if want_json:
                _emit(_envelope(command, exc.exit_code, {"error": message}))
            else:
                print(message, file=sys.stderr)
            return exc.exit_code
        except Exception:
            message = util.redact(traceback.format_exc())
            logging.getLogger("brokerrights").error(
                "unexpected error\n%s", message
            )
            if want_json:
                _emit(
                    _envelope(
                        command,
                        errors.UNEXPECTED,
                        {"error": "unexpected error, see log"},
                    )
                )
            else:
                print("unexpected error, see log", file=sys.stderr)
            return errors.UNEXPECTED

        if not person:
            data = agentview.scrub(command, data)
            if not want_json:
                shown = agentview.render_text(data)
                if shown:
                    print(shown)
        if want_json:
            _emit(_envelope(command, exit_code, data))
        return exit_code
    finally:
        _close_logging()
