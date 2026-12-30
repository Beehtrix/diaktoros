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

# Where SQLite locks a ledger, and a ``-shm``, to write, checkpoint or recover: (which, how, at,
# length). The shared one is where each reader has one: it refuses only a program that wants all
# of it, as in the exclusive locking mode, which has no use for the ``-shm`` (#3892).
WRITE_LOCKS = ((0, fcntl.LOCK_EX, 0x40000001, 1), (0, fcntl.LOCK_SH, 0x40000002, 510),
               (2, fcntl.LOCK_EX, 120, 3))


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
    refuses a connection from before the restore ("file is not a database"). It could otherwise
    commit to the deleted ledger, or write its old pages into the restored one, whose ``-wal`` it
    finds by name (#3833); one that had read nothing yet still can, once that ``-wal`` holds page 1
    (#3842). ``blanked`` keeps each file, open, and the bytes, for ``roll_back``. SQLite's own
    write locks are held on them from before the last look until the caller closes them, so no
    other program changes the ledger meanwhile (#3838). To open and close one again would drop its
    lock. Raises if one is writing now, or did since it was ``found``."""
    asides = [aside for _, aside in undo[-4:]]
    for aside in filter(None, asides):
        with contextlib.suppress(PermissionError):
            blanked[aside] = aside.open("r+b", buffering=0), b""
    for which, how, at, length in WRITE_LOCKS:
        if asides[which] in blanked:
            try:
                fcntl.lockf(blanked[asides[which]][0], how | fcntl.LOCK_NB, length, at)
            except (BlockingIOError, PermissionError):
                from . import backup  # noqa: PLC0415 - it imports this module
                raise backup.BackupError(f"another program has {undo[-4][0]} locked; run restore "
                                         "again when it is done, or closed") from None
    require_untouched(undo, staged, found)
    for aside in filter(blanked.get, asides):
        file = blanked[aside][0]
        blanked[aside] = file, file.read(136)  # the longest of their headers, the ``-shm``'s
        file.seek(0)
        file.write(bytes(len(blanked[aside][1])))


def _unblank(asides: list, blanked: dict) -> str:
    """Write back what ``blank_ledger`` kept, or say why that failed: a ledger whose header is
    still blank is not put back."""
    try:
        for aside in filter(blanked.get, asides):
            file, kept = blanked[aside]
            file.seek(0)
            file.write(kept)
    except OSError as exc:
        from . import backup  # noqa: PLC0415 - it imports this module
        return (f"{exc}; one of the ledger's files may have a blank header now, and the newest "
                f"pre-restore backup in {backup.backups_dir()} holds its rows")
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
