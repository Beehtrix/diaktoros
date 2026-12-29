"""Lines of production code added and removed between a release range's two ends (#3488).

The loop has no clone, and GitHub's own comparison lists at most 300 files, so both commits are
downloaded whole, as a turn's checkout is (``trusted_fetch``), and git counts the lines between
them. What is production code is the repository's to say: the files ``release_code``'s patterns
match, at either end. A moved file counts what changed in it, as git and GitHub show it. A binary
file has no lines.

Nothing downloaded is run, and no path from the archive is used: each file is written under a
number, in a private directory that is gone when this returns.
"""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
import zlib
from pathlib import Path

from . import config, trusted_fetch

GIT_S = 120.0
_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
_NUMSTAT = ("git", "diff", "--no-index", "--numstat", "--no-ext-diff", "--no-textconv", "-M", "old", "new")


class Unread(Exception):
    """The lines could not be counted; the message says why, with no text from GitHub."""


def changed(loop: dict, old: str, new: str, patterns: list) -> dict:
    """``{added, removed, paths}`` between the commits ``old`` and ``new``, or ``Unread``."""
    if not (trusted_fetch._SHA.match(old) and trusted_fetch._SHA.match(new)):
        raise Unread("a commit at an end of the range is not known")
    numbers: dict = {}
    try:
        with tempfile.TemporaryDirectory(prefix="diaktoros-release-") as tmp:
            for side, commit in (("old", old), ("new", new)):
                (Path(tmp) / side).mkdir()
                _write(trusted_fetch._fetch_tarball(loop, loop["repo"], loop.get("read_token"), commit,
                                                    trusted_fetch._MAX_BYTES),
                       patterns, Path(tmp) / side, numbers)
            if not numbers:
                raise Unread("no file matches release_code at either end")
            said = subprocess.run(_NUMSTAT, cwd=tmp, env=_ENV, capture_output=True, text=True,
                                  timeout=GIT_S, stdin=subprocess.DEVNULL)
    except trusted_fetch.FetchDenied as exc:
        raise Unread(str(exc)) from None
    except (OSError, EOFError, tarfile.TarError, zlib.error, subprocess.TimeoutExpired) as exc:
        raise Unread(type(exc).__name__) from None
    if said.returncode not in (0, 1):               # 1: there are differences
        raise Unread("git could not compare the two ends")
    rows = [line.split("\t")[:2] for line in said.stdout.splitlines()]
    return {"added": sum(int(a) for a, _r in rows if a != "-"),
            "removed": sum(int(r) for _a, r in rows if r != "-"), "paths": list(patterns)}


def _write(archive: bytes, patterns: list, into: Path, numbers: dict) -> None:
    """The regular files of ``archive`` that ``patterns`` match, each under its path's number,
    the same at both ends. GitHub puts every member in one directory, which is no part of the
    path. What the archive unpacks to is bounded as the download is."""
    room = trusted_fetch._MAX_BYTES
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            room -= member.size
            if room < 0:
                raise Unread("the repository is larger than is read")
            path = member.name.partition("/")[2]
            if member.isfile() and config.path_hits(patterns, [path]):
                target = into / str(numbers.setdefault(path, len(numbers)))
                with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                    out.write(tar.extractfile(member).read())
