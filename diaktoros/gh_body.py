"""The body of a GitHub answer, read within a byte ceiling and the call's own deadline.

``urlopen``'s timeout is per socket operation: a peer that sends one byte at a time resets it with
every byte, and a plain ``read()`` takes whatever arrives, however much.

* The deadline is kept by a timer that shuts the answer's socket when it comes. A read is not
  one socket operation (chunked framing, its extensions and trailers are read inside
  ``http.client``), so no per-read timeout bounds a call; a shut socket ends whatever read is
  under way.
* ``read``: a success body. More than ``limit`` bytes (declared in ``Content-Length`` or simply
  sent) raises ``TooLarge`` before the excess is held; fewer than declared raises ``Short``;
  past ``deadline`` raises ``Late``.
* ``error``: the start of an error answer's body, for the one line a caller shows. It never
  raises: the status and headers are the answer, whatever became of the body.

``deadline`` is a ``time.monotonic()`` instant, taken before the request was opened, so the bound
covers the whole call. Reading the status line and headers stays ``urlopen``'s: those are bounded
per socket operation, not in total. A response with no socket to shut (a test's stand-in) is
bounded by the count and by the clock between its reads.
"""
from __future__ import annotations

import contextlib
import http.client
import socket
import threading
import time

MAX_BODY = 64 * 1024 * 1024     # far above any page GitHub serves (100 items a page); bounds memory
MAX_ERROR = 65536               # an error is shown as one line: its start is enough
_CHUNK = 65536
_LATE = "the answer's body was still arriving at the call's deadline"


class TooLarge(ValueError):
    """A body over the byte ceiling."""


class Short(ValueError):
    """A body that ended before the length its answer declared."""


class Late(TimeoutError):
    """A body still arriving at the call's deadline."""


def _socket(resp) -> socket.socket | None:
    """The socket under ``resp``: an ``HTTPResponse`` (its ``fp`` is the buffered socket), or an
    ``HTTPError``, which holds the response as its own ``fp``. None for anything else."""
    node = resp
    for _ in range(3):
        found = getattr(getattr(node, "raw", None), "_sock", None)
        if isinstance(found, socket.socket):
            return found
        node = getattr(node, "fp", None)
    return None


def _shut(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):      # the plain shutdown: an SSLSocket's own unwraps first
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


@contextlib.contextmanager
def _until(resp, deadline: float):
    """While inside, ``resp``'s socket is shut at ``deadline``: a read blocked on it ends."""
    sock = _socket(resp)
    timer = sock and threading.Timer(max(deadline - time.monotonic(), 0), _shut, (sock,))
    if timer:
        timer.daemon = True
        timer.start()
    try:
        yield
    finally:
        if timer:
            timer.cancel()


def _chunks(resp, deadline: float, limit: int):
    """Up to ``limit + 1`` bytes of ``resp``, as they arrive. Raises ``Late`` at the deadline:
    a read that failed or ended once the deadline had come was ended by it."""
    read = getattr(resp, "read1", None) or resp.read
    left = limit + 1
    with _until(resp, deadline):
        while left > 0:
            try:
                chunk = b"" if time.monotonic() >= deadline else read(min(_CHUNK, left))
            except (OSError, http.client.HTTPException):
                if time.monotonic() >= deadline:
                    raise Late(_LATE) from None
                raise
            if time.monotonic() >= deadline:
                raise Late(_LATE)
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
    if declared.isdigit() and len(body) < int(declared):    # read1 returns a short body as it is
        raise Short(f"the answer declares {declared} bytes and ended after {len(body)}")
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
