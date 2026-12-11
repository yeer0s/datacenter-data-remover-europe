"""SQLite connection, numbered migrations and backups (PLAN.md WP02).

The database lives at ``$BR_HOME/brokerrights.db``.  :func:`connect` opens it
in autocommit mode (``isolation_level=None``) so every caller decides where a
transaction starts; :func:`migrate` applies ``NNNN_*.sql`` files in order, but
never without taking a backup first (D28: the DB file and every backup are
created 0600).  Migration files are append-only and pinned in
``brokerrights/migrations/CHECKSUMS``.

The module also registers the ``db check`` command through
``register(subparsers)``; ``brokerrights.cli`` lists it in
``COMMAND_MODULES``.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import re
import sqlite3
from importlib import resources
from pathlib import Path

from . import paths
from .errors import SafetyRefusal

# ``NNNN_<name>.sql``; the number is the schema version.
_MIGRATION_RE = re.compile(r"^(\d{4})_.*\.sql$")

# Backups kept per label prefix (PLAN.md WP02):
#   pre-*  (made before a migration)  -> 10 newest
#   daily* (made by a routine)        -> 14 newest
_KEEP_PRE = 10
_KEEP_DAILY = 14

BACKUP_FOLDER = "backups"

_SQL_COMMENT_LINE = re.compile(r"^\s*--")


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def default_path() -> Path:
    """Return the default database path ``$BR_HOME/brokerrights.db``."""
    return paths.home() / paths.DB_NAME


def _create_private_file(path: Path) -> None:
    """Create *path* with mode 0600 if it does not exist yet (D28).

    ``sqlite3.connect`` would create the file with the process umask; an
    ``os.open`` first guarantees the file is not group- or world-readable on
    POSIX, and SQLite happily adopts the existing empty file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)


