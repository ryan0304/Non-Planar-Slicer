"""One canonical reading of a G-code line, the way firmware reads it.

Every safety check on foreign G-code (the blocked-command scan and each
presence check) goes through canonical_command, so a command cannot hide from
one of them behind a spelling the printer still executes: a glued comment or
parameter, an N line number, a checksum, leading zeros, or lower case.
"""
from __future__ import annotations

import re

_PAREN_RE = re.compile(r'\([^)]*\)')
_CHECKSUM_RE = re.compile(r'\*\s*\d*\s*$')
_LINE_NUMBER_RE = re.compile(r'N\s*\d+(?![\d_])[^A-Z_]*')
_NUMBERED_RE = re.compile(r'([GMT])\s*(\d+)(?:\.(\d+))?(?![\d_])')
_NAMED_RE = re.compile(r'[A-Z_][A-Z0-9_]*')


def canonical_command(line: str) -> tuple[str, str]:
    """Return (command, arguments), both upper-cased; ("", "") for a line
    that executes nothing. "n10 m0502p1*33 ; x" reads as ("M502", "P1")."""
    s = line.split(";", 1)[0]
    s = _CHECKSUM_RE.sub("", _PAREN_RE.sub(" ", s)).upper()
    # Klipper ignores anything before the first letter (BOM, '/', ...).
    s = re.sub(r'^[^A-Z_]+', "", s)
    m = _LINE_NUMBER_RE.match(s)
    if m:
        s = s[m.end():]
    m = _NUMBERED_RE.match(s)
    if m:
        head = m.group(1) + str(int(m.group(2)))
        if m.group(3) and int(m.group(3)) != 0:
            head += "." + m.group(3)
    else:
        m = _NAMED_RE.match(s)
        if not m:
            return "", ""
        head = m.group(0)
    return head, s[m.end():].strip()


def canonical_commands(text: str) -> list[tuple[str, str]]:
    """canonical_command for every line of ``text``, index-aligned with
    ``text.splitlines()``."""
    return [canonical_command(line) for line in text.splitlines()]
