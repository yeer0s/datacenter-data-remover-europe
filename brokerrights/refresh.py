"""Upstream list refresh: new brokers and changed contacts wait for a human (PLAN.md WP17b).

The two MIT upstream lists (``data/upstreams.json``) are fetched, kept as an
``upstream_snapshot`` receipt, parsed with :mod:`brokerrights.normalise` and
compared with the database.  Refresh never makes a recipient eligible on its
own (B5):

* a new broker is inserted with ``enabled = 0`` and ``quarantined`` contacts,
  and a ``new_broker`` task; only ``brokers include`` enables it;
* a contact value the broker does not have yet is inserted ``quarantined`` and
  a ``contact_change`` task is opened; no contact is ever set ``replaced`` or
  ``active`` here, and ``domains_json``, ``scope`` and ``enabled`` of an
  existing broker are never changed;
* a broker missing from the upstream only gets an ``upstream_removed`` event.

:func:`plan_changes` computes the diff without writing; :func:`run` applies it
and ``refresh diff`` prints it.  This module reaches the network only through
:mod:`brokerrights.netfetch`.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
from pathlib import Path

from . import db, netfetch, normalise, receipts, safety, tasks, util
from .errors import BrError, Paused, UsageError

logger = logging.getLogger(__name__)

#: The upstream list that ships with the repo.  Adding one is a reviewed code change.
UPSTREAMS_PATH = Path(__file__).resolve().parents[1] / "data" / "upstreams.json"

#: Upstream ``format`` -> parser taking the file text.
PARSERS = {
    "delistd-yaml": normalise.records_from_delistd,
    "fck-json": normalise.records_from_fck,
}
_SNAPSHOT_EXT = {"delistd-yaml": "yaml", "fck-json": "json"}

#: An upstream that shrinks below this share of its last good count is not applied.
SHRINK_LIMIT = 0.5

_EMAIL_KINDS = ("dpo_email", "privacy_email")
_LIVE_STATUSES = ("active", "needs_recheck")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def load_upstreams(path=None) -> list[dict]:
    """Read the upstream list (``data/upstreams.json``)."""
    target = UPSTREAMS_PATH if path is None else Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read the upstream list {target}: {exc}") from exc
    if not isinstance(data, list):
        raise UsageError(f"{target}: expected a JSON list")
    return data


def _find_upstream(upstreams, upstream_id) -> dict:
    for upstream in upstreams:
        if upstream.get("id") == upstream_id:
            return upstream
    known = ", ".join(str(u.get("id")) for u in upstreams)
    raise UsageError(f"unknown upstream {upstream_id!r} (known: {known})")


def _key(value) -> str:
    """Compare email addresses without case; other values as written."""
    text = str(value).strip()
    return text.lower() if "@" in text else text


def _event(conn, kind, *, broker_id=None, contact_id=None, detail=None, source) -> None:
    conn.execute(
        "INSERT INTO list_health_events (broker_id, contact_id, kind, detail_json, source, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (broker_id, contact_id, kind, util.canonical_json(detail or {}), source,
         util.utcnow_iso()))


def _is_offdomain(value, domains) -> bool:
    """True when *value* (an email or a URL) is not on one of the stored *domains*."""
    if "@" in value:
        domain = normalise.domain_of_email(value)
        return bool(normalise.is_platform(domain) or domain not in domains)
    host = normalise.host_of(value)
    domain = normalise.registrable(host) if host else None
    return bool(domain and not normalise.is_platform(host) and domain not in domains)


# ---------------------------------------------------------------------------
# The diff (read-only)
# ---------------------------------------------------------------------------


def _load_state(conn) -> tuple[dict, dict]:
    """The brokers and contacts as they are now, plus a domain -> broker id index."""
    state: dict[str, dict] = {}
    for row in conn.execute("SELECT id, domains_json FROM brokers ORDER BY id"):
        try:
            domains = [str(d) for d in json.loads(row["domains_json"] or "[]")]
        except (TypeError, ValueError):
            domains = []
        state[row["id"]] = {"domains": domains, "contacts": {}}
    for row in conn.execute(
            "SELECT id, broker_id, kind, value, status FROM broker_contacts ORDER BY id"):
        if row["broker_id"] in state:
            state[row["broker_id"]]["contacts"].setdefault(
                _key(row["value"]),
                {"id": row["id"], "kind": row["kind"], "status": row["status"],
                 "value": row["value"]})
    index: dict[str, str] = {}
    for broker_id, broker in state.items():
        for domain in broker["domains"]:
            if not normalise.is_platform(domain):
                index.setdefault(domain, broker_id)
    return state, index


def _match(state, index, record):
    """The existing broker a record belongs to: by id, else by registrable domain."""
    if record["id"] in state:
        return record["id"]
    for domain in record["domains"]:
        if not normalise.is_platform(domain) and domain in index:
            return index[domain]
    return None


def plan_changes(conn, upstream, records) -> list[dict]:
    """The operations a refresh would apply for *records*; writes nothing."""
    state, index = _load_state(conn)
    uid = upstream["id"]
    ops: list[dict] = []
    matched: set[str] = set()

    for record in records:
        broker_id = _match(state, index, record)
        if broker_id is None:
            live = [c for c in record["contacts"] if c["status"] == "quarantined"]
            dead = [c["value"] for c in record["contacts"] if c["status"] == "dead_candidate"]
            ops.append({"op": "new_broker", "record": record, "contacts": live, "dead": dead})
            state[record["id"]] = {
                "domains": list(record["domains"]),
                "contacts": {_key(c["value"]): {"id": None, "kind": c["kind"],
                                                "status": "quarantined", "value": c["value"]}
                             for c in live},
            }
            for domain in record["domains"]:
                if not normalise.is_platform(domain):
                    index.setdefault(domain, record["id"])
            matched.add(record["id"])
            continue

        matched.add(broker_id)
        broker = state[broker_id]
        new_domains = [d for d in record["domains"] if d not in broker["domains"]]
        for contact in record["contacts"]:
            known = broker["contacts"].get(_key(contact["value"]))
            if contact["status"] == "dead_candidate":
                if known and known["id"] is not None and known["status"] in _LIVE_STATUSES:
                    ops.append({"op": "contact_dead", "broker_id": broker_id,
                                "contact_id": known["id"], "value": known["value"]})
                    known["status"] = "dead_candidate"
                continue
            if known:
                continue
            offdomain = _is_offdomain(contact["value"], broker["domains"])
            old_values = sorted(c["value"] for c in broker["contacts"].values()
                                if c["status"] == "active" and c["kind"] in _EMAIL_KINDS)
            ops.append({"op": "new_contact", "broker_id": broker_id, "kind": contact["kind"],
                        "value": contact["value"], "offdomain": offdomain,
                        "old_values": old_values, "new_domains": new_domains})
            broker["contacts"][_key(contact["value"])] = {
                "id": None, "kind": contact["kind"], "status": "quarantined",
                "value": contact["value"]}

    repos = sorted({s["repo"] for r in records for s in r["sources"]})
    if repos:
        marks = ", ".join("?" for _ in repos)
        for row in conn.execute(
                f"SELECT DISTINCT broker_id FROM broker_sources WHERE repo IN ({marks}) "
                "ORDER BY broker_id", repos).fetchall():
            broker_id = row["broker_id"]
            if broker_id in matched:
                continue
            seen = conn.execute(
                "SELECT 1 FROM list_health_events WHERE broker_id = ? "
                "AND kind = 'upstream_removed' AND source = ?",
                (broker_id, f"upstream:{uid}")).fetchone()
            if seen is None:
                ops.append({"op": "removed", "broker_id": broker_id})
    return ops


def summarise(ops) -> dict:
    """The operations as plain lists, for the report and for ``refresh diff``."""
    out = {"new_brokers": [], "changed_contacts": [], "dead_contacts": [], "removed": []}
    for op in ops:
        kind = op["op"]
        if kind == "new_broker":
            record = op["record"]
            out["new_brokers"].append({
                "id": record["id"], "name": record["name"], "scope": record["scope"],
                "domains": list(record["domains"]),
                "contacts": [c["value"] for c in op["contacts"]]})
            out["dead_contacts"] += [{"broker_id": record["id"], "value": v} for v in op["dead"]]
        elif kind == "new_contact":
            item = {"broker_id": op["broker_id"], "kind": op["kind"], "value": op["value"],
                    "old_values": list(op["old_values"]),
                    "new_domains": list(op["new_domains"])}
            if op["offdomain"]:
                item["note"] = "off-domain"
            out["changed_contacts"].append(item)
        elif kind == "contact_dead":
            out["dead_contacts"].append({"broker_id": op["broker_id"], "value": op["value"]})
        elif kind == "removed":
            out["removed"].append(op["broker_id"])
    return out


def _guard(conn, upstream, records) -> str | None:
    """The reason this upstream must not be applied, or ``None``."""
    minimum = int(upstream.get("min_records", 0))
    if len(records) < minimum:
        return f"{len(records)} records, fewer than min_records {minimum}"
    try:
        previous = int(db.meta_get(conn, f"upstream_count:{upstream['id']}", 0) or 0)
    except ValueError:
        previous = 0
    if previous and len(records) < SHRINK_LIMIT * previous:
        return f"{len(records)} records, under half of the previous {previous}"
    return None


# ---------------------------------------------------------------------------
# Applying the diff
# ---------------------------------------------------------------------------


def _insert_contact(conn, broker_id, kind, value, status, offdomain, source, now) -> int:
    cursor = conn.execute(
        "INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, "
        "offdomain, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'MIT', ?, ?, ?)",
        (broker_id, kind, value, status, source, 1 if offdomain else 0, now, now))
    return int(cursor.lastrowid)


def _apply(conn, upstream, ops) -> None:
    uid = upstream["id"]
    source = f"upstream:{uid}"
    now = util.utcnow_iso()
    for op in ops:
        kind = op["op"]
        if kind == "new_broker":
            record = op["record"]
            broker_id = record["id"]
            conn.execute(
                "INSERT INTO brokers (id, name, domains_json, country, scope, scope_reason, "
                "categories_json, language, enabled, first_seen, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (broker_id, record["name"] or broker_id, util.canonical_json(record["domains"]),
                 record["country"], record["scope"], record["scope_reason"] or "",
                 util.canonical_json(record["categories"]),
                 record["language"] or "en", now, now))
            for src in record["sources"]:
                conn.execute(
                    "INSERT OR IGNORE INTO broker_sources (broker_id, repo, path, licence, "
                    "verified, researched) VALUES (?, ?, ?, ?, ?, ?)",
                    (broker_id, src.get("repo") or "", src.get("path") or "",
                     src.get("licence") or "", None if src.get("verified") is None
                     else int(bool(src["verified"])), src.get("researched")))
            seen = set()
            for contact in op["contacts"]:
                if (contact["kind"], contact["value"]) in seen:
                    continue
                seen.add((contact["kind"], contact["value"]))
                _insert_contact(conn, broker_id, contact["kind"], contact["value"],
                                "quarantined", contact["offdomain"], source, now)
            _event(conn, "upstream_added", broker_id=broker_id, source=source,
                   detail={"name": record["name"], "domains": record["domains"]})
            for value in op["dead"]:
                _event(conn, "upstream_dead", broker_id=broker_id, source=source,
                       detail={"value": value, "inserted": False})
            tasks.open_task(
                conn, "new_broker", broker_id=broker_id, payload={
                    "broker_id": broker_id, "name": record["name"],
                    "domains": record["domains"],
                    "contacts": [{"kind": c["kind"], "value": c["value"]} for c in op["contacts"]],
                    "upstream": uid})
        elif kind == "new_contact":
            broker_id = op["broker_id"]
            contact_id = _insert_contact(conn, broker_id, op["kind"], op["value"],
                                         "quarantined", op["offdomain"], source, now)
            _event(conn, "upstream_changed", broker_id=broker_id, contact_id=contact_id,
                   source=source, detail={"kind": op["kind"], "offdomain": op["offdomain"]})
            payload = {
                "broker_id": broker_id, "upstream": uid, "kind": op["kind"],
                "new_value": op["value"], "old_values": op["old_values"],
                "new_domains": op["new_domains"],
                "open_cases": [r["ref"] for r in conn.execute(
                    "SELECT ref FROM cases WHERE broker_id = ? AND stage NOT LIKE 'closed%' "
                    "ORDER BY id", (broker_id,))]}
            if op["offdomain"]:
                payload["note"] = "off-domain"
            tasks.open_task(conn, "contact_change", broker_id=broker_id, key=_key(op["value"]),
                            payload=payload)
        elif kind == "contact_dead":
            conn.execute("UPDATE broker_contacts SET status = 'dead_candidate', updated_at = ? "
                         "WHERE id = ?", (now, op["contact_id"]))
            _event(conn, "upstream_dead", broker_id=op["broker_id"],
                   contact_id=op["contact_id"], source=source, detail={"inserted": True})
        elif kind == "removed":
            _event(conn, "upstream_removed", broker_id=op["broker_id"], source=source)


def _parse_failure(exc) -> str:
    """R42: why an upstream list could not be parsed, in our own words.  A ``normalise.ParseError`` says which line; any
    other error (a ``KeyError`` names a key, an ``int()`` error quotes its value) is named by its class only, because
    the reason reaches an agent in the run's warnings."""
    if isinstance(exc, normalise.ParseError):
        return util.redact(str(exc))
    return f"{type(exc).__name__} while reading the list"


