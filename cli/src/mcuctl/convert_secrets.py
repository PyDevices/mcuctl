# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Turn a secrets.py into a settings.toml, without ever running or printing it.

The file is read with ``ast`` and only literal assignments are taken. Nothing
here puts a value in a message, an exception or a log: every message names keys
and counts. The steps for a user are in ``docs/guides/connect-over-wifi.md``.
"""

from __future__ import annotations

import ast
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

SSID_KEY = "CIRCUITPY_WIFI_SSID"
PASSWORD_KEY = "CIRCUITPY_WIFI_PASSWORD"

#: Names people gave the Wi-Fi name and password in a secrets.py, lowercased.
_SSID_NAMES = {"ssid", "wifi_ssid", "circuitpy_wifi_ssid"}
_PASSWORD_NAMES = {"password", "wifi_password", "wifi_pass", "circuitpy_wifi_password"}

#: What CircuitPython's settings parser can match as a key.
_KEY_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

Value = Union[str, int]


class ConvertError(Exception):
    """A reason to stop. The text never holds a value from the file."""


@dataclass
class Conversion:
    """What was found: the values by output key, and what was left behind."""

    values: dict[str, Value] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def _output_key(name: str) -> str:
    low = name.lower()
    if low in _SSID_NAMES:
        return SSID_KEY
    if low in _PASSWORD_NAMES:
        return PASSWORD_KEY
    return name


def _kind(node: ast.AST) -> str:
    """What an expression is, by node type, for a message: never its content."""
    return {
        ast.Name: "a name",
        ast.Call: "a call",
        ast.BinOp: "an expression",
        ast.JoinedStr: "an f-string",
        ast.Attribute: "an attribute",
        ast.Subscript: "an expression",
    }.get(type(node), "an expression")


def _plain(value: object) -> bool:
    """A string or an integer that CircuitPython can read back."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) < 2**63
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return "\0" not in value
    return False


def _type_name(value: object) -> str:
    if isinstance(value, str):
        return "a string CircuitPython can't hold"
    return "a " + type(value).__name__


