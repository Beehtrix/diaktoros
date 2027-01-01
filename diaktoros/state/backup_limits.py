"""How much an archive may hold (#3537).

An archive is input from outside (``restore_checks``). The other checks cover where it may
write; these cover how much: a damaged, hostile or simply pathological archive is refused by
name, with the limit and the size found, before it is expanded. ``backup --verify``, the dry
run and the real restore all ask the same questions, through ``backup.read_manifest``,
``backup.verify`` and the restore's staging.

The limits are ceilings for the absurd, not a budget: well above any real backup. One made
since v0.9.0 holds no caches and is megabytes. One made before holds each loop's ``deps/``,
``isolated-runs/`` and ``ci-cache/``, which reach gigabytes (a workspace build was measured at
8 GiB a loop), and those still restore whole, so they set the scale:

- ``TOTAL_MAX``, 64 GiB: several loops of that size, with room to spare.
- ``MEMBER_MAX``, 16 GiB: twice the largest whole cache measured, for any one file.
- ``FILES_MAX``, a million: a cache of 240 MiB was 7,206 files, so 8 GiB is about a quarter
  of a million, and a few loops of them fit.
- ``MANIFEST_MAX``, 256 MiB: a million entries at some 250 bytes each. It is parsed in memory.
- the decompressed stream (``stream_max``): all of the above at once, with tar's headers and
  padding for every file.
- ``LOOP_FILE_MAX``, 1 MiB: a loop file is a page of JSON (the Desktop page reads no more).
- ``EXTENSION_MAX``, 1 MiB: a tar header that carries a long name or pax fields. A path is a
  few KiB at most, and ``tarfile`` reads such a header whole into memory while it scans.

A tar member cannot expand past the size its header states (``tarfile`` reads exactly that
many bytes), so the headers are asked before anything is expanded; only what follows the last
member has to be counted as it is read (``stream``). The headers themselves are bounded as
``tarfile`` scans them (``opened``), which it does before the first member can be looked up.
A restore writes a member once for every path that names it, so that is how it is counted.
"""
from __future__ import annotations

import gzip
import json
import os
import pathlib
import tarfile

from .. import config

MIB, GIB = 1 << 20, 1 << 30
MANIFEST_MAX = 256 * MIB
FILES_MAX = 1_000_000
MEMBER_MAX = 16 * GIB
TOTAL_MAX = 64 * GIB
LOOP_FILE_MAX = MIB
EXTENSION_MAX = MIB
_EXTENSIONS = (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE,
               tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE)


def size(count: int) -> str:
    """``count`` bytes as a person reads it, with the exact figure."""
    for unit, name in ((GIB, "GiB"), (MIB, "MiB"), (1024, "KiB")):
        if count >= unit:
            return f"{count / unit:.1f} {name} ({count} bytes)"
    return f"{count} bytes"


def within(what: str, found: int, limit: int) -> None:
    """Raise ``BackupError`` naming ``what``, its size and the limit it is over. A size below
    zero is refused too: a pax header can state one, and it would be taken off a total."""
    from . import backup
    if found < 0:
        raise backup.BackupError(f"{what} states a size below zero ({found} bytes)")
    if found > limit:
        raise backup.BackupError(f"{what} is {size(found)}, over the limit of {size(limit)}")


def opened(archive: pathlib.Path) -> tarfile.TarFile:
    """``archive`` opened for reading, with its headers bounded as ``tarfile`` scans them
    (#4092): a header that carries a long name or pax fields no larger than ``EXTENSION_MAX``
    (it is read whole into memory), and no more headers than ``FILES_MAX`` files can have, each
    with one such header of its own.

    ``TarInfo._proc_member`` is what ``tarfile`` calls for every header once it is decoded and
    before anything it announces is read. It is not public, and no public hook comes that
    early (``frombuf`` is passed over by newer versions); the tests fail on a Python where it
    is no longer called."""
    from . import backup
    headers = 0

    class Bounded(tarfile.TarInfo):
        def _proc_member(self, tar):
            nonlocal headers
            headers += 1
            if headers > 2 * FILES_MAX + 16:
                raise backup.BackupError(f"{archive} has more than {2 * FILES_MAX + 16} headers: "
                                         f"over the limit of {FILES_MAX} files")
            if self.type in _EXTENSIONS:
                within(f"{archive}: a header that carries a name", self.size, EXTENSION_MAX)
            return super()._proc_member(tar)
    return tarfile.open(archive, "r:gz", tarinfo=Bounded)


