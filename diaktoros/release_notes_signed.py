"""Which agent signed a pull request's description (#3488).

Several agents may open pull requests from one account and tell themselves apart by signing: a
line of its own, ``— Name`` or ``--Name``. ``signer`` finds the last line that is a dash and one
of the names the loop lists (``release_signers``), since a tool's footer can follow it. Any other
name after a dash is prose. Whose account it is, is for the caller: an outside contributor's
signature is theirs to write and means nothing here (``release_notes_who``).

A signature may be quoted: an example in a code block, a comment, a quoted reply. As in
``release_notes_bare``, one that might be is left out, never taken: the lines after it must close
nothing that was opened before it, and the lines before it must leave nothing open.
"""
from __future__ import annotations

import re

from .release_notes_bare import _FENCE_LIKE, _LINE_END, _QUOTE, _closes

_SIGNED = re.compile(r" {0,3}(?:—|--)[ \t]*(\S(?:.*\S)?)[ \t]*")


def signer(body: str, names) -> str | None:
    """The one of ``names``, as listed, that signed ``body``, ignoring case; else None."""
    listed = {name.casefold(): name for name in names or ()}
    lines = _LINE_END.split(body) if listed else []
    for at in range(len(lines) - 1, -1, -1):
        line = lines[at]
        found = _SIGNED.fullmatch(line)
        name = listed.get(found.group(1).casefold()) if found else None
        if name:
            return None if _may_be_open(lines[:at]) else name
        if _FENCE_LIKE.search(line) or not _closes(line):
            return None                     # it may close what a line above it is in
    return None


def _may_be_open(before: list) -> bool:
    """Whether something ``before`` opened may still hold the line after it: a code block with no
    end, a comment, or the paragraph of a block quote."""
    fences = sum(bool(_FENCE_LIKE.match(line.lstrip(" \t"))) for line in before)
    text = "\n".join(before)
    if fences % 2 or text.rfind("<!--") > text.rfind("-->"):
        return True
    for line in reversed(before):
        if not line.strip(" \t"):
            return False
        if _QUOTE.match(line):
            return True
    return False
