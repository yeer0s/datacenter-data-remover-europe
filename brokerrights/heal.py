"""Self-healing: DNS sweep, bounce learning, auto-pause, daily backup (PLAN.md WP16c).

``step(ctx)`` is the routine's ``heal`` step.  It never deletes a broker, a
contact or a case; it only changes contact statuses and writes events.  Only
broker domain names ever leave this module, through :mod:`brokerrights.dns`.
"""

from __future__ import annotations

import datetime as _dt
import logging

from . import db, dns, paths, safety, tasks, util

logger = logging.getLogger(__name__)

_EMAIL_KINDS = ("dpo_email", "privacy_email")
_SWEEP_STATUSES = ("active", "needs_recheck", "dead_candidate")
_BOUNCE_STATUSES = ("active", "needs_recheck", "dead_candidate")

#: A ``dead_candidate`` becomes ``dead`` after this many DNS failures ...
DEAD_AFTER_FAILS = 3
#: ... the first of which is at least this many days old.
DEAD_AFTER_DAYS = 14
#: Two hard bounces count only if they are this many days apart.
BOUNCE_SPAN_DAYS = 7
#: The auto-pause window and the least number of sends it needs.
PAUSE_WINDOW = 20
PAUSE_MIN_SENDS = 10
#: Mass-dead guard: more failures than ``max(MASS_DEAD_MIN, share * checked)`` aborts.
MASS_DEAD_MIN = 10
MASS_DEAD_SHARE = 0.05


def _parse(value) -> _dt.datetime | None:
    """Parse a stored UTC ISO timestamp into an aware datetime, or ``None``."""
    if not value:
        return None
    try:
        when = _dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when


def _event(conn, kind, *, broker_id=None, contact_id=None, detail=None, source="dns") -> None:
    conn.execute(
        "INSERT INTO list_health_events (broker_id, contact_id, kind, detail_json, source, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (broker_id, contact_id, kind, util.canonical_json(detail or {}), source,
         util.utcnow_iso()))


def _mark_dead(conn, contact, *, source: str, detail: dict, now: str) -> None:
    """Set *contact* ``dead``, write ``marked_dead`` and open a task per open case."""
    conn.execute("UPDATE broker_contacts SET status = 'dead', updated_at = ? WHERE id = ?",
                 (now, contact["id"]))
    _event(conn, "marked_dead", broker_id=contact["broker_id"], contact_id=contact["id"],
           detail=detail, source=source)
    cases = conn.execute(
        "SELECT DISTINCT c.id FROM cases c JOIN requests r ON r.case_id = c.id "
        "WHERE r.contact_id = ? AND c.stage NOT LIKE 'closed%' ORDER BY c.id",
        (contact["id"],)).fetchall()
    for case in cases:
        tasks.open_task(
            conn, "dead_address", case_id=int(case["id"]), broker_id=contact["broker_id"],
            key=str(contact["id"]),
            payload={"contact_id": int(contact["id"]), "value": contact["value"],
                     "reason": source})


# ---------------------------------------------------------------------------
# Items 1-3: the DNS sweep
# ---------------------------------------------------------------------------


def _sweep_due(conn, cfg, today: _dt.date) -> bool:
    every = int((cfg.get("routine") or {}).get("dns_check_every_days", 7))
    last = db.meta_get(conn, "last_dns_check")
    if not last:
        return True
    try:
        last_day = _dt.date.fromisoformat(str(last))
    except ValueError:
        return True
    return (today - last_day).days >= every


def _apply_fail(conn, contact, now: str) -> None:
    first = contact["first_dns_fail_at"] or now
    count = int(contact["dns_fail_count"]) + 1
    status = contact["status"]
    conn.execute(
        "UPDATE broker_contacts SET dns_fail_count = ?, first_dns_fail_at = ?, updated_at = ? "
        "WHERE id = ?", (count, first, now, contact["id"]))
    _event(conn, "dns_fail", broker_id=contact["broker_id"], contact_id=contact["id"],
           detail={"dns_fail_count": count})
    if status == "active":
        conn.execute("UPDATE broker_contacts SET status = 'dead_candidate' WHERE id = ?",
                     (contact["id"],))
        _event(conn, "marked_dead_candidate", broker_id=contact["broker_id"],
               contact_id=contact["id"], detail={"dns_fail_count": count})
        status = "dead_candidate"
    if status == "dead_candidate" and count >= DEAD_AFTER_FAILS:
        started = _parse(first)
        current = _parse(now)
        if started and current and (current - started).days >= DEAD_AFTER_DAYS:
            _mark_dead(conn, contact, source="dns", detail={"dns_fail_count": count,
                                                            "first_dns_fail_at": first}, now=now)


def _apply_ok(conn, contact, now: str) -> None:
    conn.execute(
        "UPDATE broker_contacts SET dns_fail_count = 0, first_dns_fail_at = NULL, "
        "last_dns_ok_at = ?, updated_at = ? WHERE id = ?", (now, now, contact["id"]))
    if contact["status"] == "dead_candidate":
        conn.execute("UPDATE broker_contacts SET status = 'active' WHERE id = ?",
                     (contact["id"],))
        _event(conn, "revived", broker_id=contact["broker_id"], contact_id=contact["id"])