def names(tar: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    """Every member of ``tar`` by its name, the last of a name as ``getmember`` has it. One
    map for a whole pass: ``getmember`` searches the list each time it is asked (#4093)."""
    return {member.name: member for member in tar.getmembers()}


def regular(index: dict, name: str, what: str, limit: int) -> tarfile.TarInfo:
    """Member ``name``, which is a regular file no larger than ``limit``: the only kind that is
    read into memory. A link states no size of its own, and reading it reads what it points
    to, whatever that holds. ``KeyError`` when the archive has no such member."""
    from . import backup
    member = index[name]
    if not member.isfile():
        raise backup.BackupError(f"{what} is not a regular file in the archive")
    within(what, member.size, limit)
    return member


def manifest(tar: tarfile.TarFile, archive: pathlib.Path):
    """The archive's manifest, parsed: read only when it is a regular file no larger than
    ``MANIFEST_MAX``, and refused when it names more than ``FILES_MAX`` files."""
    from . import backup
    member = regular(names(tar), backup.MANIFEST, f"{archive}: its manifest", MANIFEST_MAX)
    found = json.load(tar.extractfile(member))
    files = found.get("files") if isinstance(found, dict) else None
    if isinstance(files, list) and len(files) > FILES_MAX:
        raise backup.BackupError(f"{archive}: its manifest names {len(files)} files, over the "
                                 f"limit of {FILES_MAX}")
    return found


def loop_files() -> str:
    """The directory whose ``*.json`` are the loop files, as ``loop_file`` compares it."""
    return os.path.realpath(config.config_dir())


def loop_file(path: str, place: str) -> bool:
    """Whether a restore loads ``path`` as a loop file (``restore_checks.archived_loops``)."""
    from . import backup
    return path.endswith(".json") and os.path.dirname(backup._path_key(path)) == place


def members(index: dict, manifest: dict) -> None:
    """Refuse an archive that would expand too far, from its headers, before one byte is
    expanded: a member the manifest names over ``MEMBER_MAX`` (a loop file, over
    ``LOOP_FILE_MAX``), or all that a restore would write over ``TOTAL_MAX``. A member counts
    once for every path that names it, since a restore stages one copy for each. A member that
    is missing or no regular file is the caller's to report. The archive is not named: a
    restore reads a private copy, and the caller says which archive it is."""
    place, total = loop_files(), 0
    for entry in manifest["files"]:
        member = index.get(entry["member"])
        if member is None or not member.isfile():
            continue
        limit = LOOP_FILE_MAX if loop_file(entry["path"], place) else MEMBER_MAX
        within(f"{entry['path']}: member {entry['member']}", member.size, limit)
        total += member.size
        within("what the archive expands to", total, TOTAL_MAX)


def over(archive: pathlib.Path, manifest: dict | None = None) -> str | None:
    """Why a restore would refuse ``archive`` for its size, or None (#4094): asked of an
    archive this host has just written, so the operator hears of it then and not when the
    backup is needed. ``manifest`` when the caller has read it already."""
    from . import backup
    try:
        with opened(archive) as tar:
            members(names(tar), manifest or backup.read_manifest(archive))
    except backup.BackupError as exc:
        return str(exc)
    return None


def stream_max() -> int:
    """The most a whole decompressed stream may be: every limit at once, and two kibibytes a
    file for tar's header, padding and any extended header."""
    return TOTAL_MAX + MANIFEST_MAX + 2048 * FILES_MAX + MIB


def stream(archive: pathlib.Path) -> None:
    """Decompress the whole gzip stream of ``archive`` and throw the bytes away, stopping with a
    ``BackupError`` once it is past ``stream_max``.

    ``tarfile`` stops at the tar's own end-of-archive blocks, so the gzip trailer (CRC32 and
    length) is never read by it: an archive cut or damaged after its last member still lists and
    extracts, and whatever follows that member is never counted. Reading to the end is what
    makes ``gzip`` check that trailer. Raises ``EOFError`` (stream cut short),
    ``gzip.BadGzipFile`` (an ``OSError``: bad CRC, length or header) or ``zlib.error`` (corrupt
    deflate data)."""
    read = 0
    with gzip.open(archive, "rb") as source:
        while chunk := source.read(MIB):
            read += len(chunk)
            within("the archive's decompressed stream", read, stream_max())
