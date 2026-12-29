"""Shared helpers for the test suite (extended by later work packages)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

# Environment variables that must not leak from the developer's shell into a
# test (PLAN.md section 6.0 rule 3).
_ENV_KEYS = (
    "BR_HOME",
    "BR_AGENT",
    "BR_SMTP_PASSWORD",
    "BR_IMAP_PASSWORD",
    "BR_HIBP_API_KEY",
    "BR_TEST_MODE",
    "BR_TODAY",
)


@contextlib.contextmanager
def clean_env(**updates: str):
    """Clear Brokerrights environment variables, apply *updates*, restore after."""
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    try:
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(updates)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def enable_test_mode(home) -> None:
    """Create the ``$BR_HOME/TEST_HOME`` marker and set ``BR_TEST_MODE=1``.

    This is the only place that creates the marker (PLAN.md section 6.0 rule 3,
    E3); ``init`` and every module under ``brokerrights/`` leave it alone.
    """
    root = Path(home)
    root.mkdir(parents=True, exist_ok=True)
    (root / "TEST_HOME").write_bytes(b"")
    os.environ["BR_TEST_MODE"] = "1"


@contextlib.contextmanager
def human_gate_passes():
    """Patch ``safety.require_human`` so a human-only action runs in a test.

    Modules call the gate as ``safety.require_human(...)`` (PLAN.md section 6.0
    rule 11), so replacing the module attribute is enough.  Tests for refusals
    do not use this helper: they run under ``BR_AGENT=1`` instead.
    """
    from brokerrights import safety

    original = safety.require_human
    safety.require_human = lambda *args, **kwargs: None
    try:
        yield
    finally:
        safety.require_human = original


@contextlib.contextmanager
def person_at_terminal():
    """Make ``safety.person_possible`` true, as when a person sits at a terminal."""
    from brokerrights import safety

    original = safety.person_possible
    safety.person_possible = lambda *args, **kwargs: not os.environ.get("BR_AGENT")
    try:
        yield
    finally:
        safety.person_possible = original


def confirm_dates(conn, today=None, dates=None) -> list:
    """R44: stand in for the person on every open ``confirm_date`` task: ``tasks.done`` (the function behind the
    human-only command; the gate itself is tested in test_wp28_confirm_date) with ``confirmed``, or ``corrected`` with
    the date *dates* names for the task's request ref.  Returns the effects, oldest task first."""
    import datetime as _dt

    from brokerrights import tasks

    effects = []
    for row in conn.execute("SELECT id, task_key FROM human_tasks WHERE kind = 'confirm_date' AND status = 'open' "
                            "ORDER BY id").fetchall():
        wanted = (dates or {}).get(str(row["task_key"]))
        if wanted is None:
            data = tasks.done(conn, int(row["id"]), outcome="confirmed", today=today)
        else:
            data = tasks.done(conn, int(row["id"]), outcome="corrected", date=_dt.date.fromisoformat(wanted),
                              today=today)
        effects.append(data["effect"])
    return effects


@contextlib.contextmanager
def person_confirms_shown_dates():
    """R44: for the tests of the date arithmetic written before the owner's ruling (R42 to R43d).  They replay pauses
    and forms and expect the letter the date calls for; under the ruling a person confirms that date first.  Each
    ``followup.step`` runs as before; when it opened a ``confirm_date`` task, the shown date is confirmed
    (``confirm_dates``) and the step runs once more on the same day, so the test reads what the run after the person's
    confirmation does.  A step that opened no such task is exactly the old step.  The confirmation of a WRONG date is
    the person's choice here; the tests of the gate are in test_wp28_confirm_date."""
    from brokerrights import followup

    original = followup.step

    def step(ctx):
        data = original(ctx)
        if confirm_dates(ctx.conn):
            data = original(ctx)
        return data

    followup.step = step
    try:
        yield
    finally:
        followup.step = original


