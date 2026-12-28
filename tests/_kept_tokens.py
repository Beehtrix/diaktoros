"""A stand-in for the part of Hermes that keeps this plugin's GitHub tokens (#3514).

It is Hermes's side of ``diaktoros/token_store.py`` and no more: one declared name, saved and
deleted through the plugin's context and read back through ``get_secret``. What a real Hermes does
with it is ``test_token_store.RealHermes``."""
from __future__ import annotations

import json
import pathlib
from unittest import mock

from diaktoros import token_store


class Hermes:
    def __init__(self, tokens: dict | None = None):
        self.secret = json.dumps(tokens) if tokens else ""
        self.refuses = ""                    # what it says instead of saving
        self.breaks = 0                      # how many of the next writes land and then fail

    @property
    def tokens(self) -> dict:
        return json.loads(self.secret or "{}")

    def set_declared_secret(self, name: str, value: str) -> None:
        assert name == token_store.SECRET, name
        if self.refuses:
            raise ValueError(self.refuses)
        self.secret = value
        if self.breaks:
            self.breaks -= 1
            raise OSError("the connection was lost")

    def delete_declared_secret(self, name: str) -> None:
        self.set_declared_secret(name, "")


def install(case, tokens: dict | None = None) -> Hermes:
    """Hermes keeping ``tokens`` for the length of ``case`` (a ``unittest.TestCase``)."""
    hermes = Hermes(tokens)
    for patch in (mock.patch.object(token_store, "_context", lambda: hermes),
                  mock.patch.object(token_store, "_here", lambda: hermes.secret),
                  mock.patch.object(token_store, "_held", {}),
                  mock.patch.object(token_store, "_read", None)):
        patch.start()
        case.addCleanup(patch.stop)
    return hermes


def value(token) -> str:
    """The token a wizard's token stands for, held in memory or in the person's file."""
    held = token_store.held(token)
    return held if held is not None else pathlib.Path(token).read_text(encoding="utf-8").strip()
