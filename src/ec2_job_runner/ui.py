"""Prompts, output, and the "flag, else default, else ask" rule that every option follows.

For each option:
1. If its flag was given, use it.
2. If there's only one sensible value (one choice, or a default), use it and say so, naming the flag to change it.
3. Otherwise ask, with the default (if any) listed first.
4. With --yes or no terminal, take the default, or stop with an error naming the flag if there isn't one.

Every value is printed as it's settled, and commands print a "rerun" line with all the choices as flags.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable, Sequence
from typing import Any

import questionary
from rich.console import Console
from rich.markup import escape

from .aws import UserError

console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)

# Set from --yes: take defaults instead of asking, and skip confirmations.
assume_yes = False

_MISSING: Any = object()


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def can_ask() -> bool:
    return interactive() and not assume_yes


def _answer(value):
    if value is None:  # questionary returns None on Ctrl-C
        raise KeyboardInterrupt
    return value


# --- Output ----------------------------------------------------------------------------------------------------


def heading(text: str) -> None:
    console.print(f"\n[bold]{escape(text)}[/bold]")


def note(label: str, value: str, source: str = "") -> None:
    """One settled value: `  Label: value  (source)`."""
    suffix = f"  [dim]({escape(source)})[/dim]" if source else ""
    console.print(f"  [cyan]{escape(label)}:[/cyan] {escape(str(value))}{suffix}")


def info(text: str) -> None:
    console.print(text)


def warn(text: str) -> None:
    console.print(f"[yellow]Warning:[/yellow] {escape(text)}")


def status(text: str):
    """Spinner while something slow happens."""
    return console.status(escape(text))


# --- The option rule -------------------------------------------------------------------------------------------


def resolve_value(label: str, given: Any, default: Any, *, flag: str, fmt: Callable[[Any], str] = str) -> Any:
    """An option with a default and nothing to choose from: the flag's value, or the default."""
    if given is not None:
        note(label, fmt(given), flag)
        return given
    note(label, fmt(default), f"default; change with {flag}")
    return default


def resolve_choice(
    label: str,
    given: Any,
    choices: Sequence[tuple[str, Any]],
    *,
    flag: str,
    default: Any = _MISSING,
    default_reason: str = "default",
) -> Any:
    """An option chosen from a list of (title, value) pairs."""
    if given is not None:
        title = next((t for t, v in choices if v == given), str(given))
        note(label, title, flag)
        return given
    if not choices:
        raise UserError(f"No choices available for {label}.")
    if len(choices) == 1:
        title, value = choices[0]
        note(label, title, "only option")
        return value
    if not can_ask():
        if default is not _MISSING:
            title = next((t for t, v in choices if v == default), str(default))
            note(label, title, f"{default_reason}; change with {flag}")
            return default
        raise UserError(f"Choose {label.lower()} with {flag} (there's no default to fall back on).")
    ordered = list(choices)
    if default is not _MISSING:
        ordered.sort(key=lambda c: c[1] != default)
        ordered[0] = (f"{ordered[0][0]}  ({default_reason})", ordered[0][1])
    value = _answer(questionary.select(f"{label}:", choices=[questionary.Choice(t, v) for t, v in ordered]).ask())
    title = next(t for t, v in choices if v == value)
    note(label, title, f"chosen; next time use {flag}")
    return value


def resolve_text(
    label: str,
    given: str | None,
    *,
    flag: str,
    default: str | None = None,
    default_reason: str = "default",
    validate: Callable[[str], str] = lambda s: s,
) -> str:
    """A free-text option: the flag's value, or the default, or ask."""
    if given is not None:
        value = validate(given)
        note(label, value, flag)
        return value
    if default is not None:
        note(label, default, f"{default_reason}; change with {flag}")
        return default
    if not can_ask():
        raise UserError(f"Set {label.lower()} with {flag}.")
    while True:
        raw = _answer(questionary.text(f"{label}:").ask())
        try:
            value = validate(raw)
            break
        except UserError as e:
            err_console.print(f"[red]{escape(str(e))}[/red]")
    note(label, value, f"entered; next time use {flag}")
    return value


def resolve_multi(
    label: str,
    given: list[str],
    choices: Sequence[str],
    *,
    flag: str,
    default: list[str] | None = None,
    default_reason: str = "default",
) -> list[str]:
    """Several values from a list: the flag's values, else the default, else ask (tick any number). Returns [] if
    it can't ask."""
    if given:
        note(label, ", ".join(given), flag)
        return list(given)
    if default:
        note(label, ", ".join(default), f"{default_reason}; change with {flag}")
        return list(default)
    if not choices or not can_ask():
        return []
    values = _answer(questionary.checkbox(f"{label} (space to tick, Enter when done):", choices=list(choices)).ask())
    if values:
        note(label, ", ".join(values), f"chosen; next time use {flag}")
    return values


# --- Plain prompts (used where the rule above doesn't fit) -----------------------------------------------------


def _require_tty(what: str) -> None:
    if not interactive():
        raise UserError(f"Need a choice for {what}, but there's no terminal to ask in. Pass it as an option.")


def select(message: str, choices: list[questionary.Choice | str], what: str):
    _require_tty(what)
    return _answer(questionary.select(message, choices=choices).ask())


def autocomplete(message: str, choices: list[str], what: str) -> str:
    _require_tty(what)
    return _answer(questionary.autocomplete(message, choices=choices, match_middle=True).ask())


def confirm(message: str, default: bool = True) -> bool:
    if assume_yes:
        return True
    _require_tty("confirmation (use --yes to skip)")
    return _answer(questionary.confirm(message, default=default).ask())


# --- Rerun command ---------------------------------------------------------------------------------------------


class Rerun:
    """Builds the command that repeats this run with every choice given as a flag."""

    def __init__(self, *words: str):
        self.words = list(words)

    def flag(self, name: str, value: Any = True) -> Rerun:
        if value is True:
            self.words.append(name)
        elif value not in (None, False, ""):
            self.words += [name, str(value)]
        return self

    def add(self, *words: str) -> Rerun:
        self.words += list(words)
        return self

    def text(self) -> str:
        return shlex.join(self.words)

    def show(self, label: str = "To do this again without prompts") -> None:
        console.print(f"\n[dim]{escape(label)}:[/dim]\n  [green]{escape(self.text())}[/green]")


def base_rerun(command: str, aws_profile: str | None, region: str | None) -> Rerun:
    rerun = Rerun("ec2-job")
    rerun.flag("--aws-profile", aws_profile).flag("--region", region)
    return rerun.add(command)
