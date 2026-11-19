"""Small wrappers around questionary prompts that fail clearly when there's no terminal."""

from __future__ import annotations

import sys

import questionary

from .aws import UserError


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _require_tty(what: str) -> None:
    if not interactive():
        raise UserError(f"Need a choice for {what}, but there's no terminal to ask in. Pass it as an option.")


def _answer(value):
    if value is None:  # Ctrl-C in questionary
        raise KeyboardInterrupt
    return value


def select(message: str, choices: list[questionary.Choice | str], what: str):
    _require_tty(what)
    return _answer(questionary.select(message, choices=choices).ask())


def autocomplete(message: str, choices: list[str], what: str) -> str:
    _require_tty(what)
    return _answer(questionary.autocomplete(message, choices=choices, match_middle=True).ask())


def text(message: str, what: str, default: str = "") -> str:
    _require_tty(what)
    return _answer(questionary.text(message, default=default).ask())


def confirm(message: str, default: bool = True) -> bool:
    _require_tty("confirmation (use --yes to skip)")
    return _answer(questionary.confirm(message, default=default).ask())