def _abort(conn, upstream, reason, warnings, **detail) -> dict:
    uid = upstream["id"]
    _event(conn, "refresh_aborted", source=f"upstream:{uid}",
           detail={"upstream": uid, "reason": reason, **detail})
    warnings.append(f"refresh of upstream {uid} aborted: {reason}")
    logger.warning("refresh_aborted: %s: %s", uid, reason)
    return {"status": "aborted", "reason": reason}


def _run_one(conn, upstream, fetch, today, warnings) -> dict:
    uid = upstream["id"]
    try:
        raw = fetch(upstream["url"])
    except (BrError, OSError) as exc:
        reason = util.redact(getattr(exc, "msg", None) or str(exc))
        if not reason.startswith("fetch failed: "):  # R43b (6): netfetch's own message already says it, once
            reason = "fetch failed: " + reason
        with db.transaction(conn):
            return _abort(conn, upstream, reason, warnings)

    with db.transaction(conn):
        receipts.store(
            conn, "upstream_snapshot", raw,
            {"id": uid, "url": upstream["url"], "sha256": util.sha256_hex(raw), "size": len(raw)},
            ref_table="upstream", ref_id=uid, ext=_SNAPSHOT_EXT.get(upstream.get("format"), "bin"))
        try:
            parser = PARSERS[upstream.get("format")]
            records = parser(raw.decode("utf-8"))
        except (KeyError, ValueError, RecursionError) as exc:  # R43c (3): a list nested too deep for the JSON parser
            return _abort(conn, upstream, "cannot parse: " + _parse_failure(exc), warnings)
        reason = _guard(conn, upstream, records)
        if reason:
            return _abort(conn, upstream, reason, warnings, records=len(records))
        ops = plan_changes(conn, upstream, records)
        _apply(conn, upstream, ops)
        db.meta_set(conn, f"upstream_count:{uid}", str(len(records)))
        db.meta_set(conn, "last_refresh", today.isoformat())
    return {"status": "ok", "records": len(records), **summarise(ops)}


