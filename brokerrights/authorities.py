"""Data protection authorities (PLAN.md WP15a).

``data/authorities.json`` holds the verified authority entries.  :func:`load`
upserts them into the ``authorities`` table and :func:`for_subject` returns the
entry for the subject's habitual residence (D18), or ``None`` when the plan has
no verified entry for that country (Q11).
"""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path

from . import db

logger = logging.getLogger(__name__)

#: File that ships with the repo.  ``data/`` sits beside the package.
AUTHORITIES_PATH = Path(__file__).resolve().parents[1] / "data" / "authorities.json"


@contextlib.contextmanager
def _transaction(conn):
    """Use the caller's transaction, or open one for this operation."""
    if getattr(conn, "in_transaction", False):
        yield conn
        return
    with db.transaction(conn):
        yield conn


def load(conn, path=None) -> int:
    """Upsert the authorities file into the ``authorities`` table; return the entry count."""
    entries = json.loads(Path(path or AUTHORITIES_PATH).read_text(encoding="utf-8"))
    with _transaction(conn):
        for entry in entries:
            conn.execute(
                "INSERT INTO authorities (code, country, name, acronym, website, complaint_url, "
                "postal_address, email, languages_json, source_urls_json, checked_on) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(code) DO UPDATE SET country=excluded.country, name=excluded.name, "
                "acronym=excluded.acronym, website=excluded.website, "
                "complaint_url=excluded.complaint_url, postal_address=excluded.postal_address, "
                "email=excluded.email, languages_json=excluded.languages_json, "
                "source_urls_json=excluded.source_urls_json, checked_on=excluded.checked_on",
                (
                    entry["code"],
                    entry["country"],
                    entry["name"],
                    entry.get("acronym"),
                    entry["website"],
                    entry.get("complaint_url"),
                    entry.get("postal_address"),
                    entry.get("email"),
                    json.dumps(entry["languages"]),
                    json.dumps(entry["source_urls"]),
                    entry["checked_on"],
                ),
            )
    return len(entries)


def for_subject(conn, subject):
    """Return the authority row for the subject's country, or ``None``."""
    country = (subject["country"] or "").strip().upper()
    return conn.execute("SELECT * FROM authorities WHERE code = ?", (country,)).fetchone()
