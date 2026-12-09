"""Opt-in breach source: Have I Been Pwned lookups for the subject's emails (PLAN.md WP19b).

``hook(ctx)`` is picked up by ``followup._load_hooks()``.  It calls HIBP only
when every condition holds: the run may use the network, ``[routine]
breach_source`` is ``hibp``, ``BR_HIBP_API_KEY`` is set, and the subject's live
consent lists ``hibp`` among its third parties.  Each subject is looked up at
most once every :data:`EVERY_DAYS` days.

Each breach becomes one ``breach`` incident per (subject, breach name) and one
``breach_followup`` human task that suggests ``brokers include ID`` when the
breached service is a known broker, else ``brokers add``.  The request goes
through :mod:`brokerrights.netfetch`; the API facts come from
``extract/auto-identity-remove.md`` and are not checked against HIBP's own
documentation (B09).  The key is never logged.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import urllib.parse

from . import db, netfetch, tasks, util

logger = logging.getLogger(__name__)

#: Base of the per-account lookup; tests point it at ``http://127.0.0.1``.
API_URL = "https://haveibeenpwned.com/api/v3/breachedaccount/"

#: Minimum days between two lookups of one subject.
EVERY_DAYS = 30

#: Seconds between two calls.  The source repo records 1.5 s; the extra 0.1 s is our margin.
SPACING_SECONDS = 1.6


def _key() -> str:
    return os.environ.get("BR_HIBP_API_KEY", "").strip()


def _consented(conn, subject_id: int) -> bool:
    """True when a live consent of the subject lists ``hibp`` among its third parties."""
    rows = conn.execute(
        "SELECT third_parties_json FROM consents WHERE subject_id = ? AND revoked_at IS NULL",
        (subject_id,)).fetchall()
    for row in rows:
        try:
            if "hibp" in json.loads(row[0]):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _due(conn, subject_id: int, today: _dt.date) -> bool:
    try:
        last = _dt.date.fromisoformat(str(db.meta_get(conn, f"hibp_last:{subject_id}")))
    except ValueError:
        return True
    return (today - last).days >= EVERY_DAYS


def _lookup(email: str, key: str) -> list[dict]:
    """Return the breaches HIBP lists for *email*; a 404 means none."""
    url = (API_URL + urllib.parse.quote(email, safe="")
           + "?truncateResponse=false")
    try:
        body = netfetch.get_bytes(url, headers={"hibp-api-key": key})
    except netfetch.FetchError as exc:
        cause = exc.__cause__
        if getattr(cause, "code", None) == 404:
            cause.close()
            return []
        raise
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise netfetch.FetchError("response is not JSON") from exc
    if not isinstance(data, list):
        raise netfetch.FetchError("response is not a JSON list")
    return [item for item in data if isinstance(item, dict) and item.get("Name")]


def _broker_for(conn, domain: str):
    """The id of the broker that lists *domain* (or a parent of it), else None."""
    domain = domain.strip().lower().rstrip(".")
    if not domain:
        return None
    for row in conn.execute("SELECT id, domains_json FROM brokers ORDER BY id").fetchall():
        try:
            domains = [str(d).strip().lower() for d in json.loads(row["domains_json"])]
        except (TypeError, ValueError):
            continue
        if any(domain == d or domain.endswith("." + d) for d in domains if d):
            return row["id"]
    return None


def _known(conn, subject_id: int) -> set[str]:
    names = set()
    for row in conn.execute(
            "SELECT detail_json FROM incidents WHERE subject_id = ? AND kind = 'breach'",
            (subject_id,)).fetchall():
        try:
            names.add(str(json.loads(row[0]).get("name")))
        except (TypeError, ValueError, AttributeError):
            continue
    return names


def _record(conn, subject_id: int, breach: dict) -> bool:
    """Insert the incident and task for one breach; False when already recorded."""
    name = str(breach["Name"])
    if name in _known(conn, subject_id):
        return False
    domain = str(breach.get("Domain") or "")
    broker_id = _broker_for(conn, domain)
    detail = {"name": name, "domain": domain, "date": breach.get("BreachDate"),
              "data_classes": [str(item) for item in breach.get("DataClasses") or []]}
    conn.execute(
        "INSERT INTO incidents (subject_id, broker_id, kind, source, detail_json, opened_at) "
        "VALUES (?, ?, 'breach', 'breach_source', ?, ?)",
        (subject_id, broker_id, util.canonical_json(detail), util.utcnow_iso()))
    suggestion = f"brokers include {broker_id}" if broker_id else "brokers add"
    tasks.open_task(conn, "breach_followup", broker_id=broker_id, key=name,
                    payload={**detail, "suggestion": suggestion})
    return True


def hook(ctx) -> dict:
    """The follow-up post hook: look up each subject's emails, at most every 30 days."""
    if not ctx.network:
        return {"skipped": "no network in this run"}
    if (ctx.cfg.get("routine") or {}).get("breach_source") != "hibp":
        return {"skipped": "breach_source is not hibp"}
    key = _key()
    if not key:
        return {"skipped": "BR_HIBP_API_KEY is not set"}

    calls = 0
    new = 0
    skipped = []
    for subject in ctx.usable_subjects:
        sid = int(subject["id"])
        if not _consented(ctx.conn, sid):
            skipped.append({"subject": subject["label"], "reason": "no hibp consent"})
            continue
        if not _due(ctx.conn, sid, ctx.today):
            skipped.append({"subject": subject["label"], "reason": "checked within 30 days"})
            continue
        emails = [r[0] for r in ctx.conn.execute(
            "SELECT value FROM subject_identifiers WHERE subject_id = ? AND kind = 'email' "
            "ORDER BY id", (sid,)).fetchall()]
        found: list[dict] = []
        failed = False
        for email in emails:
            if calls:
                util.pace(SPACING_SECONDS)
            calls += 1
            try:
                found.extend(_lookup(email, key))
            except netfetch.FetchError as exc:
                message = util.redact(f"breach lookup failed: {exc}")
                logger.warning(message)
                ctx.warnings.append(message)
                failed = True
                break
        if failed:
            continue
        with db.transaction(ctx.conn):
            for breach in found:
                new += _record(ctx.conn, sid, breach)
            db.meta_set(ctx.conn, f"hibp_last:{sid}", ctx.today.isoformat())
    return {"calls": calls, "new_incidents": new, "skipped": skipped}