def connect(path=None) -> sqlite3.Connection:
    """Open the database with WAL, foreign keys and a busy timeout.

    *path* defaults to ``$BR_HOME/brokerrights.db``.  A missing file is created
    first through ``os.open(..., 0o600)`` so it starts life private (D28).
    """
    target = default_path() if path is None else Path(path)
    paths.assert_writable(target)
    _create_private_file(target)

    conn = sqlite3.connect(str(target), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def _package_migrations():
    """Return the ``brokerrights/migrations`` folder through importlib.resources."""
    return resources.files("brokerrights").joinpath("migrations")


def _migration_entries(migrations_dir=None) -> list[tuple[int, str, str]]:
    """Return ``(number, filename, sql_text)`` sorted by number.

    *migrations_dir* is a ``pathlib.Path`` in tests; ``None`` means the
    migration folder shipped inside the package (read through
    ``importlib.resources``).
    """
    if migrations_dir is None:
        base = _package_migrations()
        candidates = [(entry.name, entry) for entry in base.iterdir()]
        reader = lambda entry: entry.read_text(encoding="utf-8")  # noqa: E731
    else:
        base = Path(migrations_dir)
        candidates = [
            (entry.name, entry) for entry in base.iterdir() if entry.is_file()
        ]
        reader = lambda entry: entry.read_text(encoding="utf-8")  # noqa: E731

    found: list[tuple[int, str, str]] = []
    for name, entry in candidates:
        match = _MIGRATION_RE.match(name)
        if match:
            found.append((int(match.group(1)), name, reader(entry)))
    found.sort(key=lambda item: item[0])
    return found


def _only_comments(statement: str) -> bool:
    """True when *statement* holds blank lines and ``--`` comments only."""
    for line in statement.splitlines():
        stripped = line.strip()
        if not stripped or _SQL_COMMENT_LINE.match(stripped):
            continue
        return False
    return True


def split_statements(sql: str) -> list[str]:
    """Split *sql* on ``;`` followed by a newline, ignoring quoted text.

    ``sqlite3.Connection.executescript`` would commit any open transaction, so
    migrations run statement by statement inside one explicit
    ``BEGIN IMMEDIATE``.  Quotes (``'...'`` with ``''`` escaping and
    ``"..."``) and ``--`` line comments are respected; a semicolon inside a
    string or a comment does not split.
    """
    statements: list[str] = []
    buffer: list[str] = []
    in_single = False
    in_double = False
    index = 0
    length = len(sql)

    while index < length:
        char = sql[index]

        if in_single:
            buffer.append(char)
            if char == "'":
                if index + 1 < length and sql[index + 1] == "'":
                    buffer.append(sql[index + 1])
                    index += 2
                    continue
                in_single = False
            index += 1
            continue

        if in_double:
            buffer.append(char)
            if char == '"':
                if index + 1 < length and sql[index + 1] == '"':
                    buffer.append(sql[index + 1])
                    index += 2
                    continue
                in_double = False
            index += 1
            continue

        if char == "'":
            in_single = True
            buffer.append(char)
            index += 1
            continue

        if char == '"':
            in_double = True
            buffer.append(char)
            index += 1
            continue

        if char == "-" and index + 1 < length and sql[index + 1] == "-":
            end = sql.find("\n", index)
            if end == -1:
                buffer.append(sql[index:])
                index = length
                continue
            buffer.append(sql[index : end + 1])
            index = end + 1
            continue

        if char == ";":
            rest = sql[index + 1 :]
            if rest.startswith("\r\n") or rest.startswith("\n"):
                statement = "".join(buffer).strip()
                if statement and not _only_comments(statement):
                    statements.append(statement)
                buffer = []
                index += 1
                if rest.startswith("\r\n"):
                    index += 1
                continue

        buffer.append(char)
        index += 1

    tail = "".join(buffer).strip()
    if tail and not _only_comments(tail):
        statements.append(tail)
    return statements


def _user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row is not None else 0


def dangling_references(conn: sqlite3.Connection) -> list[dict]:
    """Return the rows whose foreign key names a row that does not exist."""
    found = []
    for row in conn.execute("PRAGMA foreign_key_check").fetchall():
        table, rowid, parent, fkid = row[0], row[1], row[2], row[3]
        column = next(
            (item[3] for item in conn.execute(f'PRAGMA foreign_key_list("{table}")')
             if item[0] == fkid),
            "?",
        )
        found.append({"table": table, "id": rowid, "column": column, "parent": parent})
    return found


#: The only references migration 0005 (the ``human_tasks`` rebuild) trips over.
_MIGRATION_BLOCKING = {("human_tasks", "case_id"), ("human_tasks", "broker_id")}


def blocking_references(conn: sqlite3.Connection) -> list[dict]:
    """Return the dangling references that stop migration 0005 (and nothing else)."""
    return [item for item in dangling_references(conn)
            if (item["table"], item["column"]) in _MIGRATION_BLOCKING]


def _dangling_guidance(conn: sqlite3.Connection, exc: Exception) -> str:
    """Return a hint naming the dangling rows when a foreign key stopped a migration."""
    if not isinstance(exc, sqlite3.IntegrityError) or "FOREIGN KEY" not in str(exc):
        return ""
    try:
        rows = blocking_references(conn)
    except sqlite3.Error:
        return ""
    if not rows:
        return ""
    named = "; ".join(
        f"{item['table']} id {item['id']} ({item['column']} names a missing {item['parent']} row)"
        for item in rows
    )
    return (
        f". Rows that point at a record that does not exist: {named}. "
        "A person repairs them with 'python -m brokerrights db repair-dangling' "
        "(it makes a backup first and clears the missing reference), then runs the "
        "command again"
    )


def migrate(conn: sqlite3.Connection, migrations_dir=None) -> list[int]:
    """Apply every migration above ``PRAGMA user_version``, in order.

    Each migration is preceded by a backup labelled ``pre-NNNN``; if the backup
    fails the migration does not run.  Statements execute one by one inside
    ``BEGIN IMMEDIATE`` so a failure rolls the whole file back and leaves
    ``user_version`` untouched.  Returns the applied numbers.
    """
    current = _user_version(conn)
    applied: list[int] = []

    for number, _name, text in _migration_entries(migrations_dir):
        if number <= current:
            continue

        label = f"pre-{number:04d}"
        try:
            backup(conn, label=label)
        except Exception as exc:
            raise SafetyRefusal(
                f"migration {number:04d} failed: backup failed: {exc}"
            ) from exc

        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in split_statements(text):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
            conn.execute("COMMIT")
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise SafetyRefusal(
                f"migration {number:04d} failed: {exc}{_dangling_guidance(conn, exc)}"
            ) from exc

        applied.append(number)
        current = number

    return applied


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------


def _backup_label(name: str) -> str:
    """Return the label part of ``<stamp>-<label>.db`` (``""`` if not a backup)."""
    if not name.endswith(".db"):
        return ""
    stem = name[:-3]
    if "-" not in stem:
        return ""
    return stem.split("-", 1)[1]


def _prune_backups(folder: Path) -> None:
    """Keep the 10 newest ``pre-*`` and the 14 newest ``daily*`` backups.

    Any other file in the folder is left alone.
    """
    groups: dict[str, list[tuple[str, Path]]] = {"pre-": [], "daily": []}
    try:
        entries = list(folder.iterdir())
    except OSError:
        return

    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        label = _backup_label(entry.name)
        if label.startswith("pre-"):
            groups["pre-"].append((entry.name, entry))
        elif label.startswith("daily"):
            groups["daily"].append((entry.name, entry))

    for prefix, keep in (("pre-", _KEEP_PRE), ("daily", _KEEP_DAILY)):
        newest = sorted(groups[prefix], key=lambda item: item[0], reverse=True)
        for _name, path in newest[keep:]:
            try:
                path.unlink()
            except OSError:
                pass


def backup(conn: sqlite3.Connection, label: str) -> Path:
    """Copy the database to ``$BR_HOME/backups/<UTC stamp>-<label>.db``.

    The target is created with ``os.open(..., 0o600)`` before
    ``Connection.backup`` writes into it, so the copy is private too (D28).
    The folder is then pruned to the retention limits.
    """
    folder = paths.home() / BACKUP_FOLDER
    folder.mkdir(parents=True, exist_ok=True)

    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"{stamp}-{label}"
    target = folder / f"{stem}.db"
    counter = 2
    while target.exists():
        target = folder / f"{stem}-{counter}.db"
        counter += 1

    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        destination = sqlite3.connect(str(target))
        try:
            conn.backup(destination)
        finally:
            destination.close()
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise

    try:
        os.chmod(target, 0o600)
    except OSError:
        pass

    _prune_backups(folder)
    return target


# ---------------------------------------------------------------------------
# Integrity, transactions, the meta table
# ---------------------------------------------------------------------------


def integrity_ok(conn: sqlite3.Connection) -> bool:
    """True when ``integrity_check`` says ``ok`` and no foreign key is broken."""
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if row is None or row[0] != "ok":
            return False
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.Error:
        return False
    return not broken


_EVIDENCE_LINK = ("messages", "eml_receipt_seq")


def evidence_link_only(conn: sqlite3.Connection) -> list[dict]:
    """The dangling evidence links, when they are the ONLY thing wrong; else ``[]``."""
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if row is None or row[0] != "ok":
            return []
        broken = dangling_references(conn)
    except sqlite3.Error:
        return []
    if broken and all((item["table"], item["column"]) == _EVIDENCE_LINK for item in broken):
        return broken
    return []


def evidence_link_message(rows: list[dict]) -> str:
    """Name the dangling evidence links and the person-only ways out."""
    ids = ", ".join(str(item["id"]) for item in rows)
    return (
        f"{len(rows)} message row(s) (messages id {ids}) point at a receipt that does not "
        "exist (eml_receipt_seq). The evidence link is never cleared silently. A person runs "
        "'python -m brokerrights db repair-dangling --evidence' (a backup is made, the words "
        "CLEAR EVIDENCE LINK are typed, and a receipt records what was cleared), or restores "
        "the newest file in backups/"
    )


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection):
    """Run the body in one ``BEGIN IMMEDIATE`` … ``COMMIT`` transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("COMMIT")


def meta_get(conn: sqlite3.Connection, key: str, default=None):
    """Return the ``meta`` value for *key*, or *default* when absent."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return row[0]


