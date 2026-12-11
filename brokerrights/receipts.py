"""Write-once receipts with a SHA-256 hash chain (PLAN.md WP03).

A receipt row is immutable: there is no code path in this module (or any other
module) that changes or removes a ``receipts`` row.  Content is stored once,
named after its own hash, under ``$BR_HOME/receipts/<kind>/<yyyy>/<mm>/`` and
made read-only.  Every row carries ``prev_hash`` and ``row_hash`` so that
:func:`verify` can detect a changed column, a broken link or a modified (or
missing) content file.

The module also registers the ``receipts`` command group:

* ``receipts verify [--no-files]`` (exit 40 when the chain or a file is bad)
* ``receipts export --case REF --dest DIR``
* ``receipts purge --closed-before YYYY-MM-DD`` (human only)
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import logging
import os
from pathlib import Path

from . import db, paths, safety, util
from .errors import SafetyRefusal, UsageError

logger = logging.getLogger(__name__)

#: The ``prev_hash`` of the first row of a chain.
GENESIS = "0" * 64

#: Columns selected everywhere a full receipt row is needed.
_RECEIPT_COLUMNS = (
    "seq",
    "kind",
    "ref_table",
    "ref_id",
    "content_path",
    "content_sha256",
    "meta_json",
    "created_at",
    "prev_hash",
    "row_hash",
)

_SELECT_ROWS = "SELECT " + ", ".join(_RECEIPT_COLUMNS) + " FROM receipts"


# ---------------------------------------------------------------------------
# Hashing and small helpers
# ---------------------------------------------------------------------------


def _row_hash(
    prev_hash: str,
    kind: str,
    ref_table: str | None,
    ref_id,
    content_path: str | None,
    content_sha256: str,
    created_at: str,
    meta_json: str,
) -> str:
    """Recompute the chain hash for one receipt (§5, m4)."""
    parts = [
        prev_hash,
        kind,
        ref_table or "",
        str(ref_id) if ref_id is not None else "",
        content_path or "",
        content_sha256,
        created_at,
        meta_json,
    ]
    return util.sha256_hex("\n".join(parts).encode("utf-8"))


def _fetch_dicts(conn, sql: str, params=()) -> list[dict]:
    """Return query results as plain dicts (works with any row factory)."""
    cursor = conn.execute(sql, params)
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _head(conn) -> str:
    """Return the current chain head, or the genesis hash for an empty chain."""
    row = conn.execute(
        "SELECT row_hash FROM receipts ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    return row[0] if row is not None else GENESIS


def _rows_for_seqs(conn, seqs) -> list[dict]:
    """Return full receipt rows for *seqs*, in seq order."""
    ordered = sorted(set(seqs))
    if not ordered:
        return []
    placeholders = ",".join("?" for _ in ordered)
    return _fetch_dicts(
        conn,
        f"{_SELECT_ROWS} WHERE seq IN ({placeholders}) ORDER BY seq",
        tuple(ordered),
    )


def _purged_seqs(rows) -> set[int]:
    """Collect the seq numbers listed in every ``purge`` row's meta."""
    purged: set[int] = set()
    for row in rows:
        if row["kind"] != "purge":
            continue
        try:
            meta = json.loads(row["meta_json"])
        except (TypeError, ValueError):
            continue
        values = meta.get("purged_seqs") if isinstance(meta, dict) else None
        if not isinstance(values, list):
            continue
        for value in values:
            try:
                purged.add(int(value))
            except (TypeError, ValueError):
                continue
    return purged


