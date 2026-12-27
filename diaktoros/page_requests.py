"""The Desktop page's HTTP requests in flight, so that an update can wait for them (#3509).

``dashboard/routes.py`` runs every handler inside ``running()``. Before ``dashboard/plugin_api.py``
takes this package out of ``sys.modules``, it closes the package's own copy of this module: no
request starts from then on, and those running get a moment to finish on the modules they began
with. A closed copy stays closed once the new version is loaded, since its routes are over.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading


class Closed(Exception):
    """The plugin is being updated, or was: this version answers no more requests."""


_changed = threading.Condition()
_running = 0
_closed = False


@contextmanager
def running():
    global _running
    with _changed:
        if _closed:
            raise Closed("The Diaktoros plugin was just updated, and nothing was done. Try again; if "
                         "this stays, restart the Hermes dashboard.")
        _running += 1
    try:
        yield
    finally:
        with _changed:
            _running -= 1
            _changed.notify_all()


def close(limit: float) -> None:
    """Start no more requests, and wait up to ``limit`` seconds for the running ones."""
    global _closed
    with _changed:
        _closed = True
        _changed.wait_for(lambda: not _running, limit)


def reopen() -> None:
    global _closed
    with _changed:
        _closed = False
