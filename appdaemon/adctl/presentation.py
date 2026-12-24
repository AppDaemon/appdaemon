import json
import os
import sys
import unicodedata

from rich.console import Console
from rich.text import Text


def use_color(color: str, no_color: bool) -> bool:
    if no_color or os.getenv("NO_COLOR") is not None:
        return False
    if color == "always":
        return True
    if color == "never":
        return False
    return sys.stdout.isatty()


def safe_text(value, *, style: str | None = None) -> Text:
    text = str(value)
    safe = []
    for character in text:
        category = unicodedata.category(character)
        if category in {"Cc", "Cf", "Cs"}:
            codepoint = ord(character)
            if codepoint <= 0xFF:
                safe.append(f"\\x{codepoint:02x}")
            elif codepoint <= 0xFFFF:
                safe.append(f"\\u{codepoint:04x}")
            else:
                safe.append(f"\\U{codepoint:08x}")
        else:
            safe.append(character)
    return Text("".join(safe), style=style, no_wrap=False, overflow="fold")


def print_json(data) -> None:
    sys.stdout.write(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n")


def write_diagnostic(message: str) -> None:
    sys.stderr.write(safe_text(message).plain + "\n")


def console(color: str = "auto", no_color: bool = False, *, stderr: bool = False) -> Console:
    enabled = use_color(color, no_color)
    return Console(
        file=sys.stderr if stderr else sys.stdout,
        force_terminal=enabled,
        no_color=not enabled,
        highlight=False,
        markup=False,
    )
