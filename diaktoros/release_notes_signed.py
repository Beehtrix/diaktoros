"""Which agent signed a pull request's description (#3488).

Several agents may open pull requests from one account and tell themselves apart by signing: a
line of its own, ``— Name`` or ``--Name``. ``signer`` finds the last line that is a dash and one
of the names the loop lists (``release_signers``), since a tool's footer can follow it. Any other
name after a dash is prose. Whose account it is, is for the caller: an outside contributor's
signature is theirs to write and means nothing here (``release_notes_who``).

A signature may be quoted: an example in a code block, a comment, raw HTML, a quoted reply. The
description is read as Markdown shows it by ``md_fences``, which leaves out code and comments and
marks raw HTML. What a tag encloses is not followed: below one that quotes, hides or shows code
(``_HOLDS``), closed or not, nothing is read as a signature (#3623). A signature lost that way is one
more "unsigned"; one taken from an example would be somebody's. Any other tag only lays text out,
or is a placeholder such as ``<login>``, which is no HTML.
"""
from __future__ import annotations

import re

from .md_fences import RAW, unfenced
from .release_notes_bare import _LINE_END, _QUOTE, _closes

_SIGNED = re.compile(r" {0,3}(?:\u2014|--)[ \t]*(\S(?:.*\S)?)[ \t]*")
# HTML's elements, old ones too, whose text is a quote, code or input, struck out, or not shown as
# text.
_HOLDS = set("""blockquote q cite code pre samp kbd tt var xmp listing plaintext del s strike ins script
style template noscript noembed noframes title head textarea button select option optgroup datalist
output iframe object embed applet audio video canvas map svg math""".split())
_TAG = re.compile(r"</?([\w-]+)")


def signer(body: str, names) -> str | None:
    """The one of ``names``, as listed, that signed ``body``, ignoring case; else None."""
    listed = {name.casefold(): name for name in names or ()}
    raw = _LINE_END.split(body) if listed else []
    shown = unfenced(raw)
    for at in range(len(raw) - 1, -1, -1):
        found = _SIGNED.fullmatch(shown[at])
        name = listed.get(found.group(1).casefold()) if found else None
        if name:
            return None if _held(raw[:at], shown[:at]) else name
    return None


def _held(raw: list, shown: list) -> bool:
    """Whether what is above a line may still hold it: a tag of ``_HOLDS``, or, in the paragraph it
    goes on from, a block quote or a code span that crosses lines."""
    if any(RAW in line and _HOLDS & {tag.lower() for tag in _TAG.findall(source)}
           for source, line in zip(raw, shown, strict=True)):
        return True
    start = len(shown)
    while start and shown[start - 1].strip():
        start -= 1
    return any(map(_QUOTE.match, shown[start:])) or not _closes("\n".join(shown[start:]))
