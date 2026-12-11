"""Exposure report: "where am I exposed?", answered from the database (PLAN.md WP19a).

``report(conn, subject_id)`` reads the database and returns plain data: the
scope counts over the whole broker list, cases by stage, incidents by kind,
and the lists by broker (data held, named controllers, silent brokers, closed
"claimed" erasures, breaches).  ``write(data)`` stores ``exposure.json`` and
``exposure.html`` in ``$BR_HOME/reports/`` through :func:`util.atomic_write`.

The report holds the subject label and broker ids only.  No name, no subject
address.  Every string taken from the database (excerpts, attachment names,
breach details) is passed through :func:`util.redact`, so an address that
slipped into a reply excerpt becomes ``<email>``.

The module also registers the ``exposure [--subject LABEL] [--json]`` command.
"""

from __future__ import annotations

import html
import json
import logging

from . import db, errors, paths, replysafety, util

logger = logging.getLogger(__name__)

#: Folder under ``$BR_HOME`` that holds the reports.
REPORT_FOLDER = "reports"

#: The four scope values, each counted even when zero.
SCOPES = ("in_scope", "unknown_scope", "out_of_scope", "excluded")

#: Label shown for a closed ``claimed_erased`` case: the broker said so, we did not check.
CLAIMED_LABEL = "claimed"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _clean(value):
    """Return *value* as JSON-safe data with every string redacted."""
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    return util.redact(str(value))


def _detail(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _count_by(conn, sql: str, params=()) -> dict:
    return {str(row[0]): int(row[1]) for row in conn.execute(sql, params).fetchall()}


def _incident_rows(conn, subject_id: int, kind: str) -> list:
    return conn.execute(
        "SELECT * FROM incidents WHERE subject_id = ? AND kind = ? ORDER BY id",
        (subject_id, kind)).fetchall()


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def report(conn, subject_id) -> dict:
    """Build the exposure report for one subject.  Reads only; writes nothing."""
    subject_id = int(subject_id)
    subject = conn.execute(
        "SELECT label FROM subjects WHERE id = ?", (subject_id,)).fetchone()
    if subject is None:
        raise errors.UsageError(f"subject not found: {subject_id}")

    scope = {key: 0 for key in SCOPES}
    scope.update(_count_by(conn, "SELECT scope, COUNT(*) FROM brokers GROUP BY scope"))
    cases = _count_by(
        conn, "SELECT stage, COUNT(*) FROM cases WHERE subject_id = ? GROUP BY stage",
        (subject_id,))
    incidents = _count_by(
        conn, "SELECT kind, COUNT(*) FROM incidents WHERE subject_id = ? GROUP BY kind",
        (subject_id,))

    data_held = []
    for row in _incident_rows(conn, subject_id, "data_held"):
        detail = _detail(row["detail_json"])
        data_held.append({
            "broker_id": row["broker_id"],
            "incident_id": int(row["id"]),
            "opened_at": row["opened_at"],
            "attachments": _clean(detail.get("attachments") or []),
            "excerpt": _clean(detail.get("excerpt") or ""),
        })

    named = []
    for row in _incident_rows(conn, subject_id, "named_controller"):
        detail = _detail(row["detail_json"])
        named.append({
            "named_by": row["broker_id"],
            "domain": _clean(detail.get("domain") or ""),
            "known_broker_id": detail.get("known_broker_id"),
            "incident_id": int(row["id"]),
        })

    silent = []
    for row in _incident_rows(conn, subject_id, "silence"):
        detail = _detail(row["detail_json"])
        silent.append({
            "broker_id": row["broker_id"],
            "reason": _clean(detail.get("reason") or ""),
            "opened_at": row["opened_at"],
            "incident_id": int(row["id"]),
        })

    claimed = []
    for row in conn.execute(
            "SELECT ref, broker_id, closed_at FROM cases "
            "WHERE subject_id = ? AND stage = 'closed_claimed_erased' ORDER BY id",
            (subject_id,)).fetchall():
        claimed.append({
            "case_ref": row["ref"],
            "broker_id": row["broker_id"],
            "closed_at": row["closed_at"],
            "label": CLAIMED_LABEL,
        })

    breaches = []
    for row in _incident_rows(conn, subject_id, "breach"):
        detail = _detail(row["detail_json"])
        breaches.append({
            "incident_id": int(row["id"]),
            "broker_id": row["broker_id"],
            "opened_at": row["opened_at"],
            "detail": _clean(detail),
        })

    return {
        "subject": util.redact(str(subject["label"])),
        "scope": scope,
        "cases_by_stage": cases,
        "incidents_by_kind": incidents,
        "data_held": data_held,
        "named_controllers": named,
        "silent": silent,
        "claimed_erased": claimed,
        "breaches": breaches,
    }


# ---------------------------------------------------------------------------
# Output files
# ---------------------------------------------------------------------------


def _html(data: dict) -> str:
    def esc(value) -> str:
        return html.escape(str(value))

    def table(title: str, rows: list, columns: tuple) -> str:
        head = "".join(f"<th>{esc(c)}</th>" for c in columns)
        body = "".join(
            "<tr>" + "".join(f"<td>{esc(row.get(c, ''))}</td>" for c in columns) + "</tr>"
            for row in rows)
        return f"<h2>{esc(title)} ({len(rows)})</h2><table><tr>{head}</tr>{body}</table>"

    def counts(title: str, mapping: dict) -> str:
        body = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in mapping.items())
        return f"<h2>{esc(title)}</h2><table>{body}</table>"

    parts = [
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Exposure report</title>"
        "</head><body>",
        f"<h1>Exposure report: {esc(data['subject'])}</h1>",
        counts("Brokers by scope", data["scope"]),
        counts("Cases by stage", data["cases_by_stage"]),
        counts("Incidents by kind", data["incidents_by_kind"]),
        table("Data held", data["data_held"], ("broker_id", "opened_at", "excerpt")),
        table("Named as source or recipient", data["named_controllers"],
              ("named_by", "domain", "known_broker_id")),
        table("Silent past the deadline", data["silent"], ("broker_id", "reason", "opened_at")),
        table("Closed, erasure claimed by the broker (not checked)", data["claimed_erased"],
              ("case_ref", "broker_id", "closed_at", "label")),
        table("Breaches", data["breaches"], ("broker_id", "opened_at")),
        "</body></html>",
    ]
    return "\n".join(parts)


