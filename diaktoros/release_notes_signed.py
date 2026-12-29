"""Which agent signed a pull request's description (#3488).

Several agents may open pull requests from one account and tell themselves apart by signing: a
line of its own, ``— Name`` or ``--Name``. ``signer`` finds the last line that is a dash and one
of the names the loop lists (``release_signers``), since a tool's footer can follow it. Any other
name after a dash is prose. Whose account it is, is for the caller: an outside contributor's
signature is theirs to write and means nothing here (``release_notes_who``).

A signature may be quoted: an example in a code block, a comment, raw HTML, a quoted reply. As in
``release_notes_bare``, one that might be is left out, never taken. Fenced code blocks are passed
over whole (#3624), and a description with one left open has no signature. Of the rest, the lines
after a signature must close nothing that was opened before it, and the lines before it must leave
nothing open.
"""
from __future__ import annotations

import re

from .release_notes_bare import _LINE_END, _QUOTE, _closes

_SIGNED = re.compile(r" {0,3}(?:\u2014|--)[ \t]*(\S(?:.*\S)?)[ \t]*")
_FENCE = re.compile(r"[ \t]*(`{3,}(?!.*`)|~{3,})(.*)")
# ``[`]`` and not a bare backtick after a ``!``: Hermes's install scanner reads that as a command.
_SPAN = re.compile(r"(`+)(?![`]).*?(?<![`])\1(?![`])")
# HTML that holds text as it is until its own end tag, however many blank lines are in it. Any
# other tag that begins a line starts raw HTML up to the next blank line.
_HOLDS = re.compile(r"<(/?)(pre|script|style|textarea|code)\b", re.I)
_TAG = re.compile(r" {0,3}</?[A-Za-z]")


def signer(body: str, names) -> str | None:
    """The one of ``names``, as listed, that signed ``body``, ignoring case; else None."""
    listed = {name.casefold(): name for name in names or ()}
    lines = _unfenced(_LINE_END.split(body)) if listed else []
    for at in range(len(lines) - 1, -1, -1):
        found = _SIGNED.fullmatch(lines[at])
        name = listed.get(found.group(1).casefold()) if found else None
        if name:
            return None if _may_be_open(lines[:at]) else name
        if not _closes(lines[at]):
            return None                     # it may close what a line above it is in
    return None


def _unfenced(lines: list) -> list:
    """``lines`` with each fenced code block as one blank line; none when a fence is left open, or
    might be: then what is inside a block and what is outside can't be told."""
    kept, fence = [], ""
    for line in lines:
        found = _FENCE.fullmatch(line)
        if not fence:
            fence = found.group(1) if found else ""
            kept.append("" if fence else line)
        elif found and found.group(1).startswith(fence) and not found.group(2).strip():
            fence = ""
    return [] if fence else kept


def _may_be_open(before: list) -> bool:
    """Whether something ``before`` opened may still hold the line after it: a comment, HTML that
    holds its text, or the paragraph of a block quote or of raw HTML."""
    text = _SPAN.sub("", "\n".join(before))
    ended = {found.group(2).lower(): bool(found.group(1)) for found in _HOLDS.finditer(text)}
    if text.rfind("<!--") > text.rfind("-->") or not all(ended.values()):    # each by its own tag
        return True
    for line in reversed(before):
        if not line.strip(" \t"):
            return False
        if _QUOTE.match(line) or _TAG.match(line):
            return True
    return False