def meta_set(conn: sqlite3.Connection, key: str, value) -> None:
    """Insert or replace one ``meta`` row."""
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# ---------------------------------------------------------------------------
# ``db check`` command
# ---------------------------------------------------------------------------


def cmd_check(args) -> tuple[dict, int]:
    """Check integrity and report the schema version (exit 40 on failure)."""
    from . import cli, errors

    target = default_path()
    conn = connect(target)
    try:
        ok = integrity_ok(conn)
        version = _user_version(conn)
        evidence = [] if ok else evidence_link_only(conn)
    finally:
        conn.close()

    data = {
        "path": str(target),
        "integrity_ok": ok,
        "user_version": version,
    }
    if not cli._wants_json(args):
        print(f"database: {target}")
        print(f"user_version: {version}")
        print("integrity: ok" if ok else "integrity: FAILED")
        if evidence:
            print(evidence_link_message(evidence))
    return data, (errors.OK if ok else errors.SAFETY_REFUSAL)


def cmd_repair_dangling(args) -> tuple[dict, int]:
    """Human-only: clear the task references that block migration 0005, after a backup.

    Only ``human_tasks.case_id`` and ``human_tasks.broker_id`` are cleared.  Any
    other dangling reference (for example the evidence link
    ``messages.eml_receipt_seq``) is left alone: it never blocked a migration.
    """
    from . import cli, errors, safety

    if getattr(args, "evidence", False):
        return _clear_evidence_links(args)
    safety.require_human("db repair-dangling", "REPAIR DANGLING")
    conn = connect()
    try:
        rows = blocking_references(conn)
        kept = []
        repaired = []
        if rows:
            backup(conn, label="pre-repair-dangling")
        for item in rows:
            try:
                with transaction(conn):
                    conn.execute(
                        f'UPDATE "{item["table"]}" SET "{item["column"]}" = NULL '
                        "WHERE rowid = ?", (item["id"],))
                repaired.append(item)
            except sqlite3.IntegrityError as exc:
                item = dict(item, reason=_collision_reason(conn, item, exc))
                kept.append(item)
            except sqlite3.Error:
                kept.append(dict(item, reason=f"{item['column']} cannot be empty"))
        left = blocking_references(conn)
        other = len(dangling_references(conn)) - len(left)
    finally:
        conn.close()

    data = {"repaired": repaired, "not_repaired": kept, "dangling_left": len(left),
            "other_dangling_untouched": other}
    if not cli._wants_json(args):
        for item in repaired:
            print(f"cleared {item['table']} id {item['id']}: {item['column']}")
        for item in kept:
            print(f"NOT repaired {item['table']} id {item['id']}: {item['reason']}")
        if other:
            print(f"{other} other dangling reference(s) left alone: they do not block the migration")
        print(f"dangling references left: {len(left)}")
    return data, (errors.OK if not left else errors.SAFETY_REFUSAL)