def dns_sweep(ctx) -> dict:
    """Check every email-contact domain; apply the results unless the mass-dead guard trips."""
    conn = ctx.conn
    placeholders = ", ".join("?" for _ in _SWEEP_STATUSES)
    kinds = ", ".join("?" for _ in _EMAIL_KINDS)
    contacts = conn.execute(
        f"SELECT * FROM broker_contacts WHERE status IN ({placeholders}) "
        f"AND kind IN ({kinds}) ORDER BY id", (*_SWEEP_STATUSES, *_EMAIL_KINDS)).fetchall()

    by_domain: dict[str, list] = {}
    for contact in contacts:
        domain = str(contact["value"]).rpartition("@")[2].strip().lower()
        if domain:
            by_domain.setdefault(domain, []).append(contact)

    resolvers = tuple(dns.DEFAULT_RESOLVERS)
    results = {domain: dns.mx_status(domain, resolvers=resolvers) for domain in sorted(by_domain)}
    failed = sum(1 for status in results.values() if status == "fail")
    limit = max(MASS_DEAD_MIN, MASS_DEAD_SHARE * len(results))

    if failed > limit:
        logger.warning("dns_sweep_aborted: %d of %d domains failed", failed, len(results))
        with db.transaction(conn):
            _event(conn, "dns_sweep_aborted",
                   detail={"checked": len(results), "failed": failed, "limit": limit})
        ctx.warnings.append(
            f"dns sweep aborted: {failed} of {len(results)} domains failed; "
            "a resolver or network problem is more likely than that many dead brokers")
        return {"checked": len(results), "failed": failed, "aborted": True}

    now = util.utcnow_iso()
    with db.transaction(conn):
        for domain, status in results.items():
            for contact in by_domain[domain]:
                if status == "fail":
                    _apply_fail(conn, contact, now)
                elif status == "ok":
                    _apply_ok(conn, contact, now)
        db.meta_set(conn, "last_dns_check", ctx.today.isoformat())
    return {"checked": len(results), "failed": failed, "aborted": False}


# ---------------------------------------------------------------------------
# Item 4: bounce learning
# ---------------------------------------------------------------------------


def learn_from_bounces(conn) -> int:
    """Mark contacts ``dead`` after repeated hard bounces, or one bounce plus a DNS failure."""
    placeholders = ", ".join("?" for _ in _BOUNCE_STATUSES)
    rows = conn.execute(
        f"SELECT * FROM broker_contacts WHERE hard_bounces >= 1 AND status IN ({placeholders}) "
        "ORDER BY id", _BOUNCE_STATUSES).fetchall()
    marked = 0
    now = util.utcnow_iso()
    for contact in rows:
        dead = False
        if int(contact["hard_bounces"]) >= 2:
            latest = conn.execute(
                "SELECT MAX(created_at) FROM list_health_events "
                "WHERE contact_id = ? AND kind = 'hard_bounce'", (contact["id"],)).fetchone()[0]
            first = _parse(contact["first_hard_bounce_at"])
            last = _parse(latest)
            dead = bool(first and last and (last - first).days >= BOUNCE_SPAN_DAYS)
        if not dead and int(contact["dns_fail_count"]) >= 1:
            dead = True
        if dead:
            with db.transaction(conn):
                _mark_dead(conn, contact, source="bounce",
                           detail={"hard_bounces": int(contact["hard_bounces"]),
                                   "dns_fail_count": int(contact["dns_fail_count"])}, now=now)
            marked += 1
    return marked


# ---------------------------------------------------------------------------
# Item 5: auto-pause
# ---------------------------------------------------------------------------


def _last_resume() -> _dt.datetime | None:
    try:
        text = paths.home().joinpath("last_resume").read_text(encoding="utf-8")
    except OSError:
        return None
    return _parse(text.splitlines()[0] if text.strip() else "")


def auto_pause(ctx) -> dict:
    """Create ``KILL`` when the bounce share of the latest real sends is over the limit (E7)."""
    values = ctx.safety or safety.load_safety()
    limit = float(values["pause_if_bounce_rate_over"])
    rows = ctx.conn.execute(
        "SELECT state, updated_at FROM requests WHERE state IN ('sent', 'bounced') "
        "ORDER BY updated_at DESC, id DESC").fetchall()
    since = _last_resume()
    window = []
    for row in rows:
        if since is not None:
            when = _parse(row["updated_at"])
            if when is None or when <= since:
                continue
        window.append(row)
        if len(window) == PAUSE_WINDOW:
            break
    if len(window) < PAUSE_MIN_SENDS:
        return {"paused": False, "window": len(window)}
    bounced = sum(1 for row in window if row["state"] == "bounced")
    rate = bounced / len(window)
    if rate <= limit or safety.kill_active():
        return {"paused": False, "window": len(window), "bounce_rate": rate}
    reason = f"bounce rate {rate:.2f} over limit {limit:.2f}"
    stamp = util.utcnow_iso()
    util.atomic_write(paths.home() / paths.KILL_NAME, f"{reason}\n{stamp}\n".encode("utf-8"))
    logger.warning("auto-pause: %s", reason)
    ctx.warnings.append(f"auto-pause: {reason}")
    return {"paused": True, "window": len(window), "bounce_rate": rate}


# ---------------------------------------------------------------------------
# The routine step
# ---------------------------------------------------------------------------


def step(ctx) -> dict:
    """The routine's ``heal`` step (items 1-3 only with network, once per interval)."""
    data: dict = {}
    if ctx.network and _sweep_due(ctx.conn, ctx.cfg, ctx.today):
        data["dns"] = dns_sweep(ctx)
    else:
        data["dns"] = {"skipped": "no network" if not ctx.network else "not due"}
    data["bounce_dead"] = learn_from_bounces(ctx.conn)
    data["pause"] = auto_pause(ctx)

    day = ctx.today.isoformat()
    if db.meta_get(ctx.conn, "last_daily_backup") != day:
        db.backup(ctx.conn, "daily")
        db.meta_set(ctx.conn, "last_daily_backup", day)
        data["backup"] = True
    else:
        data["backup"] = False
    return data
