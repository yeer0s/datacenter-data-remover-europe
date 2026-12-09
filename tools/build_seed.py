#!/usr/bin/env python3
"""Build ``data/brokers.seed.jsonl`` from ``extract/brokers-merged.jsonl``.

This is the WP04b seed builder.  It applies the licence rule (D08: only the
MIT/CC0 source repos are kept) and the scope rule (D07), then writes one
deterministic JSON object per line plus a small metadata file.

Usage::

    python tools/build_seed.py --in extract/brokers-merged.jsonl \
        --out data/brokers.seed.jsonl
    python tools/build_seed.py --check data/brokers.seed.jsonl \
        --in extract/brokers-merged.jsonl

The builder never touches the network and never writes below ``extract/``.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import json
import sys
from pathlib import Path

# Running ``python tools/build_seed.py`` puts ``tools/`` on sys.path, not the
# repository root, so add the root before importing the package.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from brokerrights.normalise import (  # noqa: E402
    domain_of_email,
    host_of,
    is_platform,
    looks_personal,
    norm_name,
    registrable,
)

# Licence filter (D08).  Any repo value that is neither kept nor dropped stops
# the build: a future upstream must be classified by a human, never guessed.
KEEP_REPOS = {
    "delistd",
    "f-ck_data_brokers",
    "auto-identity-remove",
    "glamrock-data-brokers",
}
DROP_REPOS = {"ydr-data-brokers", "remove-your-data"}

# Scope (D07): these categories are the only ones that can make an EU-relevant
# record out of scope.
EXCLUDED_CATEGORIES = {"device-id-only"}

# Owner decision (2026-12-08): records written with ``"enabled": false`` and a
# ``"disabled_reason"``.  Every other record has neither key (enabled by default).
DISABLED_BY_DEFAULT = {
    "d-youronlinechoices-eu": (
        "advertising cookie opt-out hub, not a data broker; the human can "
        "turn it on with `brokers include`"
    ),
}

# Fields that the merged list can take from a dropped source.  They keep a
# value only when a ``conflicts`` entry attributes it to a kept repo.
ATTRIBUTED_FIELDS = (
    "privacy_email",
    "dpo_email",
    "form_url",
    "postal_address",
    "country",
)

_EMAIL_KINDS = ("privacy_email", "dpo_email")


class BuildError(Exception):
    """A problem with the input that must stop the build with exit 1."""


class _Parser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors exit 1, like every build error."""

    def error(self, message):  # noqa: D401 - argparse hook
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Small helpers over one merged record
# ---------------------------------------------------------------------------


def _source_licence(record: dict, repo: str) -> str:
    """Return the licence recorded for *repo* on *record* (or an empty string)."""
    for source in record.get("sources") or []:
        if source.get("repo") == repo:
            return source.get("licence") or ""
    return ""


def _conflict_entry(record: dict, field: str):
    """Return the first ``{"field", "values": [...]}`` entry for *field*.

    The merged file also carries flat ``privacy_email_alt`` entries and one
    note-only entry; neither has a ``values`` list and both are ignored here
    (N18).
    """
    for entry in record.get("conflicts") or []:
        if entry.get("field") == field and isinstance(entry.get("values"), list):
            return entry
    return None


def _attributed_value(record: dict, field: str, chosen):
    """Return the licence-clean value for *field*, or ``None`` when none exists.

    Only called for records touched by a dropped repo.  The first conflict
    value whose ``sources`` include a kept repo wins.  The merged list
    lower-cases every conflict value except postal addresses (URLs and
    countries included), so when the chosen top-level value is equal ignoring
    case its original spelling is kept; otherwise the conflict value is used
    (upper-cased for a country code).
    """
    entry = _conflict_entry(record, field)
    if entry is None:
        return None
    for value in entry["values"]:
        sources = value.get("sources") or []
        if not any(repo in KEEP_REPOS for repo in sources):
            continue
        attributed = value.get("value")
        if attributed is None:
            return None
        if field == "country":
            return str(attributed).upper()
        if str(chosen).lower() == str(attributed).lower():
            return chosen
        return attributed
    return None


def _repo_for_value(record: dict, field: str, value, kept_sources: list[dict]) -> str:
    """Return the kept repo that supplied *value* for *field*.

    When a conflict entry names the value, its first kept source is the
    attribution.  Otherwise any kept source is licence-clean; the first one in
    priority order is used so the result stays deterministic.
    """
    entry = _conflict_entry(record, field)
    if entry is not None:
        for candidate in entry["values"]:
            if str(candidate.get("value", "")).lower() != str(value).lower():
                continue
            for repo in candidate.get("sources") or []:
                if repo in KEEP_REPOS:
                    return repo
    return kept_sources[0].get("repo", "")


def _contact(record: dict, field: str, kind: str, value: str, kept_sources: list[dict]) -> dict:
    """Build one seed contact with its source attribution."""
    repo = _repo_for_value(record, field, value, kept_sources)
    return {
        "kind": kind,
        "value": value,
        "status": "active",
        "source": f"seed:{repo}",
        "licence": _source_licence(record, repo),
        "offdomain": False,
        "shared_with": [],
    }