def run(conn, *, fetch=netfetch.get_bytes, today, upstreams=None) -> dict:
    """Fetch every upstream and apply its diff; a bad upstream is skipped, not fatal."""
    if upstreams is None:
        upstreams = load_upstreams()
    results: dict[str, dict] = {}
    warnings: list[str] = []
    for upstream in upstreams:
        results[upstream["id"]] = _run_one(conn, upstream, fetch, today, warnings)
    return {"upstreams": results, "warnings": warnings}


# ---------------------------------------------------------------------------
# The routine step
# ---------------------------------------------------------------------------


def _due(conn, cfg, today: _dt.date) -> bool:
    every = int((cfg.get("routine") or {}).get("refresh_every_days", 7))
    try:
        last = _dt.date.fromisoformat(str(db.meta_get(conn, "last_refresh")))
    except ValueError:
        return True
    return (today - last).days >= every


def step(ctx) -> dict:
    """The routine's ``refresh`` step: at most once per ``refresh_every_days``, with network."""
    if not ctx.network:
        return {"skipped": "no network in dry run"}
    if not _due(ctx.conn, ctx.cfg, ctx.today):
        return {"skipped": "not due"}
    result = run(ctx.conn, fetch=netfetch.get_bytes, today=ctx.today)
    ctx.warnings.extend(result["warnings"])
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def _print_summary(summary) -> None:
    for item in summary["new_brokers"]:
        print(f"new broker (held): {item['id']} [{item['scope']}] {item['name']}")
    for item in summary["changed_contacts"]:
        note = f" ({item['note']})" if item.get("note") else ""
        print(f"changed contact (held): {item['broker_id']} {item['kind']} {item['value']}{note}")
    for item in summary["dead_contacts"]:
        print(f"upstream says dead: {item['broker_id']} {item['value']}")
    for broker_id in summary["removed"]:
        print(f"no longer upstream: {broker_id}")