@contextlib.contextmanager
def _transaction(conn):
    """Use the caller's transaction, or open one for a single operation."""
    if getattr(conn, "in_transaction", False):
        yield conn
        return
    with db.transaction(conn):
        yield conn


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def store(
    conn,
    kind: str,
    content: bytes | None,
    meta: dict,
    *,
    ref_table=None,
    ref_id=None,
    ext: str = "bin",
) -> int:
    """Append one immutable receipt row and return its ``seq``.

    ``meta`` is canonical JSON.  It may hold email addresses (broker contacts
    are evidence), but never a secret: if redacting the three secret
    environment values would change it, nothing is stored and a
    :class:`SafetyRefusal` is raised (PLAN.md WP03, §6.0 rule 9).

    Content is written once under its SHA-256 name and made read-only.  Two
    stores of the same content therefore share one file but still produce two
    rows.  A file whose bytes no longer match its name is refused.
    """
    meta_json = util.canonical_json(meta)
    if util.redact_secrets(meta_json) != meta_json:
        raise SafetyRefusal("receipt meta contains a secret value")

    created_at = util.utcnow_iso()

    content_path: str | None = None
    if content is not None:
        content_sha256 = util.sha256_hex(content)
        year = created_at[0:4]
        month = created_at[5:7]
        content_path = f"receipts/{kind}/{year}/{month}/{content_sha256}.{ext}"
        target = paths.home() / content_path
        if target.exists():
            try:
                existing_hash = util.sha256_hex(target.read_bytes())
            except OSError as exc:
                raise SafetyRefusal(
                    f"receipt file cannot be read: {content_path}: {exc}"
                ) from exc
            if existing_hash != content_sha256:
                raise SafetyRefusal(
                    f"receipt file hash differs: {content_path}"
                )
            try:
                os.chmod(target, 0o444)
            except OSError:
                pass
        else:
            util.atomic_write(target, content)
            try:
                os.chmod(target, 0o444)
            except OSError:
                pass
    else:
        content_sha256 = util.sha256_hex(b"")

    with _transaction(conn):
        prev_hash = _head(conn)
        row_hash = _row_hash(
            prev_hash,
            kind,
            ref_table,
            ref_id,
            content_path,
            content_sha256,
            created_at,
            meta_json,
        )
        cursor = conn.execute(
            "INSERT INTO receipts (kind, ref_table, ref_id, content_path, "
            "content_sha256, meta_json, created_at, prev_hash, row_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                ref_table,
                None if ref_id is None else str(ref_id),
                content_path,
                content_sha256,
                meta_json,
                created_at,
                prev_hash,
                row_hash,
            ),
        )
        seq = int(cursor.lastrowid)

    logger.info("receipt %s stored (%s)", seq, kind)
    return seq


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def verify(conn, *, check_files: bool = True) -> dict:
    """Recompute the whole chain and (by default) every content file.

    Returns ``{"ok", "rows", "head", "errors"}`` where each error names a
    ``seq`` and a short ``problem``.  Content files listed in a ``purge`` row's
    meta are expected to be absent and are not treated as errors.  A purge
    row may come after the rows it lists, so purge metadata is collected
    before the walk starts.
    """
    rows = _fetch_dicts(conn, f"{_SELECT_ROWS} ORDER BY seq")
    purged = _purged_seqs(rows)

    errors: list[dict] = []
    expected_seq = 1
    previous_hash = GENESIS

    for row in rows:
        seq = int(row["seq"])

        if seq != expected_seq:
            errors.append({"seq": seq, "problem": "seq gap"})
        expected_seq = seq + 1

        if row["prev_hash"] != previous_hash:
            errors.append({"seq": seq, "problem": "prev_hash linkage broken"})

        recomputed = _row_hash(
            row["prev_hash"],
            row["kind"],
            row["ref_table"],
            row["ref_id"],
            row["content_path"],
            row["content_sha256"],
            row["created_at"],
            row["meta_json"],
        )
        if recomputed != row["row_hash"]:
            errors.append({"seq": seq, "problem": "row_hash mismatch"})

        if check_files and row["content_path"] and seq not in purged:
            content_path = paths.home() / row["content_path"]
            if not content_path.is_file():
                errors.append({"seq": seq, "problem": "content file missing"})
            else:
                try:
                    actual = util.sha256_hex(content_path.read_bytes())
                except OSError:
                    errors.append(
                        {"seq": seq, "problem": "content file unreadable"}
                    )
                else:
                    if actual != row["content_sha256"]:
                        errors.append(
                            {"seq": seq, "problem": "content hash mismatch"}
                        )

        # The next row must link to what this row's columns actually hash to,
        # so tampering with this row also exposes the broken link that follows.
        previous_hash = recomputed

    head = rows[-1]["row_hash"] if rows else GENESIS
    return {
        "ok": not errors,
        "rows": len(rows),
        "head": head,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Anchor
# ---------------------------------------------------------------------------


def anchor(conn, run_id) -> str:
    """Append a ``chain_anchor`` row and return the new head hash."""
    with _transaction(conn):
        head_before = _head(conn)
        seq = store(
            conn,
            "chain_anchor",
            None,
            {"run_id": run_id, "head_before": head_before},
        )
        row = conn.execute(
            "SELECT row_hash FROM receipts WHERE seq = ?", (seq,)
        ).fetchone()
        return row[0]


# ---------------------------------------------------------------------------
# Case linkage, export and purge
# ---------------------------------------------------------------------------


def _case_receipt_seqs(conn, case_id) -> set[int]:
    """Return the seqs of every receipt linked to *case_id*.

    Links are ``messages.eml_receipt_seq`` and the ``ref_table``/``ref_id``
    pair on the case's requests, messages and complaints.
    """
    seqs: set[int] = set()

    for row in _fetch_dicts(
        conn,
        "SELECT eml_receipt_seq FROM messages "
        "WHERE case_id = ? AND eml_receipt_seq IS NOT NULL",
        (case_id,),
    ):
        seqs.add(int(row["eml_receipt_seq"]))

    for table, sql in (
        ("requests", "SELECT id FROM requests WHERE case_id = ?"),
        ("messages", "SELECT id FROM messages WHERE case_id = ?"),
        ("complaints", "SELECT id FROM complaints WHERE case_id = ?"),
    ):
        for linked in _fetch_dicts(conn, sql, (case_id,)):
            for row in _fetch_dicts(
                conn,
                "SELECT seq FROM receipts WHERE ref_table = ? AND ref_id = ?",
                (table, str(linked["id"])),
            ):
                seqs.add(int(row["seq"]))

    return seqs


def _excerpt_row(row: dict) -> dict:
    """The stable, serialisable form of one receipt row in an export."""
    return {column: row[column] for column in _RECEIPT_COLUMNS}


def export(conn, case_id, dest_dir) -> Path:
    """Copy every receipt file linked to a case, plus a chain excerpt.

    Files are copied by reading the bytes and writing them with
    :func:`util.atomic_write` (§6.0 rule 13); the original read-only file is
    never moved or changed.  ``chain_excerpt.json`` holds the linked rows with
    their hashes and the current chain head.
    """
    destination = Path(dest_dir)
    destination.mkdir(parents=True, exist_ok=True)

    seqs = _case_receipt_seqs(conn, case_id)
    rows = _rows_for_seqs(conn, seqs)
    purged = _purged_seqs(_fetch_dicts(conn, f"{_SELECT_ROWS}"))

    for row in rows:
        content_path = row["content_path"]
        if not content_path:
            continue
        source = paths.home() / content_path
        if not source.is_file():
            if int(row["seq"]) in purged:
                continue
            raise SafetyRefusal(f"receipt file missing: {content_path}")
        util.atomic_write(destination / Path(content_path).name, source.read_bytes())

    excerpt = {
        "head": _head(conn),
        "rows": [_excerpt_row(row) for row in rows],
    }
    util.atomic_write(
        destination / "chain_excerpt.json",
        util.canonical_json(excerpt).encode("utf-8"),
    )
    return destination


def purge(conn, closed_before: _dt.date) -> dict:
    """Delete content files of cases closed before *closed_before*.

    Rows are never removed.  One ``purge`` row records which seq numbers lost
    their file, so :func:`verify` keeps the chain valid.  This is a human-only
    action: the gate is called as ``safety.require_human`` so tests can patch
    the module attribute (§6.0 rule 11).
    """
    safety.require_human("receipts purge", "PURGE")

    if isinstance(closed_before, _dt.datetime):
        closed_before = closed_before.date()
    if not isinstance(closed_before, _dt.date):
        raise UsageError("closed_before must be a date")
    cutoff = closed_before.isoformat()

    case_rows = _fetch_dicts(
        conn,
        "SELECT id FROM cases WHERE closed_at IS NOT NULL AND closed_at < ?",
        (cutoff,),
    )
    seqs: set[int] = set()
    for case_row in case_rows:
        seqs.update(_case_receipt_seqs(conn, case_row["id"]))

    purged: list[int] = []
    for row in _rows_for_seqs(conn, seqs):
        content_path = row["content_path"]
        if not content_path:
            continue
        target = paths.home() / content_path
        if not target.exists():
            continue
        try:
            os.chmod(target, 0o666)
        except OSError:
            pass
        try:
            target.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SafetyRefusal(
                f"cannot purge receipt file: {content_path}: {exc}"
            ) from exc
        purged.append(int(row["seq"]))

    purged = sorted(set(purged))
    meta = {
        "purged_seqs": purged,
        "closed_before": cutoff,
        "count": len(purged),
    }
    with _transaction(conn):
        purge_seq = store(conn, "purge", None, meta)
        head = _head(conn)

    logger.info("purged %s receipt file(s), purge row %s", len(purged), purge_seq)
    return {
        "closed_before": cutoff,
        "purged_seqs": purged,
        "count": len(purged),
        "seq": purge_seq,
        "head": head,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def cmd_verify(args) -> tuple[dict, int]:
    """Recompute the chain and files; exit 40 when not ok."""
    from . import cli, errors

    conn = _connect()
    try:
        result = verify(conn, check_files=not getattr(args, "no_files", False))
    finally:
        conn.close()

    if not cli._wants_json(args):
        print(f"receipts: {result['rows']} row(s)")
        print(f"head: {result['head']}")
        if result["ok"]:
            print("chain: ok")
        else:
            for problem in result["errors"]:
                print(f"error: seq {problem['seq']}: {problem['problem']}")
    return result, (errors.OK if result["ok"] else errors.SAFETY_REFUSAL)


def cmd_export(args) -> dict:
    """Copy the receipts linked to one case into a folder."""
    from . import cli

    # raw broker mail and the person's letters go to a folder the caller picks
    safety.require_human("receipts export", "EXPORT")
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id FROM cases WHERE ref = ?", (args.case,)
        ).fetchone()
        if row is None:
            raise UsageError(f"case not found: {args.case}")
        destination = export(conn, row[0], args.dest)
        head = _head(conn)
    finally:
        conn.close()

    data = {
        "case": args.case,
        "dest": str(destination),
        "head": head,
    }
    if not cli._wants_json(args):
        print(f"exported: {destination}")
        print(f"head: {head}")
    return data


def cmd_purge(args) -> dict:
    """Delete content files of cases closed before a local date (human only)."""
    from . import cli

    try:
        closed_before = _dt.date.fromisoformat(args.closed_before)
    except ValueError:
        raise UsageError(
            f"--closed-before is not a date: {args.closed_before}"
        ) from None

    conn = _connect()
    try:
        data = purge(conn, closed_before)
    finally:
        conn.close()

    if not cli._wants_json(args):
        print(f"purged: {data['count']} file(s)")
        print(f"purge receipt: {data['seq']}")
    return data


def register(subparsers) -> None:
    """Register the ``receipts`` command group (PLAN.md WP03)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "receipts", help="evidence receipts and the hash chain", parents=[common]
    )
    subparsers_receipts = parser.add_subparsers(
        dest="receipts_command", metavar="SUBCOMMAND"
    )

    verify_parser = subparsers_receipts.add_parser(
        "verify", help="verify the chain and content files", parents=[common]
    )
    verify_parser.add_argument(
        "--no-files",
        action="store_true",
        help="check only the chain, not the content files",
    )
    verify_parser.set_defaults(func=cmd_verify, command="receipts verify")

    export_parser = subparsers_receipts.add_parser(
        "export", help="copy a case's receipts and chain excerpt", parents=[common]
    )
    export_parser.add_argument(
        "--case", metavar="REF", required=True, help="case reference"
    )
    export_parser.add_argument(
        "--dest", metavar="DIR", required=True, help="destination folder"
    )
    export_parser.set_defaults(func=cmd_export, command="receipts export")

    purge_parser = subparsers_receipts.add_parser(
        "purge", help="delete content files of long-closed cases (human only)",
        parents=[common],
    )
    purge_parser.add_argument(
        "--closed-before",
        metavar="YYYY-MM-DD",
        required=True,
        help="delete files of cases closed before this date",
    )
    purge_parser.set_defaults(func=cmd_purge, command="receipts purge")


__all__ = [
    "GENESIS",
    "anchor",
    "export",
    "purge",
    "register",
    "store",
    "verify",
]
