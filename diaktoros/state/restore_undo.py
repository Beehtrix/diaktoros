"""How a ``hermes dk restore`` puts a file in place and takes a failed one back (#1049, #3535).

Each step refuses or preserves a file that another program made at a target meanwhile: a name is
only ever given with a hard link, which refuses one that is taken, and what is taken away is
moved aside and looked at before it goes. ``backup`` stages the files and keeps the journal.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib

from .restore_checks import as_found, require_same, written_meanwhile

FOREIGN = "another program wrote it"


def hold_ledger(target: pathlib.Path) -> int | None:
    """Lock the live ledger at ``target`` until the descriptor returned is closed, or None when
    there is none. A program that has it open in WAL mode can commit to it after it was moved
    aside, where the row would be lost, so that refuses the restore; SQLite itself fails the
    writes of every other connection to a file that moved. The bytes are those SQLite's readers
    share for as long as they have a WAL ledger open."""
    from . import backup
    try:
        fd = os.open(target, os.O_RDWR | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)
    except BaseException as exc:
        os.close(fd)
        if not isinstance(exc, (BlockingIOError, PermissionError)):
            raise
        raise backup.BackupError(f"another program has {target} open; close it, then run restore "
                                 "again") from None
    return fd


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


def require_untouched(undo: list, staged: list, found: dict | None) -> None:
    """Raise unless each file that was set aside is still as ``found``: a program that had it open
    can write to it there. The rollback then puts it back, with what was written."""
    targets = {target for _, target, _ in staged}
    for path, aside in undo:
        if aside and path in (found or ()):
            require_same(path, aside, found, wal=path not in targets)


def _take_out(tmp: pathlib.Path, target: pathlib.Path, made: tuple | None,
              sides: list[str]) -> bool:
    """Remove the restored file from ``target``, with a ledger's ``sides`` made since: True when
    it, as it was ``made``, or nothing was there. What another program put there, or wrote to it
    (a ledger's commits are in its ``-wal`` or ``-journal`` first), goes back, and the answer is
    False. All is moved to ``tmp`` and names beside it first, so what is looked at is what is
    removed."""
    tmp.unlink()
    taken = []
    for suffix in ["", *sides]:
        with contextlib.suppress(FileNotFoundError):
            os.rename(f"{target}{suffix}", f"{tmp}{suffix}")
            taken.append(suffix)
    ours = "" not in taken or as_found(tmp) == made
    if not ours or any(os.lstat(f"{tmp}{s}").st_size for s in taken if s in ("-wal", "-journal")):
        for suffix in reversed(taken):         # the ledger last: never seen without its ``-wal``
            _link(pathlib.Path(f"{tmp}{suffix}"), pathlib.Path(f"{target}{suffix}"))
        ours = False
    for suffix in taken:
        os.unlink(f"{tmp}{suffix}")
    return ours


def roll_back(undo: list[tuple[pathlib.Path, pathlib.Path | None]],
              staged: list[tuple[pathlib.Path, pathlib.Path, bool]], made: dict) -> list[str]:
    """Undo ``backup._swap_in``'s journal, newest target first: each displaced file goes back,
    each target that did not exist before is removed. A target another program made, or wrote
    since it was put in place (``made``: each staged file's ``as_found`` before that), stays, and
    so do a ledger's sidecars. Returns what could not be put back, as text; a file that could go
    nowhere is named there with where it is kept, and taken off ``staged``, whose files the caller
    removes."""
    left, groups, at = [], [], 0
    for entry in staged[:]:
        size = 4 if entry[2] else 1            # a target, and a ledger's three sidecars
        groups.append((entry, undo[at:at + size]))
        at += size
    for entry, moved in reversed([group for group in groups if group[1]]):
        tmp, target, _ = entry
        sides = [str(path)[len(str(target)):] for path, _ in moved[1:]]
        try:
            why = "" if _take_out(tmp, target, made[tmp], sides) else FOREIGN
        except OSError as exc:
            staged.remove(entry)
            kept = [f"{tmp}{suffix}" for suffix in ("", *sides) if os.path.lexists(f"{tmp}{suffix}")]
            why = f"{exc}; what was there is at {', '.join(kept)}" if kept else str(exc)
        for path, aside in moved:
            problem = why
            try:
                if not why and aside:
                    _link(aside, path)
                    aside.unlink()
            except OSError as exc:
                problem = str(exc)
            if problem and aside:
                left.append(f"{path} ({problem}; the original is at {aside})")
            elif problem and path == target:
                left.append(f"{path} ({problem})")
    return left
