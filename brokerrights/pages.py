"""Static HTML pages for the human: the task list and the web-form helper (PLAN.md WP14b).

The pages are written for the person, so they hold the subject's identifiers and
live only in ``$BR_HOME/pages/``.  They are plain HTML: no JavaScript, no remote
resources, and every dynamic string goes through :func:`html.escape`.
"""

from __future__ import annotations

import datetime as _dt
import html
import json
import logging

from . import drafting, paths, replysafety, tasks, util
from .errors import SafetyRefusal

logger = logging.getLogger(__name__)

PAGES_FOLDER = "pages"
TASKS_PAGE = "tasks.html"
FORMS_PAGE = "forms.html"

BANNER = "Never upload an identity document. Never enter more than the identifiers below."

_STYLE = (
    "body{font-family:sans-serif;max-width:60em;margin:1em auto;padding:0 1em}"
    ".banner{background:#b00020;color:#fff;padding:.7em 1em;font-weight:bold}"
    "pre{background:#f4f4f4;padding:.7em;white-space:pre-wrap}"
    "table{border-collapse:collapse}td,th{border:1px solid #999;padding:.3em .6em;text-align:left}"
    "section{border-top:1px solid #999;margin-top:1.5em}"
)


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _document(title: str, body: str) -> bytes:
    text = (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head><body>\n"
        f"<h1>{_e(title)}</h1>\n{body}\n</body></html>\n"
    )
    return text.encode("utf-8")


def _open_tasks(conn, kind=None) -> list:
    sql = "SELECT * FROM human_tasks WHERE status = 'open'"
    args: tuple = ()
    if kind is not None:
        sql += " AND kind = ?"
        args = (kind,)
    return conn.execute(sql + " ORDER BY id", args).fetchall()


def _broker_domains(broker) -> set:
    if broker is None:
        return set()
    try:
        domains = json.loads(broker["domains_json"] or "[]")
    except (TypeError, ValueError):
        return set()
    return {str(d).casefold() for d in domains} if isinstance(domains, list) else set()


def _trusted_origin(conn, broker_id, url: str) -> bool:
    """True when *url* is a contact of the broker that came from the seed or a human."""
    rows = conn.execute(
        "SELECT source FROM broker_contacts WHERE broker_id = ? AND kind = 'form_url' AND value = ?",
        (broker_id, url)).fetchall()
    return any(str(r["source"]).startswith("seed:") or r["source"] == "human" for r in rows)


def _form_link(conn, broker, url: str) -> str:
    """The form URL as text, plus a link only when it is safe to follow."""
    if not url:
        return "<p>No form URL recorded.</p>"
    broker_id = None if broker is None else broker["id"]
    _host, verdict = replysafety._verdict(url, _broker_domains(broker))
    if verdict == "same_site" or _trusted_origin(conn, broker_id, url):
        return f"<p>Form: <a href=\"{_e(url)}\" rel=\"noreferrer\">{_e(url)}</a></p>"
    shown = replysafety._defang(url) if url.lower().startswith("http") else url
    return f"<p>Form (unsafe, shown as text, never open it): <code>{_e(shown)}</code></p>"


def _letter_text(conn, request_id) -> str:
    row = None
    if isinstance(request_id, int):
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        return "(the request named by this task was not found)"
    try:
        subject, body = drafting.render(conn, row, dry=True)
    except SafetyRefusal as exc:
        return f"(the letter could not be rendered: {exc})"
    return f"{subject}\n\n{body}"


def _lookup_section(conn) -> str:
    rows = conn.execute(
        "SELECT b.name AS name, c.value AS value FROM brokers b JOIN broker_contacts c "
        "ON c.broker_id = b.id WHERE b.scope = 'in_scope' AND c.kind = 'form_url' "
        "AND c.source LIKE 'seed:%' ORDER BY b.name, c.value").fetchall()
    items = "".join(
        f"<li>{_e(r['name'])}: <a href=\"{_e(r['value'])}\" rel=\"noreferrer\">{_e(r['value'])}</a></li>"
        for r in rows if str(r["value"]).lower().startswith("https://"))
    if not items:
        return ""
    return f"<section><h2>Lookup and opt-out pages (from the seed)</h2><ul>{items}</ul></section>"


def _render_tasks(conn, today: _dt.date) -> bytes:
    rows = []
    for task in _open_tasks(conn):
        s = tasks._task_summary(conn, task, today)
        rows.append(
            f"<tr><td>{s['id']}</td><td>{_e(s['kind'])}</td><td>{_e(s['broker_id'])}</td>"
            f"<td>{s['age_days']} days</td><td><code>{_e(s['done_command'])}</code></td></tr>")
    table = ("<table><tr><th>ID</th><th>Kind</th><th>Broker</th><th>Age</th>"
             "<th>Command to close it</th></tr>" + "".join(rows) + "</table>"
             if rows else "<p>No open tasks.</p>")
    return _document("Open tasks", table + _lookup_section(conn))


def _render_forms(conn, today: _dt.date) -> bytes:
    parts = [f"<p class=\"banner\">{_e(BANNER)}</p>"]
    forms = _open_tasks(conn, "web_form")
    if not forms:
        parts.append("<p>No web forms waiting.</p>")
    for task in forms:
        payload = tasks._payload(task)
        broker = None
        if task["broker_id"] is not None:
            broker = conn.execute("SELECT * FROM brokers WHERE id = ?", (task["broker_id"],)).fetchone()
        name = broker["name"] if broker is not None else task["broker_id"]
        parts.append(
            f"<section><h2>{_e(name)}</h2>"
            f"{_form_link(conn, broker, str(payload.get('form_url') or ''))}"
            f"<p>Task {int(task['id'])}</p>"
            f"<p>Letter text to paste:</p><pre>{_e(_letter_text(conn, payload.get('request_id')))}</pre>"
            f"<p>Afterwards run: <code>{_e(tasks.done_command(int(task['id']), 'web_form'))}</code></p>"
            "</section>")
    parts.append(_lookup_section(conn))
    return _document("Web forms to complete", "\n".join(parts))


def render(conn) -> list:
    """Write ``tasks.html`` and ``forms.html``; return their paths."""
    folder = paths.home() / PAGES_FOLDER
    today = util.today_local()
    written = []
    for name, build in ((TASKS_PAGE, _render_tasks), (FORMS_PAGE, _render_forms)):
        path = folder / name
        util.atomic_write(path, build(conn, today))
        written.append(path)
    logger.info("pages written: %d", len(written))
    return written


def step(ctx) -> dict:
    """The routine's ``pages`` step."""
    written = render(ctx.conn)
    return {"pages": [p.name for p in written]}


__all__ = ["BANNER", "render", "step"]
