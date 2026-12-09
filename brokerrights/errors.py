"""Exit-code contract and the exception hierarchy used by the CLI.

Every command returns one of the codes below. When several apply in a single
run the precedence is: 40 > 20 > 30 > 50 > 10 > 0 (see PLAN.md, WP01).
"""

from __future__ import annotations

# Exit codes ---------------------------------------------------------------
OK = 0
UNEXPECTED = 1
USAGE = 2
HUMAN_WAITING = 10
PAUSED = 20
NOT_READY = 30
SAFETY_REFUSAL = 40
PARTIAL = 50


class BrError(Exception):
    """Base class for errors that map to a defined exit code."""

    def __init__(self, msg: str, exit_code: int = UNEXPECTED) -> None:
        super().__init__(msg)
        self.msg = msg
        self.exit_code = exit_code


class NotReady(BrError):
    """The tool cannot do this yet (no init, no consent, no lock, ...)."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, NOT_READY)


class SafetyRefusal(BrError):
    """A safety rule, ceiling or integrity check refused the action."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, SAFETY_REFUSAL)


class Paused(BrError):
    """The kill switch is active; nothing external was done."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, PAUSED)


class HumanGateRefused(BrError):
    """A human-only action was attempted without a human at a TTY."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, NOT_READY)


class UsageError(BrError):
    """Bad arguments or bad configuration values."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, USAGE)
