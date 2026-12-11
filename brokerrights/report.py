"""The run report: one JSON file and one text file per run (PLAN.md WP09a).

``report.write(ctx)`` works on any object that carries the ``RunContext``
attributes (``conn``, ``cfg``, ``safety``, ``send``, ``today``, ``run_id``,
``results``, ``warnings``, ``stop_reason`` and, once WP09b adds it,
``network``).  Nothing here sends mail or changes a request; it only reads the
database and writes the two report files through :func:`util.atomic_write`.

The JSON never holds a subject name, a subject email or a message body:
subjects are known only by label and brokers by id.  Every string that enters
the report (step results, warnings) is passed through :func:`util.redact`, so
an address that slipped into a step's message becomes ``<email>``.

The module also registers ``report last``, which prints the newest report.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
from pathlib import Path

from . import errors, paths, receipts, scheduler, util

logger = logging.getLogger(__name__)

#: Prefix of every report file (``run-<yyyymmdd-HHMMSS>.json``).
REPORT_PREFIX = "run-"

#: Folder under ``$BR_HOME`` that holds the reports (created by ``init``).
REPORT_FOLDER = "reports"

#: The letters block, with every counter present even when it is zero.
LETTER_KEYS = ("planned", "drafted", "sent", "dry_written", "bounced", "unknown")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _mode(ctx) -> str:
    """Return ``"send"`` for a real run, ``"dry"`` otherwise."""
    return "send" if getattr(ctx, "send", False) else "dry"


def _stamp(value) -> str:
    """Render a value as an ISO-8601 string (timestamps are already strings)."""
    if value is None:
        return ""
    if isinstance(value, _dt.datetime):
        return value.isoformat(timespec="seconds")
    return str(value)


def _jsonable(value):
    """Turn a step result into JSON-safe data with every string redacted."""
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return util.redact(value)
    return util.redact(str(value))


def _count_by(conn, sql: str, params=()) -> dict:
    """Run a ``key, COUNT(*)`` query and return an ordered plain dict."""
    grouped: dict[str, int] = {}
    for row in conn.execute(sql, params).fetchall():
        grouped[str(row[0])] = int(row[1])
    return grouped


def _open_tasks(conn) -> int:
    """Return the number of open human tasks (exit code 10 depends on it)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM human_tasks WHERE status = 'open'"
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _receipts_block(conn) -> dict:
    """Return ``{"rows": n, "chain_rows": m, "head": hash}``.

    ``rows`` counts the receipts of requests (the adchoices receipt is not a request);
    ``chain_rows`` counts the whole chain and ``head`` is the real chain head, so
    ``chain_rows`` is the number that matches ``head``.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE kind <> 'adchoices_optout'"
    ).fetchone()
    rows = int(row[0]) if row is not None else 0
    chain_row = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()
    chain_rows = int(chain_row[0]) if chain_row is not None else 0
    head_row = conn.execute(
        "SELECT row_hash FROM receipts ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    head = str(head_row[0]) if head_row is not None else receipts.GENESIS
    return {"rows": rows, "chain_rows": chain_rows, "head": head}


# ---------------------------------------------------------------------------
# The report body
# ---------------------------------------------------------------------------


def _scope_block(ctx) -> dict:
    """Per-group broker counts for the report (``brokers.scope_summary``)."""
    from . import brokers

    try:
        return brokers.scope_summary(ctx.conn, ctx.cfg)
    except Exception:
        return {}


def snapshot(ctx) -> dict:
    """Build the report JSON for *ctx* without writing anything.

    The counters describe the database **after** the run's steps, which is what
    the report is for.  ``incidents_new`` is limited to incidents opened at or
    after ``ctx.started_at`` when that attribute is present.
    """
    conn = ctx.conn
    today = getattr(ctx, "today", None) or util.today_local()
    warnings = [util.redact(str(item)) for item in (getattr(ctx, "warnings", []) or [])]
    results = getattr(ctx, "results", None) or {}
    refused = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (scheduler.REFUSED_KEY,)).fetchone()
    if refused is not None and refused[0]:
        warnings.append(
            f"H022 last scheduled send was refused: no valid scheduler proof (on {refused[0]}); "
            "the person runs 'scheduler-setup' and updates the task line")

    letters = {key: 0 for key in LETTER_KEYS}
    for state, count in _count_by(
        conn, "SELECT state, COUNT(*) FROM requests GROUP BY state"
    ).items():
        if state in ("planned", "drafted", "sent", "bounced"):
            letters[state] += count
        elif state == "send_unknown":
            letters["unknown"] += count
    row = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE direction = 'out' AND dry_run = 1"
    ).fetchone()
    letters["dry_written"] = int(row[0]) if row is not None else 0

    window_end = today + _dt.timedelta(days=7)
    from . import followup  # one outcome function for every view of a deadline (FIX71)

    deadlines_next_7_days = sum(
        1 for row in conn.execute(
            "SELECT * FROM deadlines WHERE status = 'open' AND due_date >= ? AND due_date <= ?",
            (today.isoformat(), window_end.isoformat())).fetchall()
        if followup.deadline_outcome(conn, row, today)[0] == "open")

    started_at = getattr(ctx, "started_at", None)
    if started_at:
        incidents = _count_by(
            conn,
            "SELECT kind, COUNT(*) FROM incidents WHERE opened_at >= ? "
            "GROUP BY kind",
            (_stamp(started_at),),
        )
    else:
        incidents = {}

    return {
        "run_id": getattr(ctx, "run_id", None),
        "scope": _scope_block(ctx),
        "mode": _mode(ctx),
        "started_at": _stamp(started_at) or _stamp(util.utcnow_iso()),
        "finished_at": _stamp(util.utcnow_iso()),
        "exit_code": exit_code(ctx),
        "steps": _jsonable(results),
        "letters": letters,
        "replies": {
            "by_class": _count_by(
                conn,
                "SELECT COALESCE(classification, 'unclassified'), COUNT(*) "
                "FROM messages WHERE direction = 'in' GROUP BY 1 ORDER BY 1",
            )
        },
        "cases": {
            "by_stage": _count_by(
                conn, "SELECT stage, COUNT(*) FROM cases GROUP BY stage ORDER BY stage"
            )
        },
        "human_tasks": {
            "by_kind": _count_by(
                conn,
                "SELECT kind, COUNT(*) FROM human_tasks "
                "WHERE status = 'open' GROUP BY kind ORDER BY kind",
            )
        },
        "deadlines_next_7_days": deadlines_next_7_days,
        "incidents_new": {"by_kind": incidents},
        "health": {"warnings": list(warnings)},
        "scheduler_setup": scheduler.setup_text(),
        "receipts": _receipts_block(conn),
        "warnings": list(warnings),
    }


def exit_code(ctx) -> int:
    """Return the run's exit code from *ctx* (PLAN.md WP09, exit codes).

    An explicit ``ctx.exit_code`` (set by :func:`brokerrights.routine.run` when
    a step stopped the run with a :class:`~brokerrights.errors.BrError`) wins.
    Otherwise: 50 when any step recorded an error or an action became
    ``unknown`` during this run, 10 while any human task is open, else 0.  An
    older ``unknown`` action only keeps its ``unknown_outcome`` task open, so
    it produces 10 here, not 50 (N14).
    """
    explicit = getattr(ctx, "exit_code", None)
    if isinstance(explicit, int) and not isinstance(explicit, bool):
        return explicit

    results = getattr(ctx, "results", None) or {}
    for result in results.values():
        if isinstance(result, dict) and result.get("error"):
            return errors.PARTIAL

    preflight = results.get("preflight")
    if isinstance(preflight, dict):
        if int(preflight.get("recovered_unknown", 0) or 0) > 0:
            return errors.PARTIAL

    send = results.get("send")
    if isinstance(send, dict):
        if int(send.get("unknown", 0) or 0) > 0:
            return errors.PARTIAL

    if _open_tasks(ctx.conn) > 0:
        return errors.HUMAN_WAITING
    return errors.OK


# ---------------------------------------------------------------------------
# Writing the two files
# ---------------------------------------------------------------------------


def _format_block(name: str, value) -> str:
    """Render one block of the text report (``none`` for an empty mapping)."""
    if isinstance(value, dict):
        if not value:
            return f"{name}: none"
        lines = [f"{name}:"]
        for key in sorted(value):
            lines.append(f"  {key}: {json.dumps(value[key], ensure_ascii=False)}")
        return "\n".join(lines)
    return f"{name}: {json.dumps(value, ensure_ascii=False)}"


def _text(data: dict) -> str:
    """Render the human-readable half of the report."""
    letters = data["letters"]
    counters = " ".join(f"{key}={letters[key]}" for key in LETTER_KEYS)
    lines = [
        "brokerrights run report",
        f"run_id: {data['run_id']}",
        f"mode: {data['mode']}",
        f"started_at: {data['started_at']}",
        f"finished_at: {data['finished_at']}",
        f"exit_code: {data['exit_code']}",
        "",
        _format_block("steps", data["steps"]),
        "",
        f"letters: {counters}",
        _format_block("replies by class", data["replies"]["by_class"]),
        _format_block("cases by stage", data["cases"]["by_stage"]),
        _format_block("human tasks by kind", data["human_tasks"]["by_kind"]),
        f"deadlines due in 7 days: {data['deadlines_next_7_days']}",
        _format_block("new incidents", data["incidents_new"]["by_kind"]),
        _format_block("health warnings", data["health"]["warnings"]),
        str(data.get("scheduler_setup", "")),
        f"receipts: rows={data['receipts']['rows']} "
        f"chain_rows={data['receipts']['chain_rows']} head={data['receipts']['head']}",
        _format_block("warnings", data["warnings"]),
    ]
    return "\n".join(lines) + "\n"


def write(ctx) -> Path:
    """Write ``run-<yyyymmdd-HHMMSS>.json`` and ``.txt``; return the JSON path."""
    data = snapshot(ctx)
    folder = paths.home() / REPORT_FOLDER
    stamp = util.now_local().strftime("%Y%m%d-%H%M%S")
    json_path = folder / f"{REPORT_PREFIX}{stamp}.json"
    text_path = folder / f"{REPORT_PREFIX}{stamp}.txt"

    payload = json.dumps(
        data, indent=2, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    util.atomic_write(json_path, payload + b"\n")
    util.atomic_write(text_path, _text(data).encode("utf-8"))

    logger.info("report written: %s", json_path.name)
    return json_path


def step(ctx) -> dict:
    """The ``report`` step: write the report and describe what was written."""
    path = write(ctx)
    return {
        "path": str(path),
        "json": path.name,
        "text": path.with_suffix(".txt").name,
        "exit_code": exit_code(ctx),
    }


# ---------------------------------------------------------------------------
# ``report last``
# ---------------------------------------------------------------------------


def _newest_report() -> Path | None:
    """Return the newest ``run-*.json`` in ``$BR_HOME/reports`` or ``None``."""
    folder = paths.home() / REPORT_FOLDER
    try:
        candidates = sorted(folder.glob(f"{REPORT_PREFIX}*.json"))
    except OSError:
        return None
    return candidates[-1] if candidates else None


def cmd_last(args) -> dict:
    """Print the newest run report (``--json`` prints the parsed JSON)."""
    from . import cli

    path = _newest_report()
    if path is None:
        raise errors.NotReady("no run report yet")

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise errors.SafetyRefusal(f"report cannot be read: {path.name}") from exc

    if not cli._wants_json(args):
        text_path = path.with_suffix(".txt")
        try:
            print(text_path.read_text(encoding="utf-8"), end="")
        except OSError:
            print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True))
    return data


def register(subparsers) -> None:
    """Register the ``report`` command group (PLAN.md WP09)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "report", help="run reports", parents=[common]
    )
    subparsers_report = parser.add_subparsers(
        dest="report_command", metavar="SUBCOMMAND"
    )

    last_parser = subparsers_report.add_parser(
        "last", help="print the newest run report", parents=[common]
    )
    last_parser.set_defaults(func=cmd_last, command="report last")


__all__ = [
    "LETTER_KEYS",
    "REPORT_FOLDER",
    "REPORT_PREFIX",
    "cmd_last",
    "exit_code",
    "register",
    "snapshot",
    "step",
    "write",
]