def write(data: dict):
    """Write ``exposure.json`` and ``exposure.html`` in ``$BR_HOME/reports/``."""
    folder = paths.home() / REPORT_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    json_path = folder / "exposure.json"
    html_path = folder / "exposure.html"
    util.atomic_write(json_path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())
    util.atomic_write(html_path, _html(data).encode("utf-8"))
    return json_path, html_path


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def _without_reply_text(item: dict) -> dict:
    """*item* with every field a broker wrote (excerpts, file names, named domains) emptied."""
    out = dict(item)
    out["data_held"] = [{**row, "attachments": [], "excerpt": ""} for row in item["data_held"]]
    out["named_controllers"] = [{**row, "domain": ""} for row in item["named_controllers"]]
    return out


def cmd_exposure(args) -> dict:
    """Print the exposure report for one subject (or every subject) and write the files."""
    from . import cli

    conn = db.connect()
    try:
        db.migrate(conn)
        if getattr(args, "subject", None):
            rows = conn.execute(
                "SELECT id FROM subjects WHERE label = ?", (args.subject,)).fetchall()
            if not rows:
                raise errors.UsageError(f"subject not found: {args.subject}")
        else:
            rows = conn.execute("SELECT id FROM subjects ORDER BY label").fetchall()
        reports = [report(conn, int(row["id"])) for row in rows]
    finally:
        conn.close()

    files = []
    if len(reports) == 1:
        files = [path.name for path in write(reports[0])]
    shown = reports
    if replysafety.agent_mode():  # D2: the files above are for the person; an agent sees no reply text
        shown = [_without_reply_text(item) for item in reports]
    data = {"subjects": shown, "files": files}
    if not cli._wants_json(args):
        for item in reports:
            print(f"subject: {item['subject']}")
            print("scope: " + ", ".join(f"{k}={v}" for k, v in item["scope"].items()))
            print(f"data held: {len(item['data_held'])}")
            print(f"silent: {len(item['silent'])}")
            print(f"named controllers: {len(item['named_controllers'])}")
            print(f"claimed erased: {len(item['claimed_erased'])}")
            print(f"breaches: {len(item['breaches'])}")
    return data


def register(subparsers) -> None:
    """Register the ``exposure`` command (PLAN.md WP19)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "exposure", help="show where the subject is exposed (read-only)", parents=[common])
    parser.add_argument("--subject", metavar="LABEL", default=None)
    parser.set_defaults(func=cmd_exposure, command="exposure")


__all__ = ["CLAIMED_LABEL", "register", "report", "write"]
