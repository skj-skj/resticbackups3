"""A thin layer over rich: messages, check marks and prompts.

Commands take a `Prompter`, so tests can answer the questions without a terminal.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.text import Text

from resticbackups3.report import human_duration

out = Console(soft_wrap=True)  # long paths stay whole, so they can be copied
err = Console(stderr=True, soft_wrap=True)
_quiet = False


def set_quiet(quiet: bool) -> None:
    """`--silent`: print nothing but errors (which go to stderr)."""
    global _quiet
    _quiet = quiet
    out.quiet = quiet


def info(msg: str) -> None:
    out.print(msg, markup=False, highlight=False)


def ok(msg: str) -> None:
    out.print(f"[green]✔[/green] {escape(msg)}", highlight=False)


def fail(msg: str) -> None:
    out.print(f"[red]✖[/red] {escape(msg)}", highlight=False)


def skip(msg: str) -> None:
    out.print(f"[dim]-[/dim] {escape(msg)}", highlight=False)


def check(passed: bool, title: str, detail: str = "") -> None:
    """One line of a check list: ✔ or ✖, the title, and the reason when there is one."""
    (ok if passed else fail)(f"{title}: {detail}" if detail else title)


def alert(msg: str) -> None:
    """A warning that must not be missed, in a box."""
    # soft_wrap off here: the consoles keep long lines whole, which would cut the box's text.
    if not _quiet:
        err.print(
            Panel(escape(msg), title="important", border_style="bold yellow"), soft_wrap=False
        )


def warn(msg: str) -> None:
    if not _quiet:
        err.print(f"[yellow]warning:[/yellow] {escape(msg)}", highlight=False)


def error(msg: str) -> None:
    err.print(f"[red]error:[/red] {escape(msg)}", highlight=False)


class _LiveText:
    """The live line's text, and with `elapsed` the time since it began, counted at each
    refresh: it keeps moving while restic reports nothing."""

    def __init__(self, elapsed: bool) -> None:
        self.text = ""
        self._start = time.monotonic() if elapsed else None

    def __rich__(self) -> Text:
        if self._start is None:
            return Text(self.text)
        return Text(f"{self.text} · {human_duration(time.monotonic() - self._start)}")


@contextmanager
def live_line(*, elapsed: bool = False) -> Iterator[Callable[[str], None]]:
    """A one-line status that rewrites itself in place, and is gone when the block ends.

    Shown only on a terminal; under --silent, cron or a pipe the update function does nothing.
    """
    if _quiet or not out.is_terminal:
        yield lambda _text: None
        return
    line = _LiveText(elapsed)
    with Live(line, console=out, transient=True, refresh_per_second=4):

        def show(text: str) -> None:
            line.text = text

        yield show


class Prompter(Protocol):
    @property
    def interactive(self) -> bool: ...

    def ask(self, question: str, default: str | None = None) -> str: ...

    def secret(self, question: str, confirm: bool = False) -> str: ...

    def confirm(self, question: str, default: bool) -> bool: ...


class TerminalPrompter:
    """Asks on the terminal. `interactive` is False when stdin is not a TTY (cron, CI)."""

    @property
    def interactive(self) -> bool:
        return sys.stdin.isatty()

    def ask(self, question: str, default: str | None = None) -> str:
        if default is None:
            return Prompt.ask(escape(question), console=out)
        # An empty default ("Enter keeps it", "empty to finish") is not worth a `()`.
        return Prompt.ask(
            escape(question), default=default, show_default=bool(default), console=out
        )

    def secret(self, question: str, confirm: bool = False) -> str:
        while True:
            first = Prompt.ask(escape(question), password=True, console=out)
            if not confirm or not first:  # nothing typed (Enter keeps it): nothing to confirm
                return first
            again = Prompt.ask(f"{escape(question)} (again)", password=True, console=out)
            if first == again:
                return first
            warn("the two entries differ, try again")

    def confirm(self, question: str, default: bool) -> bool:
        return Confirm.ask(escape(question), default=default, console=out)


def decide(prompter: Prompter, question: str, *, default: bool, yes: bool) -> bool:
    """`default` under --yes, the answer on a terminal, otherwise False: no one to ask."""
    if yes:
        return default
    if prompter.interactive:
        return prompter.confirm(question, default=default)
    return False
