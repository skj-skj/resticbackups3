"""The error types, and the exit codes every command returns (restic's convention)."""

from __future__ import annotations

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2  # argparse's
EXIT_LOCKED = 75  # EX_TEMPFAIL: another run of this profile holds the lock
EXIT_CANCELLED = 130  # Ctrl+C, or a "no" at a prompt


class Rbs3Error(Exception):
    """A failure with a message meant for the user (no traceback)."""


class Cancelled(KeyboardInterrupt):
    """The user said no at a prompt. Handled as Ctrl+C is: logged, not mailed, exit 130."""
