"""Read-only safety rules, code ceilings, the kill switch and the human gate.

``safety.toml`` is written exactly once, by :func:`write_default_safety`; no
other code path opens it for writing (D21, PLAN.md WP01 test 3).  Every value a
human may lower has a ceiling here, and a value above its ceiling is an error,
never silently clamped.  The human gate (:func:`require_human`) is the only
place that asks for a typed phrase; modules call it as
``safety.require_human(...)`` so tests can patch the module attribute
(PLAN.md section 6.0 rule 11).
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

from . import paths, util
from .errors import HumanGateRefused, SafetyRefusal

DEFAULTS_PATH = Path(__file__).resolve().parent / "defaults" / "safety.toml"

# Ceilings and one floor.  A safety value may be lower (or, for the pacing
# floor, higher) than these, never the other way round.
HARD_LIMITS = {
    "max_new_requests_per_day": 50,
    "max_messages_per_day": 100,
    "min_seconds_between_messages": 5,
    "max_messages_per_broker_per_week": 3,
    "max_identifiers_per_letter": 4,
    "stop_after_auth_failures": 3,
    "pause_if_bounce_rate_over": 0.3,
}

_INT_KEYS = (
    "max_new_requests_per_day",
    "max_messages_per_day",
    "min_seconds_between_messages",
    "max_messages_per_broker_per_week",
    "max_identifiers_per_letter",
    "stop_after_auth_failures",
)

_BOOL_KEYS = (
    "allow_attachments",
    "allow_identity_documents",
    "auto_click_links",
)

_RATE_KEY = "pause_if_bounce_rate_over"

_ALL_KEYS = _INT_KEYS + (_RATE_KEY,) + _BOOL_KEYS


def load_safety(path=None) -> dict:
    """Load and fully validate ``safety.toml`` (PLAN.md WP01).

    *path* defaults to ``$BR_HOME/safety.toml``.  Every key must be present and
    correctly typed, no key may be unknown, and every value must respect
    :data:`HARD_LIMITS`.  The three dangerous switches must all be false.  Any
    problem raises :class:`SafetyRefusal` naming the offending key.
    """
    if path is None:
        file_path = paths.home().joinpath(paths.SAFETY_NAME)
    else:
        file_path = Path(path)

    try:
        with open(file_path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise SafetyRefusal(f"safety.toml does not exist: {file_path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise SafetyRefusal(f"safety.toml is not valid TOML: {exc}") from None
    except OSError as exc:
        raise SafetyRefusal(f"safety.toml cannot be read: {exc}") from None

    if not isinstance(data, dict):
        raise SafetyRefusal("safety.toml must be a table")

    for key in data:
        if key not in _ALL_KEYS:
            raise SafetyRefusal(f"safety.toml: unknown key {key}")

    for key in _INT_KEYS:
        if key not in data:
            raise SafetyRefusal(f"safety.toml: missing key {key}")
        value = data[key]
        if not isinstance(value, int) or isinstance(value, bool):
            raise SafetyRefusal(f"safety.toml: key {key} must be an integer")
        limit = HARD_LIMITS[key]
        if key == "min_seconds_between_messages":
            if value < limit:
                raise SafetyRefusal(
                    f"safety.toml: key {key} must be at least {limit}"
                )
        elif value > limit:
            raise SafetyRefusal(f"safety.toml: key {key} must be at most {limit}")

    if _RATE_KEY not in data:
        raise SafetyRefusal(f"safety.toml: missing key {_RATE_KEY}")
    rate = data[_RATE_KEY]
    if isinstance(rate, bool) or not isinstance(rate, (int, float)):
        raise SafetyRefusal(f"safety.toml: key {_RATE_KEY} must be a number")
    if rate < 0 or rate > HARD_LIMITS[_RATE_KEY]:
        raise SafetyRefusal(
            f"safety.toml: key {_RATE_KEY} must be between 0 and "
            f"{HARD_LIMITS[_RATE_KEY]}"
        )

    for key in _BOOL_KEYS:
        if key not in data:
            raise SafetyRefusal(f"safety.toml: missing key {key}")
        value = data[key]
        if not isinstance(value, bool):
            raise SafetyRefusal(f"safety.toml: key {key} must be true or false")
        if value:
            raise SafetyRefusal(f"safety.toml: key {key} must be false")

    return data


def safety_sha256(path=None) -> str:
    """Return the SHA-256 of the raw ``safety.toml`` bytes (PLAN.md WP01)."""
    if path is None:
        file_path = paths.home().joinpath(paths.SAFETY_NAME)
    else:
        file_path = Path(path)
    try:
        return util.sha256_hex(file_path.read_bytes())
    except FileNotFoundError:
        raise SafetyRefusal(f"safety.toml does not exist: {file_path}") from None
    except OSError as exc:
        raise SafetyRefusal(f"safety.toml cannot be read: {exc}") from None


def write_default_safety(path=None) -> Path:
    """Write the shipped ``safety.toml`` once and return its path.

    This is the only function in the code base that opens ``safety.toml`` for
    writing.  It refuses when the file already exists, so ``init`` never
    overwrites a human's edited rules (D21, PLAN.md WP01).
    """
    if path is None:
        target = paths.home().joinpath(paths.SAFETY_NAME)
    else:
        target = Path(path)
    if target.exists():
        raise SafetyRefusal(f"safety.toml already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = DEFAULTS_PATH.read_bytes()
    with open(target, "wb") as handle:
        handle.write(data)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def kill_active() -> bool:
    """True when the ``KILL`` file is present (PLAN.md WP01)."""
    try:
        os.stat(paths.home().joinpath(paths.KILL_NAME))
    except FileNotFoundError:
        return False
    except OSError:
        return True  # cannot check the stop switch: treat it as active
    return True


PERSON_ONLY_MESSAGE = (
    "this command is for the person only; do not retry; "
    "ask the person to run it in their own terminal"
)


def _windows_console(stream) -> bool:
    """True when the stream's handle is a real console (``GetConsoleMode`` succeeds).

    ``isatty()`` is also True for the NUL device on Windows, so it is not enough.
    """
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle),
                                                          ctypes.byref(mode)))
    except (AttributeError, ImportError, OSError, ValueError):
        return False


def _is_terminal(stream) -> bool:
    try:
        if not stream.isatty():
            return False
    except (AttributeError, OSError, ValueError):
        return False
    if os.name == "nt":
        try:
            stream.fileno()
        except (AttributeError, OSError, ValueError):
            return True  # a fake stream with no handle: isatty() is all there is
        return _windows_console(stream)
    return True


def _has_fileno(stream) -> bool:
    try:
        stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    return True


def person_possible(stdin=None, stdout=None) -> bool:
    """True only when ``BR_AGENT`` is unset and stdin and stdout are terminals."""
    if os.environ.get("BR_AGENT"):
        return False
    return _is_terminal(sys.stdin if stdin is None else stdin) and _is_terminal(
        sys.stdout if stdout is None else stdout
    )


def refuse_unless_person_possible(action: str, *, stdin=None, stdout=None) -> None:
    """Raise :class:`HumanGateRefused` before anything is printed; never prompts."""
    if not person_possible(stdin, stdout):
        raise HumanGateRefused(PERSON_ONLY_MESSAGE)


def require_human(action: str, phrase: str, *, stdin=None, stdout=None) -> None:
    """Ask a human at a TTY to type *phrase* exactly, or raise.

    The gate refuses when ``BR_AGENT`` is set, when stdin is not a TTY, or when
    the typed phrase differs in any way (including case).  *stdin* and *stdout*
    exist for tests (a fake object whose ``isatty()`` returns True).  This stops
    mistakes and injected text, not a hostile same-user process (PLAN.md
    section 2.4).
    """
    if os.environ.get("BR_AGENT"):
        raise HumanGateRefused(PERSON_ONLY_MESSAGE)

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    # ``_is_terminal`` also rejects the Windows NUL device, which reports ``isatty()`` true.
    if not _is_terminal(in_stream):
        raise HumanGateRefused(PERSON_ONLY_MESSAGE)
    # The real stdout piped away: no person reads the prompt, so refuse before printing it.
    # (An in-memory capture has no file descriptor; only a real pipe or file counts.)
    if stdout is None and _has_fileno(sys.stdout) and not _is_terminal(sys.stdout):
        raise HumanGateRefused(PERSON_ONLY_MESSAGE)

    print(f'Type "{phrase}" to confirm {action}: ', end="", file=out_stream, flush=True)
    answer = in_stream.readline()
    if not isinstance(answer, str):
        answer = ""
    if answer.endswith("\n"):
        answer = answer[:-1]
    if answer.endswith("\r"):
        answer = answer[:-1]

    if answer != phrase:
        raise HumanGateRefused("confirmation phrase did not match")