def _clear_evidence_links(args) -> tuple[dict, int]:
    """Human-only: clear dangling ``messages.eml_receipt_seq`` links and receipt what went."""
    from . import cli, errors, receipts, safety

    safety.require_human("db repair-dangling --evidence", "CLEAR EVIDENCE LINK")
    conn = connect()
    try:
        rows = [item for item in dangling_references(conn)
                if (item["table"], item["column"]) == _EVIDENCE_LINK]
        cleared = []
        seq = None
        if rows:
            backup(conn, label="pre-clear-evidence-link")
            with transaction(conn):
                for item in rows:
                    old = conn.execute("SELECT eml_receipt_seq FROM messages WHERE rowid = ?",
                                       (item["id"],)).fetchone()
                    conn.execute("UPDATE messages SET eml_receipt_seq = NULL WHERE rowid = ?",
                                 (item["id"],))
                    cleared.append({"message_id": item["id"],
                                    "missing_receipt_seq": None if old is None else old[0]})
                seq = receipts.store(
                    conn, "human_decision", None,
                    {"decision": "db_clear_evidence_link", "cleared": cleared})
        left = len(dangling_references(conn))
    finally:
        conn.close()

    data = {"cleared": cleared, "receipt_seq": seq, "dangling_left": left}
    if not cli._wants_json(args):
        for item in cleared:
            print(f"cleared messages id {item['message_id']}: eml_receipt_seq "
                  f"{item['missing_receipt_seq']} (receipt {seq})")
        if not cleared:
            print("no dangling evidence link found")
        print(f"dangling references left: {left}")
    return data, (errors.OK if not left else errors.SAFETY_REFUSAL)


def _collision_reason(conn: sqlite3.Connection, item: dict, exc: Exception) -> str:
    """Explain why clearing a task's reference failed; name both tasks on a collision."""
    if "UNIQUE" not in str(exc) and "one_open_task" not in str(exc):
        return f"{item['column']} cannot be cleared ({exc})"
    me = conn.execute("SELECT kind, case_id, broker_id, task_key FROM human_tasks "
                      "WHERE id = ?", (item["id"],)).fetchone()
    other = None
    if me is not None:
        # The task ends with the reference cleared: find the open task it would equal.
        case_id = None if item["column"] == "case_id" else me["case_id"]
        broker_id = None if item["column"] == "broker_id" else me["broker_id"]
        found = conn.execute(
            "SELECT id FROM human_tasks WHERE status = 'open' AND id != ? AND kind = ? "
            "AND IFNULL(case_id,-1) = IFNULL(?,-1) AND IFNULL(broker_id,'') = IFNULL(?,'') "
            "AND task_key = ?", (item["id"], me["kind"], case_id, broker_id, me["task_key"])
        ).fetchone()
        other = found["id"] if found is not None else None
    if other is None:
        return f"clearing {item['column']} would duplicate another open task"
    return (f"open tasks {item['id']} and {other} would become identical (same kind and key) "
            f"once {item['column']} is cleared; close one of them first "
            f"(for example 'tasks dismiss {other}' if it is the duplicate), then run "
            "db repair-dangling again")


def register(subparsers) -> None:
    """Register ``db check`` (PLAN.md WP02) and ``db repair-dangling``."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "db", help="database commands", parents=[common]
    )
    subparsers_db = parser.add_subparsers(dest="db_command", metavar="SUBCOMMAND")

    check = subparsers_db.add_parser(
        "check", help="check database integrity and schema version", parents=[common]
    )
    check.set_defaults(func=cmd_check, command="db check")

    repair = subparsers_db.add_parser(
        "repair-dangling",
        help="clear references to rows that do not exist (human only)",
        parents=[common],
    )
    repair.add_argument(
        "--evidence", action="store_true",
        help="clear dangling evidence links instead (type CLEAR EVIDENCE LINK)")
    repair.set_defaults(func=cmd_repair_dangling, command="db repair-dangling")


__all__ = [
    "backup",
    "connect",
    "default_path",
    "integrity_ok",
    "meta_get",
    "meta_set",
    "migrate",
    "register",
    "split_statements",
    "transaction",
]
