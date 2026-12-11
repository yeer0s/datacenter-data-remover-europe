"""Small shared helpers: time, hashes, redaction, file writes and the run lock."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from . import paths
from .errors import NotReady

logger = logging.getLogger(__name__)

# Characters used by ``new_ref``: RFC 4648 base32 without the digits 0, 1, 8, 9.
_REF_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_REF_LENGTH = 8

# An RFC-5322-ish address, enough to mask every address in logs and errors.
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)

_SECRET_ENV = ("BR_SMTP_PASSWORD", "BR_IMAP_PASSWORD", "BR_HIBP_API_KEY")

TEST_HOME_NAME = "TEST_HOME"

# A lock older than this is considered stale even when its pid still answers.
_LOCK_MAX_AGE = _dt.timedelta(hours=6)


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def test_mode() -> bool:
    """True only with ``BR_TEST_MODE=1`` *and* a ``$BR_HOME/TEST_HOME`` marker.

    ``BR_TEST_MODE`` alone does nothing.  No code under ``brokerrights/``
    creates the marker; only ``tests/helpers.py: enable_test_mode`` does
    (PLAN.md section 6.0 rule 3, E3).
    """
    if os.environ.get("BR_TEST_MODE") != "1":
        return False
    try:
        return (paths.home() / TEST_HOME_NAME).is_file()
    except OSError:
        return False


def _test_day() -> _dt.date | None:
    """Return the ``BR_TODAY`` date when the test clock is active, else None."""
    if not test_mode():
        return None
    raw = os.environ.get("BR_TODAY", "").strip()
    if not raw:
        return None
    try:
        return _dt.date.fromisoformat(raw)
    except ValueError:
        return None


def now_local() -> _dt.datetime:
    """Current local time, or 12:00 local on the ``BR_TODAY`` date in test mode."""
    day = _test_day()
    if day is not None:
        return _dt.datetime.combine(day, _dt.time(12, 0))
    return _dt.datetime.now()


def today_local() -> _dt.date:
    """Current local date, or the ``BR_TODAY`` date in test mode."""
    day = _test_day()
    if day is not None:
        return day
    return _dt.date.today()


def add_months(day: _dt.date, months: int) -> _dt.date:
    """*day* moved forward by whole calendar months, clamped to the month's end."""
    index = day.year * 12 + (day.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    last = (_dt.date(year + (month == 12), month % 12 + 1, 1) - _dt.timedelta(days=1)).day
    return _dt.date(year, month, min(day.day, last))


def utcnow_iso() -> str:
    """Current UTC time as ISO-8601 with a ``Z`` suffix (PLAN.md section 5)."""
    return (
        now_local()
        .astimezone(_dt.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def pace(seconds: float) -> None:
    """Sleep, except in test mode where tests must not wait (N27)."""
    if test_mode():
        return
    time.sleep(seconds)


# ---------------------------------------------------------------------------
# Hashes, canonical JSON and references
# ---------------------------------------------------------------------------


def sha256_hex(b: bytes) -> str:
    """Return the lowercase hex SHA-256 of *b*."""
    return hashlib.sha256(b).hexdigest()


def canonical_json(obj) -> str:
    """Deterministic compact JSON used for hashing and the hash chain."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def new_ref() -> str:
    """Return a fresh ``BR-XXXXXXXX`` reference."""
    return "BR-" + "".join(secrets.choice(_REF_ALPHABET) for _ in range(_REF_LENGTH))


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def _redact_env_secrets(text: str) -> str:
    for name in _SECRET_ENV:
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "***")
    return text


def redact_secrets(text: str) -> str:
    """Mask the three secret environment values, leaving addresses intact."""
    return _redact_env_secrets(text)


def redact(text: str) -> str:
    """Mask secret values and every email address (PLAN.md section 6.0 rule 9)."""
    text = _redact_env_secrets(text)
    return _EMAIL_RE.sub("<email>", text)


# ---------------------------------------------------------------------------
# Private file writes
# ---------------------------------------------------------------------------


def atomic_write(path, data: bytes) -> None:
    """Write *data* to *path* through a 0600 temp file and ``os.replace``."""
    target = Path(path)
    paths.assert_writable(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp-{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Process ids and the run lock
# ---------------------------------------------------------------------------


def _pid_alive_windows(pid: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # pragma: no cover - only on unusual Windows builds
        return True

    process_query_limited_information = 0x1000
    still_active = 259

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(
        process_query_limited_information, False, int(pid)
    )
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            # Unable to read the exit code: do not declare a live process dead.
            return True
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Return True when *pid* names a running process."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock(lock: Path) -> tuple[int | None, str]:
    try:
        lines = lock.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, ""
    pid = None
    if lines and lines[0].strip().isdigit():
        pid = int(lines[0].strip())
    stamp = lines[1].strip() if len(lines) > 1 else ""
    return pid, stamp


def _lock_age(lock: Path, stamp: str) -> _dt.timedelta | None:
    if stamp:
        try:
            when = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=_dt.timezone.utc)
            now = now_local().astimezone(_dt.timezone.utc)
            return now - when
    try:
        when = _dt.datetime.fromtimestamp(lock.stat().st_mtime, tz=_dt.timezone.utc)
    except OSError:
        return None
    now = now_local().astimezone(_dt.timezone.utc)
    return now - when


def _lock_is_stale(lock: Path) -> bool:
    pid, stamp = _read_lock(lock)
    if pid is not None and not pid_alive(pid):
        return True
    age = _lock_age(lock, stamp)
    if age is not None and age > _LOCK_MAX_AGE:
        return True
    # A lock whose pid cannot be parsed is stale only when it is old.
    return pid is None and (age is None or age > _LOCK_MAX_AGE)


def _lock_payload() -> bytes:
    return f"{os.getpid()}\n{utcnow_iso()}\n".encode("utf-8")


def acquire_run_lock() -> None:
    """Take ``$BR_HOME/run.lock`` or raise ``NotReady`` (D22, B6)."""
    root = paths.home()
    root.mkdir(parents=True, exist_ok=True)
    lock = root / paths.LOCK_NAME
    payload = _lock_payload()
    for _attempt in range(2):
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if _lock_is_stale(lock):
                try:
                    lock.unlink()
                except FileNotFoundError:
                    pass
                logger.warning("stale lock removed")
                continue
            raise NotReady("another run is active")
        try:
            os.write(fd, payload)
        except BaseException:
            os.close(fd)
            try:
                lock.unlink()
            except OSError:
                pass
            raise
        os.close(fd)
        return
    raise NotReady("another run is active")


def release_run_lock() -> None:
    """Remove the lock only when it holds our own pid."""
    lock = paths.home() / paths.LOCK_NAME
    pid, _stamp = _read_lock(lock)
    if pid == os.getpid():
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def lock_held_by_me() -> bool:
    """Return True when the lock exists and holds our pid."""
    lock = paths.home() / paths.LOCK_NAME
    pid, _stamp = _read_lock(lock)
    return pid == os.getpid()
