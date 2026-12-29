"""How a ``hermes dk restore`` puts a file in place and takes a failed one back (#1049, #3535).

Each step refuses or preserves a file that another program made at a target meanwhile: a name is
only ever given with a hard link, which refuses one that is taken, and what is taken away is
moved aside and looked at before it goes. ``backup`` stages the files and keeps the journal.
"""
from __future__ import annotations

import contextlib
import os
import pathlib

from .restore_checks import as_found, written_meanwhile

FOREIGN = "another program wrote it"


def require_links(staged: list[tuple[pathlib.Path, pathlib.Path, bool]]) -> None:
    """Fail, before any live file is moved, where a staged file or the live one it replaces
    cannot be hard linked: the restore could not go in, or the original not go back."""
    for tmp, target, _ in staged:
        probe = target.with_name(f".restore-link-{os.getpid()}")
        for path in (tmp, target):
            with contextlib.suppress(FileNotFoundError, FileExistsError):
                _link(path, probe)
                probe.unlink()


def _link(path: pathlib.Path, new: pathlib.Path) -> None:
    os.link(path, new, follow_symlinks=False)


def put_new(staged: pathlib.Path, target: pathlib.Path) -> None:
    """Give the ``staged`` file the name ``target`` as well; unlike a rename this refuses a file
    that is there, so one made after every check is not overwritten either."""
    try:
        _link(staged, target)
    except FileExistsError:
        raise written_meanwhile(target) from None


def _take_out(tmp: pathlib.Path, target: pathlib.Path) -> bool:
    """Remove the restored file (``tmp`` is its other name) from ``target``: True when it, or
    nothing, was there. Another program's file goes back, and the answer is False. It is moved to
    ``tmp`` first, so what is looked at is what is removed."""
    ours = as_found(tmp)
    tmp.unlink()
    try:
        os.rename(target, tmp)
    except FileNotFoundError:
        return True
    if as_found(tmp) == ours:
        return True
    _link(tmp, target)
    return False


def roll_back(undo: list[tuple[pathlib.Path, pathlib.Path | None]],
              staged: list[tuple[pathlib.Path, pathlib.Path, bool]]) -> list[str]:
    """Undo ``backup._swap_in``'s journal, newest target first: each displaced file goes back,
    each target that did not exist before is removed. Another program's file at a target stays,
    and so does the ledger's ``-wal`` beside it. Returns what could not be put back, as text; a
    ``staged`` file that now holds the only copy of something is named there and taken off the
    list, so its caller does not remove it."""
    left, groups, at = [], [], 0
    for entry in staged[:]:
        size = 4 if entry[2] else 1            # a target, and a ledger's three sidecars
        groups.append((entry, undo[at:at + size]))
        at += size
    for entry, moved in reversed([group for group in groups if group[1]]):
        tmp, target, _ = entry
        try:
            why = "" if _take_out(tmp, target) else FOREIGN
        except OSError as exc:
            why = str(exc)
            if os.path.lexists(tmp):
                staged.remove(entry)
                why += f"; what was there is at {tmp}"
        for path, aside in moved:
            problem = why
            try:
                if not why and path != target:
                    path.unlink(missing_ok=True)      # made for the restored ledger, now gone
                if not why and aside:
                    _link(aside, path)
                    aside.unlink()
            except OSError as exc:
                problem = str(exc)
            if problem and aside:
                left.append(f"{path} ({problem}; the original is at {aside})")
            elif problem and why != FOREIGN:
                left.append(f"{path} ({problem})")
    return left