#: The test password: a value that cannot occur by chance in receipt meta or
#: logs, so the secret guards of WP03 and section 6.0 rule 9 stay strict (E8).
TEST_SMTP_PASSWORD = "test-pw-5f2c9a71e3"


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _render_toml(cfg: dict) -> str:
    lines: list[str] = []
    for section in ("mail", "routine", "scope"):
        lines.append(f"[{section}]")
        for key, value in cfg.get(section, {}).items():
            lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    return "\n".join(lines)


def make_send_ready(conn, home, port, *, lock=True):
    """Prepare a home that can send for real against a fake local SMTP server.

    Writes a test ``config.toml`` (``smtp_security = "plain-localhost"``,
    ``smtp_host = "127.0.0.1"``, the fake server's *port*), enables test mode
    (``$BR_HOME/TEST_HOME`` + ``BR_TEST_MODE=1``), sets
    ``BR_SMTP_PASSWORD=test-pw-5f2c9a71e3``, records a consent for every
    subject with the current safety and config hashes, and approves a sample
    review for ``en`` and ``pt`` at the current ``templates_sha256()``.

    With ``lock=True`` it takes the run lock; the returned cleanup function
    releases it (PLAN.md WP08, Files).  Tests that call ``send_drafted``
    directly use ``lock=True``; a test that runs ``auto`` uses ``lock=False``.
    """
    import tomllib

    from brokerrights import config, drafting, paths, safety, util

    root = Path(home)
    root.mkdir(parents=True, exist_ok=True)
    for name in paths.SUBFOLDERS:
        (root / name).mkdir(parents=True, exist_ok=True)

    enable_test_mode(root)

    current_path = root / paths.CONFIG_NAME
    try:
        with open(current_path, "rb") as handle:
            current = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        current = tomllib.loads(
            config.DEFAULTS_PATH.read_text(encoding="utf-8")
        )

    mail = dict(current.get("mail", {}))
    mail.update(
        {
            "from_address": "person@example.org",
            "smtp_host": "127.0.0.1",
            "smtp_port": int(port),
            "smtp_security": "plain-localhost",
            "smtp_user": "person@example.org",
        }
    )
    merged = {
        "mail": mail,
        "routine": dict(current.get("routine", {})),
        "scope": dict(current.get("scope", {})),
    }
    current_path.write_bytes(_render_toml(merged).encode("utf-8"))

    os.environ["BR_SMTP_PASSWORD"] = TEST_SMTP_PASSWORD

    cfg = config.load_config()
    safety_sha = safety.safety_sha256()
    config_sha = config.consent_sha256(cfg)
    summary_json = util.canonical_json({"test_home": True})
    summary_sha = util.sha256_hex(summary_json.encode("utf-8"))
    granted_at = util.utcnow_iso()
    for row in conn.execute("SELECT id FROM subjects ORDER BY id").fetchall():
        conn.execute(
            "INSERT INTO consents (subject_id, granted_at, safety_sha256, "
            "config_sha256, summary_json, summary_sha256, third_parties_json) "
            "VALUES (?, ?, ?, ?, ?, ?, '[]')",
            (
                row["id"],
                granted_at,
                safety_sha,
                config_sha,
                summary_json,
                summary_sha,
            ),
        )

    templates_sha = drafting.templates_sha256()
    exists = conn.execute(
        "SELECT 1 FROM sample_reviews WHERE templates_sha256 = ?",
        (templates_sha,),
    ).fetchone()
    if exists is None:
        conn.execute(
            "INSERT INTO sample_reviews (approved_at, templates_sha256, "
            "approved_langs_json, samples_json) VALUES (?, ?, ?, '[]')",
            (
                util.utcnow_iso(),
                templates_sha,
                util.canonical_json(["en", "pt"]),
            ),
        )

    if lock:
        util.acquire_run_lock()

        def cleanup() -> None:
            util.release_run_lock()

    else:

        def cleanup() -> None:
            return None

    return cleanup