def cmd_refresh(args) -> dict:
    """Fetch the upstream lists and hold every new broker and changed contact."""
    from . import cli

    if safety.kill_active():
        raise Paused("KILL is present: the list refresh makes network requests")
    conn = _connect()
    try:
        data = run(conn, today=util.today_local())
    finally:
        conn.close()
    if not cli._wants_json(args):
        for uid, result in data["upstreams"].items():
            if result["status"] != "ok":
                print(f"{uid}: aborted ({result['reason']})")
                continue
            print(f"{uid}: {result['records']} records")
            _print_summary(result)
    return data


def cmd_diff(args) -> dict:
    """Print the diff a refresh would apply for a local file; writes nothing."""
    from . import cli

    upstream = _find_upstream(load_upstreams(), args.upstream)
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot read {args.file}: {getattr(exc, 'strerror', None) or exc}") from exc
    try:
        records = PARSERS[upstream["format"]](text)
    except (KeyError, ValueError) as exc:
        raise UsageError(f"cannot parse {args.file}: {_parse_failure(exc)}") from exc
    conn = _connect()
    try:
        guard = _guard(conn, upstream, records)
        summary = summarise(plan_changes(conn, upstream, records))
    finally:
        conn.close()
    data = {"upstream": upstream["id"], "records": len(records), "would_abort": guard, **summary}
    if not cli._wants_json(args):
        print(f"{upstream['id']}: {len(records)} records")
        if guard:
            print(f"would abort: {guard}")
        _print_summary(summary)
    return data


def register(subparsers) -> None:
    """Register ``refresh`` and ``refresh diff`` (PLAN.md WP17)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "refresh", help="refresh the broker list from the upstream lists", parents=[common])
    parser.set_defaults(func=cmd_refresh, command="refresh")
    sub = parser.add_subparsers(dest="refresh_command", metavar="SUBCOMMAND")
    leaf = sub.add_parser("diff", help="print the diff for a local file (writes nothing)",
                          parents=[common])
    leaf.add_argument("--file", metavar="PATH", required=True)
    leaf.add_argument("--upstream", metavar="ID", required=True)
    leaf.set_defaults(func=cmd_diff, command="refresh diff")


__all__ = ["PARSERS", "UPSTREAMS_PATH", "load_upstreams", "plan_changes", "register", "run",
           "step", "summarise"]