def _language_for(country: str | None) -> str:
    """Return the seed language for a country code (PLAN.md WP04)."""
    if country in ("PT", "BR"):
        return "pt"
    if country == "ES":
        return "es"
    if country in ("FR", "LU", "BE"):
        return "fr"
    if country in ("DE", "AT", "LI", "CH"):
        return "de"
    if country == "IT":
        return "it"
    if country == "NL":
        return "nl"
    return "en"


def _scope_for(record: dict, lineno: int) -> tuple[str, str]:
    """Return ``(scope, scope_reason)`` or stop the build on a bad value."""
    eu = record.get("eu_relevant") or {}
    value = eu.get("value")
    reason = eu.get("reason") or ""

    if value == "true":
        categories = record.get("categories") or []
        if categories and all(c in EXCLUDED_CATEGORIES for c in categories):
            return "excluded", reason
        return "in_scope", reason
    if value == "unknown":
        return "unknown_scope", reason
    if value == "false":
        return "out_of_scope", reason

    name = record.get("name") or "?"
    raise BuildError(
        f"line {lineno}: unsupported eu_relevant.value {value!r} for {name!r}"
    )


def _domains_for_contacts(email_values: list[str], form_url: str | None) -> list[str]:
    """Registrable contact domains, never a form/privacy platform host."""
    domains: list[str] = []
    for email in email_values:
        domain = domain_of_email(email)
        if domain and not is_platform(domain) and domain not in domains:
            domains.append(domain)
    if form_url:
        host = host_of(form_url)
        domain = registrable(host) if host else None
        if domain and not is_platform(host) and domain not in domains:
            domains.append(domain)
    return domains


def _plain_domains(record: dict) -> list[str]:
    """The merged domain list, lower-cased and without platform hosts."""
    domains: list[str] = []
    for value in record.get("domains") or []:
        domain = str(value).lower()
        if domain and not is_platform(domain) and domain not in domains:
            domains.append(domain)
    return domains


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build(rows: list[tuple[int, dict]]) -> tuple[list[dict], dict]:
    """Build the seed records and the metadata counters.

    *rows* is ``[(line_number, parsed_json_object), ...]``.  Raises
    :class:`BuildError` on an unknown repo or an unsupported scope value.
    """
    records: list[dict] = []
    dropped_no_source = 0
    dropped_touched_records = 0
    dropped_fields = 0

    for lineno, record in rows:
        sources = record.get("sources") or []

        for source in sources:
            repo = source.get("repo")
            if repo not in KEEP_REPOS and repo not in DROP_REPOS:
                raise BuildError(f"line {lineno}: unknown source repo {repo!r}")

        kept_sources = [s for s in sources if s.get("repo") in KEEP_REPOS]
        dropped_sources = [s for s in sources if s.get("repo") in DROP_REPOS]

        if not kept_sources:
            dropped_no_source += 1
            continue

        touched = bool(dropped_sources)
        if touched:
            dropped_touched_records += 1

        values: dict[str, object] = {}
        for field in ATTRIBUTED_FIELDS:
            chosen = record.get(field)
            if chosen is None or chosen == "":
                continue
            if touched:
                attributed = _attributed_value(record, field, chosen)
                if attributed is None:
                    dropped_fields += 1
                    continue
                values[field] = attributed
            else:
                values[field] = chosen

        contacts: list[dict] = []
        email_values: list[str] = []

        for field in _EMAIL_KINDS:
            value = values.get(field)
            if not value:
                continue
            if looks_personal(value, False):
                dropped_fields += 1
                continue
            email_values.append(value)
            contacts.append(_contact(record, field, field, value, kept_sources))

        form_url = values.get("form_url")
        if form_url:
            contacts.append(
                _contact(record, "form_url", "form_url", form_url, kept_sources)
            )

        postal = values.get("postal_address")
        if postal:
            contacts.append(
                _contact(record, "postal_address", "postal", postal, kept_sources)
            )

        # For a record touched by a dropped source the merged domain list is
        # not licence-clean: it cannot say which source supplied each domain.
        # Reduce it to the domains of the kept contact values (D08).  A record
        # with only kept sources may keep its merged domain list.
        domains = (
            _domains_for_contacts(email_values, form_url)
            if touched
            else _plain_domains(record)
        )

        for contact in contacts:
            if contact["kind"] in _EMAIL_KINDS:
                domain = domain_of_email(contact["value"])
                contact["offdomain"] = bool(
                    is_platform(domain) or domain not in domains
                )

        scope, scope_reason = _scope_for(record, lineno)
        country = values.get("country")

        # Id: a delistd id wins; then the first domain; then the normalised
        # name.  Collisions are resolved after every record is built.
        broker_id = None
        for source in kept_sources:
            if source.get("repo") == "delistd" and source.get("id"):
                broker_id = source["id"]
                break
        if not broker_id and domains:
            broker_id = "d-" + domains[0].replace(".", "-")
        if not broker_id:
            broker_id = "n-" + norm_name(record.get("name", "")).replace(" ", "-")

        records.append(
            {
                "id": broker_id,
                "name": record.get("name") or "",
                "domains": domains,
                "country": country,
                "scope": scope,
                "scope_reason": scope_reason,
                "categories": record.get("categories") or [],
                "language": _language_for(country),
                "contacts": contacts,
                "sources": [
                    {
                        "repo": source.get("repo"),
                        "path": source.get("path"),
                        "licence": source.get("licence"),
                        "verified": source.get("verified"),
                        "researched": source.get("researched"),
                    }
                    for source in kept_sources
                ],
                "dropped_touched": touched,
            }
        )

    _resolve_id_collisions(records)
    shared_contacts = _mark_shared_contacts(records)
    for record in records:
        reason = DISABLED_BY_DEFAULT.get(record["id"])
        if reason:
            record["enabled"] = False
            record["disabled_reason"] = reason
    records.sort(key=lambda item: item["id"])

    by_scope = {
        "in_scope": 0,
        "unknown_scope": 0,
        "out_of_scope": 0,
        "excluded": 0,
    }
    for record in records:
        by_scope[record["scope"]] += 1
    meta = {
        "records_in": len(rows),
        "records_out": len(records),
        "dropped_no_source": dropped_no_source,
        "by_scope": by_scope,
        "dropped_touched_records": dropped_touched_records,
        "dropped_fields": dropped_fields,
        "shared_contacts": shared_contacts,
    }
    return records, meta


