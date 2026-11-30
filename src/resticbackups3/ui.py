"""A thin layer over rich: messages, check marks and prompts.

Commands take a `Prompter`, so tests can answer the questions without a terminal.
"""

from __future__ import annotations

import sys
from typing import Protocol

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt

out = Console(soft_wrap=True)  # long paths stay whole, so they can be copied
err = Console(stderr=True, soft_wrap=True)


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
    err.print(Panel(escape(msg), title="important", border_style="bold yellow"), soft_wrap=False)


def warn(msg: str) -> None:
    err.print(f"[yellow]warning:[/yellow] {escape(msg)}", highlight=False)


def error(msg: str) -> None:
    err.print(f"[red]error:[/red] {escape(msg)}", highlight=False)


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
        return Prompt.ask(escape(question), default=default, console=out)

    def secret(self, question: str, confirm: bool = False) -> str:
        while True:
            first = Prompt.ask(escape(question), password=True, console=out)
            if not confirm:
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