# --- WP10: inbound mail fixtures and the fake IMAP client -------------------

#: The id every reply fixture carries until a test links it to a real request.
FIXTURE_PLACEHOLDER_ID = "<BR-AAAAAAAA-01.placeholder@example.org>"


def link_fixture(raw: bytes, message_id: str, ref: str) -> bytes:
    """Point a reply fixture at a real request (PLAN.md WP10).

    Rewrites ``In-Reply-To`` and ``References`` to *message_id*, the
    ``[BR-XXXXXXXX]`` ref in ``Subject`` (also in a quoted ``Subject``) to
    ``[ref]``, and every occurrence of the fixture's placeholder Message-ID,
    which is the quoted ``Message-ID`` of a DSN fixture and the own
    ``Message-ID`` of ``self_copy.eml``.  A DSN whose quoted id is not the
    placeholder (``bounce_dsn_forged.eml``) keeps it.  Headers that are absent
    are not added.
    """
    import re

    mid = message_id.encode("ascii")
    out = raw.replace(FIXTURE_PLACEHOLDER_ID.encode("ascii"), mid)
    out = re.sub(
        rb"(?im)^(In-Reply-To|References):[^\r\n]*",
        lambda m: m.group(1) + b": " + mid,
        out,
    )
    return re.sub(
        rb"(?im)^(Subject:[^\r\n]*?)\[BR-[A-Z2-7]{8}\]",
        lambda m: m.group(1) + b"[" + ref.encode("ascii") + b"]",
        out,
    )


class FakeIMAP:
    """In-memory stand-in for ``imaplib.IMAP4_SSL`` (PLAN.md WP10).

    One object is both the factory and the client: ``fake(host, port,
    ssl_context=...)`` records the connection and returns ``fake``.  Every
    command is appended to ``calls`` as a tuple (``("login", user)``,
    ``("select", folder, readonly)``, ``("uid", "SEARCH", ...)``,
    ``("uid", "FETCH", uid, spec)``, ``("logout",)``, and ``store``,
    ``expunge``, ``copy``, ``append`` or ``close`` if code ever calls them);
    the password is never recorded.  ``violations()`` lists the calls outside
    the read-only set.

    *messages* are raw bytes (UIDs count up from *first_uid*) or ``(uid,
    raw)`` pairs, served as the folder ``INBOX``; *folders* adds more.
    """

    def __init__(self, messages=(), *, uidvalidity=1, first_uid=1,
                 folders=None, login_ok=True):
        self.uidvalidity = uidvalidity
        self.login_ok = login_ok
        self.calls: list[tuple] = []
        self.connections: list[tuple] = []
        self.folders: dict[str, list[tuple[int, bytes]]] = {}
        self._next_uid: dict[str, int] = {}
        self.selected: str | None = None
        self.untagged_responses: dict[str, list] = {}
        self._load("INBOX", messages, first_uid)
        for name, items in (folders or {}).items():
            self._load(name, items, first_uid)

    def _load(self, folder, items, first_uid):
        rows = self.folders.setdefault(folder, [])
        self._next_uid.setdefault(folder, first_uid)
        for item in items:
            if isinstance(item, tuple):
                uid, raw = item
                self._next_uid[folder] = max(self._next_uid[folder], uid + 1)
            else:
                uid, raw = self._next_uid[folder], item
                self._next_uid[folder] += 1
            rows.append((uid, raw))

    def add(self, raw: bytes, folder: str = "INBOX") -> int:
        """Deliver one more message and return its UID."""
        self._load(folder, [raw], 1)
        return self.folders[folder][-1][0]

    # -- factory -----------------------------------------------------------
    def __call__(self, host, port=None, *args, **kwargs):
        self.connections.append((host, port, kwargs))
        return self

    # -- imaplib surface ---------------------------------------------------
    def login(self, user, password):
        import imaplib

        self.calls.append(("login", user))
        if not self.login_ok:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        return "OK", [b"LOGIN completed"]

    def select(self, mailbox="INBOX", readonly=False):
        self.calls.append(("select", mailbox, readonly))
        if mailbox not in self.folders:
            return "NO", [b"no such mailbox"]
        self.selected = mailbox
        self.untagged_responses["UIDVALIDITY"] = [str(self.uidvalidity).encode()]
        return "OK", [str(len(self.folders[mailbox])).encode()]

    def response(self, code):
        return code, self.untagged_responses.pop(code, [None])

    def uid(self, command, *args):
        name = command.upper()
        self.calls.append(("uid", name) + args)
        rows = self.folders.get(self.selected or "", [])
        if name == "SEARCH":
            return "OK", [b" ".join(str(uid).encode() for uid, _ in rows)]
        if name == "FETCH":
            want = int(args[0])
            for uid, raw in rows:
                if uid == want:
                    head = f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode()
                    return "OK", [(head, raw), b")"]
            return "OK", [None]
        return "OK", [None]

    def store(self, *args):
        self.calls.append(("store",) + args)
        return "OK", [None]

    def expunge(self):
        self.calls.append(("expunge",))
        return "OK", [None]

    def copy(self, *args):
        self.calls.append(("copy",) + args)
        return "OK", [None]

    def append(self, *args):
        self.calls.append(("append",) + args)
        return "OK", [None]

    def close(self):
        self.calls.append(("close",))
        return "OK", [None]

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", [b"logging out"]

    # -- assertions --------------------------------------------------------
    def violations(self) -> list[tuple]:
        """Calls outside login, select(readonly), uid SEARCH, uid FETCH BODY.PEEK, logout."""
        bad = []
        for call in self.calls:
            kind = call[0]
            if kind in ("login", "logout"):
                continue
            if kind == "select" and call[2] is True:
                continue
            if kind == "uid" and call[1] == "SEARCH":
                continue
            if (kind == "uid" and call[1] == "FETCH"
                    and "BODY.PEEK[" in str(call[3]).upper()):
                continue
            bad.append(call)
        return bad


