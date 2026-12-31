"""The body of a GitHub answer, read within a byte ceiling and the call's own deadline.

``urlopen``'s timeout is per socket operation: a peer that sends one byte at a time resets it with
every byte, and a plain ``read()`` takes whatever arrives, however much. Here the body is read
one arrival at a time, and before each read the clock and the count are checked.

* ``read``: a success body. More than ``limit`` bytes (declared in ``Content-Length`` or simply
  sent) raises ``TooLarge`` before the excess is held; past ``deadline`` raises ``Late``.
* ``error``: the start of an error answer's body, for the one line a caller shows. It never
  raises: the status and headers are the answer, whatever became of the body.

``deadline`` is a ``time.monotonic()`` instant, taken before the request was opened, so the bound
covers the whole call. Reading the status line and headers stays ``urlopen``'s: those are bounded
per socket operation, not in total.
"""
from __future__ import annotations

import time

MAX_BODY = 64 * 1024 * 1024     # far above any page GitHub serves (100 items a page); bounds memory
MAX_ERROR = 65536               # an error is shown as one line: its start is enough
_CHUNK = 65536
_LATE = "the answer's body was still arriving at the call's deadline"


class TooLarge(ValueError):
    """A body over the byte ceiling."""


class Late(TimeoutError):
    """A body still arriving at the call's deadline."""


def _wait_at_most(resp, seconds: float) -> None:
    """Make the next socket read give up after ``seconds``, where the response has a socket to
    tell. Without one (a test's stand-in) a single read may still wait the call's whole timeout."""
    try:
        resp.fp.raw._sock.settimeout(max(seconds, 0.01))
    except (AttributeError, OSError, ValueError):
        pass


def _chunks(resp, deadline: float, limit: int):
    """Up to ``limit + 1`` bytes of ``resp``, as they arrive. Raises ``Late`` at the deadline."""
    read = getattr(resp, "read1", None) or resp.read
    left = limit + 1
    while left > 0:
        wait = deadline - time.monotonic()
        if wait <= 0:
            raise Late(_LATE)
        _wait_at_most(resp, wait)
        try:
            chunk = read(min(_CHUNK, left))
        except TimeoutError:
            raise Late(_LATE) from None
        if not chunk:
            return
        left -= len(chunk)
        yield chunk


def read(resp, headers: dict, deadline: float, limit: int | None = None) -> bytes:
    """The whole success body of ``resp``, whose lower-cased ``headers`` are given; at most
    ``limit`` bytes (``MAX_BODY`` when not given)."""
    limit = MAX_BODY if limit is None else limit
    declared = str(headers.get("content-length") or "")
    if declared.isdigit() and int(declared) > limit:
        raise TooLarge(f"the answer declares {declared} bytes; the limit is {limit}")
    body = b"".join(_chunks(resp, deadline, limit))
    if len(body) > limit:
        raise TooLarge(f"the answer is over {limit} bytes")
    return body


def error(exc, deadline: float) -> str:
    """The start of an ``HTTPError``'s body as text, "" when it cannot be read; closes ``exc``
    (an HTTPError holds the response open). Its ``headers`` stay readable after."""
    try:
        return b"".join(_chunks(exc, deadline, MAX_ERROR - 1)).decode(errors="replace")
    except Exception:           # cut short, reset, stalled: the status is the answer
        return ""
    finally:
        exc.close()
