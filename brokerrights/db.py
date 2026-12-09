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
            raise SafetyRefusal(f"migration {number:04d} failed: {exc}") from exc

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
    return data, (errors.OK if ok else errors.SAFETY_REFUSAL)


def register(subparsers) -> None:
    """Register ``db check`` (PLAN.md WP02)."""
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