class FakeHTTP:
    """A ``http.server`` on ``127.0.0.1`` serving canned replies (PLAN.md WP16).

    *routes* maps a request path (no query string) to a JSON-able object, to
    ``bytes``, to ``(status, body, headers)``, or to a callable that takes the
    query string and returns one of those.  Every request is appended to
    ``requests`` as ``(path, query, headers_dict)``.  Use as a context manager;
    ``url(path)`` gives the full ``http://127.0.0.1:<port>`` URL.
    """

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.requests: list[tuple] = []
        self.port = 0
        self._server = None
        self._thread = None

    def start(self):
        import http.server
        import json
        import socketserver
        import threading
        import urllib.parse

        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                fake.requests.append(
                    (parts.path, parts.query, dict(self.headers.items())))
                route = fake.routes.get(parts.path)
                if callable(route):
                    route = route(parts.query)
                if route is None:
                    status, body, extra = 404, b"{}", {}
                elif isinstance(route, tuple):
                    status, body, extra = route
                else:
                    status, body, extra = 200, route, {}
                if not isinstance(body, bytes):
                    body = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            def server_bind(self):
                # R41: HTTPServer.server_bind asks socket.getfqdn for this computer's name; bind without it
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5)
            self._server = None

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


# FIX117: a hang must fail with a name.  The v0.3.1 macOS jobs sat for about six hours in "Unit tests" with no test
# named in the log.  Worker pools use one start method on every system, wait on a future only with a time limit, print
# every thread's stack when a limit passes (faulthandler), and are shut down with their workers killed.
POOL_LIMIT = 1200  # seconds a small pool test may wait; the two-worker runs of the harness take about 2 minutes


def pool_context():
    """The same start method on Linux, macOS and Windows (macOS and Windows spawn by default, Linux forks)."""
    import multiprocessing
    return multiprocessing.get_context("spawn")