def parse_secrets(source: bytes) -> Conversion:
    """The literal strings and integers of a secrets.py, keyed as settings.toml wants them.

    Raises:
        ConvertError: the file isn't Python, or two shapes disagree about one
            key. The message has a line number or a key name, never a value.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        raise ConvertError(f"the file isn't valid Python (line {e.lineno or '?'})") from None
    except (ValueError, RecursionError):
        raise ConvertError("the file isn't text that Python can read") from None

    # Values by output key, then by where they came from. A later assignment to
    # the same source name replaces the earlier one, as it would when Python runs it.
    found: dict[str, dict[str, Value]] = {}
    result = Conversion()

    def add(key: str, where: str, value: Value) -> None:
        found.setdefault(key, {})[where] = value

    def skip(name: str, why: str) -> None:
        if (name, why) not in result.skipped:
            result.skipped.append((name, why))

    def usable(key: str) -> bool:
        return bool(_KEY_OK.match(key))

    def take(name: str, node: ast.AST, line: int) -> None:
        label = name if name.isidentifier() else f"(line {line})"
        try:
            value = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            skip(label, _kind(node))
            return
        if name == "secrets" and isinstance(value, dict):
            for k, v in value.items():
                entry = f"{name}[{k}]" if isinstance(k, str) and k.isidentifier() else f"{name}[...] (line {line})"
                key = _output_key(k) if isinstance(k, str) else ""
                if not usable(key):
                    skip(entry, "not usable as a key")
                elif _plain(v):
                    add(key, entry, v)
                else:
                    skip(entry, _type_name(v))
            return
        if not usable(name):
            skip(label, "not usable as a key")
        elif _plain(value):
            add(_output_key(name), name, value)
        else:
            skip(label, _type_name(value))

    #: Statements that hold other statements. A def or class is left out: what
    #: it assigns is local to it, not a setting.
    nested = (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)
    if hasattr(ast, "TryStar"):
        nested += (ast.TryStar,)

    def visit(stmts: list[ast.stmt], inside: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        skip(f"(line {stmt.lineno})", "not a plain name")
                    elif inside:
                        skip(f"{target.id} (line {stmt.lineno})", "inside an if, try, with or loop block")
                    else:
                        take(target.id, stmt.value, stmt.lineno)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                if not isinstance(stmt.target, ast.Name):
                    skip(f"(line {stmt.lineno})", "not a plain name")
                elif inside:
                    skip(f"{stmt.target.id} (line {stmt.lineno})", "inside an if, try, with or loop block")
                else:
                    take(stmt.target.id, stmt.value, stmt.lineno)
            elif isinstance(stmt, ast.AugAssign):
                who = stmt.target.id if isinstance(stmt.target, ast.Name) else "an expression"
                skip(f"{who} (line {stmt.lineno})", "changed by an operator such as +=")
            elif isinstance(stmt, nested):
                for body in ("body", "orelse", "finalbody"):
                    visit(getattr(stmt, body, []), True)
                for handler in getattr(stmt, "handlers", []):
                    visit(handler.body, True)
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    visit(case.body, True)

    visit(tree.body, False)

    for key, shapes in found.items():
        if len({(type(v), v) for v in shapes.values()}) > 1:
            raise ConvertError(
                f"{key} is given two different values in the file ({', '.join(sorted(shapes))}); "
                "keep one of them and run this again"
            )
        result.values[key] = next(iter(shapes.values()))
    return result


# --------------------------------------------------------------------------
# Writing TOML that CircuitPython reads back exactly
# --------------------------------------------------------------------------

_NAMED = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def quote(value: str) -> str:
    """A double-quoted string that CircuitPython's settings parser reads as ``value``.

    Non-ASCII text stays as UTF-8; control characters become ``\\uXXXX``.
    """
    out = []
    for ch in value:
        if ch in _NAMED:
            out.append(_NAMED[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def render_value(value: Value) -> str:
    return quote(value) if isinstance(value, str) else str(int(value))


_ESCAPES = {"b": "\b", "r": "\r", "n": "\n", "t": "\t", "v": "\v", "f": "\f"}
_LINE_KEY = re.compile(r"^[ \t]*([A-Za-z0-9_]+)[ \t]*=[ \t]*")


def _read_value(text: str) -> Optional[Value]:
    """The right-hand side of a settings.toml line, read as CircuitPython reads it.

    None means it isn't a string or integer this can read.
    """
    if text.startswith('"'):
        out = []
        i = 1
        while i < len(text):
            ch = text[i]
            if ch == '"':
                rest = text[i + 1 :].strip()
                return "".join(out) if not rest or rest.startswith("#") else None
            if ch == "\\":
                i += 1
                if i >= len(text):
                    return None
                ch = text[i]
                if ch in "uU":
                    n = 4 if ch == "u" else 8
                    digits = text[i + 1 : i + 1 + n]
                    if len(digits) != n:
                        return None
                    try:
                        out.append(chr(int(digits, 16)))
                    except (ValueError, OverflowError):
                        return None
                    i += n
                else:
                    out.append(_ESCAPES.get(ch, ch))
            else:
                out.append(ch)
            i += 1
        return None
    bare = text.split("#", 1)[0].strip()
    if re.fullmatch(r"-?[0-9][0-9_]*", bare):
        return int(bare.replace("_", ""))
    return None


def existing_values(text: str) -> dict[str, Optional[Value]]:
    """The top-level keys of a settings.toml, above its first table; the first line for a key wins.

    A value that can't be read is None, which never equals a real one.
    """
    found: dict[str, Optional[Value]] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            break
        m = _LINE_KEY.match(line)
        if m and m.group(1) not in found:
            found[m.group(1)] = _read_value(line[m.end() :])
    return found


def merge(existing: str, values: dict[str, Value]) -> tuple[str, list[str], list[str]]:
    """``existing`` with the missing keys added above its first table.

    Returns the new text, the keys added and the keys already there with the same value.

    Raises:
        ConvertError: a key is there with a different value. Nothing is merged.
    """
    have = existing_values(existing)
    clashes = [
        k for k, v in values.items() if k in have and (have[k] is None or type(have[k]) is not type(v) or have[k] != v)
    ]
    if clashes:
        raise ConvertError(
            f"{', '.join(clashes)} {'is' if len(clashes) == 1 else 'are'} already in the output file "
            "with a different value; "
            "nothing was written. Remove it there, or write a new file with -o"
        )
    added = [k for k in values if k not in have]
    same = [k for k in values if k in have]
    if not added:
        return existing, added, same
    eol = "\r\n" if "\r\n" in existing else "\n"
    lines = existing.splitlines(keepends=True)
    cut = len(lines)
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            cut = i
            break
    # Back up over blank lines so the new lines sit with the last key, not the table.
    while cut > 0 and not lines[cut - 1].strip():
        cut -= 1
    head, tail = "".join(lines[:cut]), "".join(lines[cut:])
    if head and not head.endswith("\n"):
        head += eol
    new = "".join(f"{k} = {render_value(values[k])}{eol}" for k in added)
    return head + new + tail, added, same


def render(values: dict[str, Value]) -> str:
    return "".join(f"{k} = {render_value(v)}\n" for k, v in values.items())


def write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` in one step. A new file is readable by its owner only."""
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class Outcome:
    path: Path
    added: list[str]
    same: list[str]
    skipped: list[tuple[str, str]]


def convert_file(source: Path, out: Optional[Path] = None) -> Outcome:
    """Convert ``source`` (a secrets.py) into ``out``, by default a settings.toml beside it.

    Raises:
        ConvertError: with a message that holds key names and line numbers only.
    """
    out = out or source.with_name("settings.toml")
    try:
        data = source.read_bytes()
    except OSError as e:
        raise ConvertError(f"can't read {source} ({e.strerror or 'error'})") from None
    parsed = parse_secrets(data)
    if not parsed.values:
        raise ConvertError("found nothing in the file that settings.toml can hold")
    if out.exists():
        try:
            old = out.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise ConvertError(f"can't read {out} as UTF-8 text") from None
        text, added, same = merge(old, parsed.values)
    else:
        text, added, same = render(parsed.values), list(parsed.values), []
    if added:
        try:
            write_atomic(out, text.encode("utf-8"))
        except OSError as e:
            raise ConvertError(f"can't write {out} ({e.strerror or 'error'})") from None
    return Outcome(out, added, same, parsed.skipped)
