"""The error type every command reports as `error: …` with exit code 1."""

from __future__ import annotations


class Rbs3Error(Exception):
    """A failure with a message meant for the user (no traceback)."""


class Cancelled(KeyboardInterrupt):
    """The user said no at a prompt. Handled as Ctrl+C is: logged, not mailed, exit 130."""
