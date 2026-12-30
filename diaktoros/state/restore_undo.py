"""How a ``hermes dk restore`` puts a file in place and takes a failed one back (#1049, #3535).

Each step refuses or preserves a file that another program made at a target meanwhile: a name is
only ever given with a hard link, which refuses one that is taken, and what is taken away is
moved aside and looked at before it goes. ``backup`` stages the files and keeps the journal.
"""
from __future__ import annotations

import contextlib
import os
import pathlib

from .restore_checks import as_found, require_same, written_meanwhile

FOREIGN = "another program wrote it"

BLANK = (100, 32, 136, 28)     # the headers of a ledger, its ``-wal``, ``-shm`` and ``-journal``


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


def require_untouched(undo: list, staged: list, found: dict | None, blanked=()) -> None:
    """Raise unless each file that was set aside is still as ``found``, but for the ``blanked``: a
    program that had it open can write to it there. The rollback then puts it back, with what was
    written."""
    targets = {target for _, target, _ in staged}
    for path, aside in undo:
        if aside and aside not in blanked and path in (found or ()):
            require_same(path, aside, found, wal=path not in targets)


def blank_ledger(undo: list, staged: list, found: dict | None, blanked: dict) -> None:
    """Blank the headers of the ledger that ``undo`` ends with, and of its sidecars: SQLite then
    refuses every connection from before the restore ("file is not a database"). One could
    otherwise commit to the deleted ledger, or write its old pages into the restored one, whose
    ``-wal`` it finds by name (#3833). ``blanked`` keeps the bytes, for ``roll_back``. Raises if the
    ledger is not as ``found``, or if a commit reached its ``-wal`` before all were blank (#3838)."""
    asides = [aside for _, aside in undo[-4:]]
    was = asides[1].read_bytes() if asides[1] else None
    require_untouched(undo, staged, found)
    for aside, size in zip(asides, BLANK, strict=True):
        if aside:
            with contextlib.suppress(PermissionError), aside.open("r+b") as file:
                blanked[aside] = file.read(size)
                file.seek(0)
                file.write(bytes(len(blanked[aside])))
    if was is not None:
        now = asides[1].read_bytes()
        if asides[1] in blanked:
            blanked[asides[1]] += now[32:]     # all of it: a program can still empty it
        if now[32:] != was[32:]:
            raise written_meanwhile(undo[-4][0])


def _unblank(asides: list, blanked: dict) -> str:
    """Write back what ``blank_ledger`` kept, or say why that failed: a ledger whose header is
    still blank is not put back. A header a commit has written since stays. The ``-wal`` is before
    the ledger's header: no program can write until that is back, and a commit would start a blank
    ``-wal`` over. The ``-shm`` is left blank, and SQLite rebuilds it: what it holds, a program that
    only read may have made from the blank ``-wal``."""
    try:
        for at in (1, 2, 1, 0, 3) if blanked and len(asides) == 4 else ():
            kept = blanked.get(asides[at])
            if not kept:
                continue
            with asides[at].open("r+b") as file:
                now = file.read(len(kept))
                file.seek(0)
                if at == 2:
                    file.write(bytes(len(kept)))
                elif not any(now[:BLANK[at]]):
                    if len(now) == len(kept):
                        file.write(kept[:BLANK[at]])
                    elif not any(asides[0].read_bytes()[:BLANK[0]]):
                        file.write(kept)       # emptied while it was blank, not into the ledger
    except OSError as exc:
        from . import backup  # noqa: PLC0415 - it imports this module
        return (f"{exc}; its header is blank now, and the newest pre-restore backup in "
                f"{backup.backups_dir()} holds its rows")
    return ""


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
              staged: list[tuple[pathlib.Path, pathlib.Path, bool]], made: dict,
              blanked: dict | None = None) -> list[str]:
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
        why = _unblank([aside for _, aside in moved], blanked or {})
        try:
            why = why or ("" if _take_out(tmp, target, made[tmp], sides) else FOREIGN)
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
