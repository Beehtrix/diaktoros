"""How a backup looks at the files it is about to archive: nothing it cannot see is taken for
absent, and every name it takes is stored with its bytes.

``Path.rglob`` and ``Path.is_file`` answer "nothing there" for a directory that cannot be listed
and a file that cannot be examined, so a state subtree without permission was left out of the
archive without a word, and the archive verified (#3538). Here the same questions raise
``error`` (the caller's ``BackupError``), and only an entry that is really gone is passed over.
"""
from __future__ import annotations

import os
import pathlib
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
    cannot be listed raises ``error``; one gone by its turn was cleaned up, and is passed over.
    A symlinked directory is not entered."""
    def refuse(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise error(f"cannot read {exc.filename}: {exc.strerror or exc}") from exc
    return sorted(pathlib.Path(folder, name)
                  for folder, _dirs, names in os.walk(root, onerror=refuse) for name in names)


def whole(source):
    """A ``tarfile`` filter for adding ``source``: a second name of a file already in the archive
    is stored with its bytes, not as a link to the first. ``tarfile`` writes a hard link for it,
    and verify and restore take regular members only (#3539)."""
    def member(info: tarfile.TarInfo) -> tarfile.TarInfo:
        if info.islnk():
            info.type, info.linkname, info.size = tarfile.REGTYPE, "", os.lstat(source).st_size
        return info
    return member
