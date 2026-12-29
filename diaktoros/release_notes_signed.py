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

A comment that a block of raw HTML leaves open goes on below the block, past the blank line that ends
it: Markdown writes a later ``-->`` in ordinary text as text (#3792, checked against GitHub's rendering).
What is above its next ``-->`` is hidden, and is passed over. Below that it is in doubt, as below a tag
that holds, and as a signature on a line of the block itself (right under a ``</details>``). An
earlier signature stands in for one in doubt only if it is the same name: with another, which of the
two signed is not known (#3788).
"""
from __future__ import annotations

import re

from .md_fences import BREAK, ITEM, RAW, TAG, indent, interrupts, unfenced
from .release_notes_bare import _LINE_END, _QUOTE, _closes

_SIGNED = re.compile(r" {0,3}(?:\u2014|--)[ \t]*(\S(?:.*\S)?)[ \t]*")
# HTML's elements, old ones too, whose text is a quote, code or input, struck out, or not shown as
# text.
_HOLDS = re.compile("<(/?(?:" + "|".join("""blockquote q cite code pre samp kbd tt var xmp listing
plaintext del s strike ins script style template noscript noembed noframes title head textarea button
select option optgroup datalist output iframe object embed applet audio video canvas map svg
math""".split()) + r")(?![\w-]))", re.I)
# A comment as HTML reads it, its group set if it never closes, or a tag, whose attribute may hold ``<!--``.
_TOKEN = re.compile(r"<!--(?:-?>|.*?(?:--!?>|(\Z)))|" + TAG.pattern.split("-->|", 1)[1], re.S)


def signer(body: str, names) -> str | None:
    """The one of ``names``, as listed, that signed ``body``, ignoring case; else None."""
    listed = {name.casefold(): name for name in names or ()}
    raw = _LINE_END.split(body) if listed else []
    shown = unfenced(raw)
    seen, held, hidden = _html(raw, shown)
    quoted, last = _quoted(shown, unfenced(raw, blocks=True)), None
    for at in range(len(raw) - 1, -1, -1):
        sure = _named(shown[at], listed)
        name = sure or _named(seen[at], listed)
        if not name or at in hidden:
            continue
        last = last or name
        if name != last:
            return None
        if sure and at < held and not quoted[at] and _closes(_above(shown, at)):
            return name
    return None


def _named(line: str, listed: dict) -> str | None:
    found = _SIGNED.fullmatch(line)
    return listed.get(found.group(1).casefold()) if found else None


def _html(raw: list, shown: list) -> tuple:
    """What HTML makes of the description: each line with raw HTML kept, but no comment; the first line
    of what may hold the lines below it, a tag of ``_HOLDS`` or a comment left open (past the end if
    nothing does); and the lines that such a comment is sure to hide."""
    # A tag may only be named, in a code span or a comment. So the description is read once more with
    # these tags written as text: a line of prose that then has fewer tags had one. A line of a raw
    # HTML block is all one mark, and there a backtick is no code span. Comments are such blocks too,
    # so for these the description is read with each comment written as an instruction, ``<?--``.
    unmarked = unfenced([_HOLDS.sub(r"(\1", line) for line in raw])
    seen = unfenced([line.replace("?>", "? >").replace("-->", "--?>").replace("<!--", "<?--")
                     for line in raw])
    held, hidden, at = len(raw), range(0), 0
    while at < len(raw):
        start = at
        while at < len(raw) and seen[at] == RAW:
            at += 1
        if at == start:
            at += 1
            if shown[start].count(RAW) > unmarked[start].count(RAW):
                held = min(held, start)
            continue
        text = "\n".join(raw[start:at])
        bare = _TOKEN.sub(_uncommented, text)
        seen[start:at] = bare.split("\n")
        opened = next((token.start() for token in _TOKEN.finditer(text) if token.group(1) is not None), None)
        if held < start or opened is None and not _HOLDS.search(bare):
            continue
        held = start
        # Sure, unless a tag of ``_HOLDS``, or one that a ``<`` left over may begin, is around it.
        if not _HOLDS.search(bare) and "<" not in _TOKEN.sub("", text[:opened]):
            hidden = range(at, next((below for below in range(at, len(raw)) if "-->" in raw[below]),
                                    len(raw)))
    return seen, held, hidden


def _uncommented(token) -> str:
    """A tag as it is, or a comment's line breaks."""
    text = token.group()
    return "\n" * text.count("\n") if text.startswith("<!--") else text


def _quoted(shown: list, blocks: list) -> list:
    """For each line, whether the paragraph that it goes on from has a block quote. A comment inside a
    paragraph does not end it, though its lines are blank in ``shown`` (#3829); a heading, a break or a
    list item does."""
    quoted = [False]
    for line, block in zip(shown, blocks, strict=True):
        ends = not (line + block).strip() or indent(block) < 4 and (
            BREAK.match(block) or (item := ITEM.match(block)) and interrupts(item, 0, [], []))
        quoted.append(bool(_QUOTE.match(line) or quoted[-1] and not ends))
    return quoted


def _above(shown: list, at: int) -> str:
    """The paragraph that line ``at`` goes on from, in which a code span may be open."""
    start = at
    while start and shown[start - 1].strip():
        start -= 1
    return "\n".join(shown[start:at])