def _resolve_id_collisions(records: list[dict]) -> None:
    """Append ``-2``, ``-3`` ... to a repeated id, in input order."""
    seen: set[str] = set()
    for record in records:
        base = record["id"]
        candidate = base
        counter = 2
        while candidate in seen:
            candidate = f"{base}-{counter}"
            counter += 1
        seen.add(candidate)
        record["id"] = candidate


def _mark_shared_contacts(records: list[dict]) -> int:
    """Flag email contacts that appear on more than one record (M12)."""
    groups: dict[str, list[tuple[str, dict]]] = collections.defaultdict(list)
    for record in records:
        for contact in record["contacts"]:
            if contact["kind"] in _EMAIL_KINDS:
                groups[contact["value"].lower()].append((record["id"], contact))

    shared = 0
    for items in groups.values():
        if len(items) < 2:
            continue
        ids = sorted({broker_id for broker_id, _contact in items})
        for broker_id, contact in items:
            others = sorted(other for other in ids if other != broker_id)
            if others:
                contact["shared_with"] = others
                shared += 1
    return shared


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------


def read_input(path) -> tuple[list[tuple[int, dict]], bytes]:
    """Read the merged JSONL file, returning ``(rows, raw_bytes)``."""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8")
    rows: list[tuple[int, dict]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BuildError(f"line {lineno}: invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise BuildError(f"line {lineno}: record is not a JSON object")
        rows.append((lineno, value))
    return rows, raw


def _meta_path(out_path: Path) -> Path:
    """Return the metadata path that sits beside *out_path*."""
    if out_path.suffix == ".jsonl":
        return out_path.with_name(out_path.stem + ".meta.json")
    return out_path.with_name(out_path.name + ".meta.json")


def seed_bytes(records: list[dict]) -> bytes:
    """Serialise the seed deterministically (sorted keys, one line each)."""
    lines = [
        json.dumps(record, ensure_ascii=False, sort_keys=True) for record in records
    ]
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def write_outputs(out_path, records: list[dict], meta: dict) -> Path:
    """Write the seed and its metadata beside *out_path*."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(seed_bytes(records))

    meta_path = _meta_path(target)
    meta_path.write_bytes(
        (json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
            "utf-8"
        )
    )
    return meta_path


def main(argv=None) -> int:
    """Run the builder; return 0 on success and 1 on any error."""
    parser = _Parser(
        prog="build_seed.py",
        description="Build the Brokerrights broker seed from the merged list.",
    )
    parser.add_argument(
        "--in",
        dest="input",
        metavar="PATH",
        required=True,
        help="merged JSONL input (extract/brokers-merged.jsonl)",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help="seed JSONL to write (metadata goes beside it)",
    )
    parser.add_argument(
        "--check",
        metavar="PATH",
        help="rebuild in memory and compare with this committed seed",
    )
    args = parser.parse_args(argv)

    if not args.out and not args.check:
        parser.error("one of --out or --check is required")

    try:
        rows, raw = read_input(args.input)
        records, meta = build(rows)
    except (BuildError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    meta["input_sha256"] = hashlib.sha256(raw).hexdigest()
    meta["built"] = datetime.date.today().isoformat()

    if args.check:
        target = Path(args.check)
        try:
            committed = target.read_bytes()
        except OSError as exc:
            print(f"error: cannot read {target}: {exc}", file=sys.stderr)
            return 1
        if committed != seed_bytes(records):
            print(f"error: {target} is out of date", file=sys.stderr)
            return 1
        print(f"{target}: up to date")
        return 0

    meta_path = write_outputs(args.out, records, meta)
    print(f"wrote {args.out} ({meta['records_out']} records)")
    print(f"wrote {meta_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