def watch_worker(limit):
    """Pool initializer: print this worker's stacks once *limit* seconds after it started, and go on running."""
    import faulthandler
    faulthandler.dump_traceback_later(limit, repeat=False, exit=False)


def watchdog_start(limit):
    """Print every thread's stack of this process once, *limit* seconds from now (it does not stop the process)."""
    import faulthandler
    faulthandler.dump_traceback_later(limit, repeat=False, exit=False)


def watchdog_stop():
    import faulthandler
    faulthandler.cancel_dump_traceback_later()


class PoolTimeout(AssertionError):
    """A pool job did not finish in time; the message names the job, so the failure is a test failure with a name."""


def result_within(future, limit, name):
    """``future.result()`` with a time limit: on a timeout raise ``PoolTimeout`` naming *name* and the limit."""
    import concurrent.futures
    try:
        return future.result(timeout=max(limit, 0))
    except concurrent.futures.TimeoutError:
        raise PoolTimeout(f"{name}: no result after the {limit:.0f} s limit (worker stuck or dead; "
                          f"faulthandler printed the stacks to stderr)") from None


SHUTDOWN_LIMIT = 5.0  # seconds to wait for the workers to end after terminate, and again after kill
_SHUTDOWN_POLL = 0.05  # seconds between two is_alive() reads while waiting


def _wait_until_dead(processes, limit):
    """Wait until ``is_alive()`` is False for every process or *limit* seconds have passed; return those still alive.

    R41: ``join`` can return before ``is_alive()`` turns False.  When the pool's manager thread and this thread wait
    on the same worker, the one that loses gets ECHILD from ``os.waitpid``; ``multiprocessing``'s fork-based
    ``Popen.poll`` turns that into ``None``, so ``join`` returns at once and ``is_alive()`` reads True until the
    winner has stored the exit code.  So ``is_alive()`` itself is read again until the deadline; never longer.
    """
    import time
    deadline = time.monotonic() + limit
    for process in processes:
        process.join(timeout=max(0.0, deadline - time.monotonic()))
    left = [process for process in processes if process.is_alive()]
    while left and time.monotonic() < deadline:
        time.sleep(_SHUTDOWN_POLL)
        left = [process for process in left if process.is_alive()]
    return left


class PoolSurvivor(AssertionError):
    """R42: a pool worker still reads alive after terminate, kill and both deadlines.  An ``AssertionError``, so the
    test (or the module teardown) that shut the pool down fails on it, with the survivors named."""


def shutdown_pool(pool):
    """Cancel pending jobs, do not wait for them, and end the workers that still run (a stuck worker is an orphan
    otherwise): terminate, wait until each reads not alive or a deadline passes, then kill what is left and wait
    again with a deadline.  R42: a worker that survives even that raises ``PoolSurvivor`` naming it, wherever the
    helper is used (before R42 the survivors were dropped, and the model suite's teardown never looked).  Every
    wait has its deadline, so this never hangs."""
    workers = list((getattr(pool, "_processes", None) or {}).values())
    pool.shutdown(wait=False, cancel_futures=True)
    for process in workers:
        if process.is_alive():
            process.terminate()
    left = _wait_until_dead(workers, SHUTDOWN_LIMIT)
    for process in left:
        process.kill()
    survivors = _wait_until_dead(left, SHUTDOWN_LIMIT)
    if survivors:
        names = ", ".join(str(getattr(process, "pid", None) or process) for process in survivors)
        raise PoolSurvivor(f"{len(survivors)} of {len(workers)} pool worker(s) still alive after terminate, kill and "
                           f"two {SHUTDOWN_LIMIT:.0f} s deadlines: {names}")


def sleeper(seconds):
    """A pool job that does not finish in time (used to prove that the limit fires)."""
    import time
    time.sleep(seconds)
    return seconds


