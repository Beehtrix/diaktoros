"""How a backup looks at the files it is about to archive: nothing it cannot see is taken for
absent, and every name it takes is stored with its bytes.

``Path.rglob`` and ``Path.is_file`` answer "nothing there" for a directory that cannot be listed
and a file that cannot be examined, so a state subtree without permission was left out of the
archive without a word, and the archive verified (#3538). Here the same questions raise
``error`` (the caller's ``BackupError``), and only an entry that is really gone is passed over.
"""
from __future__ import annotations

import errno
import os
import pathlib
import stat
import tarfile

# The host's own files and directories (keys of ``config.HOST_FILES``) an archive holds, beside
# the loop files, each loop's state directory and the ledger. The host notice destination and its
# state were left out, so a restore came back with "not set" (#3540).
HOST_FILES = ("runtime", "pacing", "host_notice")
HOST_DIRS = ("gate_failures", "host_notice_state")


def kind(path: pathlib.Path, error) -> int | None:
    """``path``'s own mode (a symlink's, not its target's); None when it is not there. Anything
    else that keeps it from being examined raises ``error``."""
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise error(f"cannot read {path}: {exc.strerror or exc}") from exc


def entries(root: pathlib.Path, error) -> list[pathlib.Path]:
    """Every entry under directory ``root`` that is not a directory, sorted. A directory that
    cannot be listed, or an entry that cannot be examined, raises ``error``; one gone by its turn
    was cleaned up, and is passed over. A symlinked directory is not entered.

    Each entry is told from a directory by its own ``lstat`` (``kind``). ``os.walk`` asks
    ``DirEntry.is_dir()`` and takes an error there for "a file", so a directory it could not
    examine lost its whole subtree without a word."""
    found: list[pathlib.Path] = []

    def walk(folder: pathlib.Path) -> None:
        try:
            with os.scandir(folder) as listing:
                names = [entry.name for entry in listing]
        except FileNotFoundError:
            return
        except OSError as exc:
            raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc
        for name in names:
            mode = kind(folder / name, error)
            if mode is not None and stat.S_ISDIR(mode):
                walk(folder / name)
            elif mode is not None:
                found.append(folder / name)
    walk(root)
    return sorted(found)


def add(tar: tarfile.TarFile, source, member: str) -> None:
    """Add regular file ``source`` to ``tar`` as ``member``, with its bytes.

    The file is opened once, without following a symlink, and the member's size and bytes are that
    open file's: a name replaced between the listing and the read is never followed to another
    file (a symlink there is an ``OSError``). ``tarfile`` stores a second name of a file it has
    already taken as a link to the first; verify and restore take regular members only, so each
    name is stored whole (#3539)."""
    def opener(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(source, "rb", opener=opener) as handle:
        info = tar.gettarinfo(arcname=member, fileobj=handle)
        if info.islnk():
            info.type, info.linkname = tarfile.REGTYPE, ""
            info.size = os.fstat(handle.fileno()).st_size
        if not info.isreg():
            raise OSError(errno.EINVAL, "not a regular file", str(source))
        tar.addfile(info, handle)
