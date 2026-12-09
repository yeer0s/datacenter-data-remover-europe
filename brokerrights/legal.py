"""The legal register shipped as data (PLAN.md WP06b).

``data/laws/eu-gdpr.json`` is the machine-readable copy of Appendix A and
Appendix B: each ``L`` (GDPR), ``E`` (EDPB guidelines) and ``C`` (authority
page) id carries the verbatim quote from the plan, and each ``B`` id carries
its ``UNVERIFIED - needs primary source`` text.  The register is data, not
code: this module only reads it, so a quote can never be edited on the way
out (WP06 rule 5).

The ``legal`` command group is read-only and therefore allowed to an agent:
it shows one provision (``legal show ID``) or the whole list
(``legal list``).
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
from datetime import date
from pathlib import Path

from .errors import UsageError

logger = logging.getLogger(__name__)

#: Register that ships with the repo.  ``data/`` sits beside the package.
LEGAL_PATH = Path(__file__).resolve().parents[1] / "data" / "laws" / "eu-gdpr.json"


# ---------------------------------------------------------------------------
# Library interface
# ---------------------------------------------------------------------------


def load() -> dict:
    """Return the parsed register (``pack``, ``sources``, ``provisions``, ...).

    The file is read on every call and never cached, so a register replaced on
    disk (for example by a reviewed legal pack) is seen by the next command.
    """
    raw = LEGAL_PATH.read_text(encoding="utf-8")
    return json.loads(raw)


def quote(provision_id: str) -> str:
    """Return the verbatim ``quote`` of *provision_id*.

    An unknown id raises :class:`KeyError` (WP06 test 9); callers that accept
    an id from a human turn it into a usage error themselves.
    """
    return load()["provisions"][provision_id]["quote"]


def review_overdue(today: date) -> bool:
    """True when *today* is after the pack's ``review_by`` date (H012).

    A pack without ``review_by`` never reports overdue: the health check warns
    only when the register itself says a review date has passed.
    """
    review_by = load().get("review_by")
    if not review_by:
        return False
    return _as_date(today) > date.fromisoformat(str(review_by))


def _as_date(value) -> date:
    """Turn a date, datetime or ISO-8601 string into a date."""
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    return date.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# CLI commands (read-only, agent-allowed)
# ---------------------------------------------------------------------------


def _source_url(pack: dict, provision: dict) -> str:
    """Return the URL that backs *provision*, or an empty string."""
    sources = pack.get("sources") or {}
    return str(sources.get(provision.get("source", ""), ""))


def cmd_show(args) -> dict:
    """Show one provision by id."""
    from . import cli

    pack = load()
    provision_id = args.id
    try:
        provision = pack["provisions"][provision_id]
    except KeyError:
        raise UsageError(f"unknown legal id: {provision_id}") from None

    data = {"id": provision_id, **provision}
    url = _source_url(pack, provision)
    if url:
        data["url"] = url

    if not cli._wants_json(args):
        cite = provision.get("cite", "")
        print(f"{provision_id}: {cite}")
        print(provision.get("quote", ""))
        source = provision.get("source", "")
        page = provision.get("page", "")
        where = source + (f", page {page}" if page else "")
        if url:
            print(f"source: {where} {url}")
        elif where:
            print(f"source: {where}")
    return data


def cmd_list(args) -> dict:
    """List every provision id with its citation."""
    from . import cli

    pack = load()
    rows = [
        {
            "id": provision_id,
            "cite": provision.get("cite", ""),
            "source": provision.get("source", ""),
        }
        for provision_id, provision in pack["provisions"].items()
    ]
    data = {
        "pack": pack.get("pack", ""),
        "version": pack.get("version", ""),
        "review_by": pack.get("review_by", ""),
        "count": len(rows),
        "unverified_count": len(pack.get("unverified") or {}),
        "provisions": rows,
    }

    if not cli._wants_json(args):
        for row in rows:
            print(f"{row['id']}\t{row['cite']}")
    return data


def register(subparsers) -> None:
    """Register the read-only ``legal`` command group (PLAN.md WP06b)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "legal", help="show the legal register (read-only)", parents=[common]
    )
    subparsers_legal = parser.add_subparsers(
        dest="legal_command", metavar="SUBCOMMAND"
    )

    show_parser = subparsers_legal.add_parser(
        "show", help="show one provision", parents=[common]
    )
    show_parser.add_argument("id", metavar="ID", help="provision id, e.g. L03")
    show_parser.set_defaults(func=cmd_show, command="legal show")

    list_parser = subparsers_legal.add_parser(
        "list", help="list every provision", parents=[common]
    )
    list_parser.set_defaults(func=cmd_list, command="legal list")


__all__ = [
    "LEGAL_PATH",
    "load",
    "quote",
    "register",
    "review_overdue",
]
