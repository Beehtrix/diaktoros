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

A tar member cannot expand past the size its header states (``tarfile`` reads exactly that
many bytes), so the headers are asked before anything is expanded; only what follows the last
member has to be counted as it is read (``stream``).
"""
from __future__ import annotations

import gzip
import json
import pathlib
import tarfile

MIB, GIB = 1 << 20, 1 << 30
MANIFEST_MAX = 256 * MIB
FILES_MAX = 1_000_000
MEMBER_MAX = 16 * GIB
TOTAL_MAX = 64 * GIB
LOOP_FILE_MAX = MIB


def size(count: int) -> str:
    """``count`` bytes as a person reads it, with the exact figure."""
    for unit, name in ((GIB, "GiB"), (MIB, "MiB"), (1024, "KiB")):
        if count >= unit:
            return f"{count / unit:.1f} {name} ({count} bytes)"
    return f"{count} bytes"


def within(what: str, found: int, limit: int) -> None:
    """Raise ``BackupError`` naming ``what``, its size and the limit it is over."""
    from . import backup
    if found > limit:
        raise backup.BackupError(f"{what} is {size(found)}, over the limit of {size(limit)}")


def manifest(tar: tarfile.TarFile, archive: pathlib.Path):
    """The archive's manifest, parsed: read only when it is no larger than ``MANIFEST_MAX``,
    and refused when it names more than ``FILES_MAX`` files."""
    from . import backup
    member = tar.getmember(backup.MANIFEST)
    within(f"{archive}: its manifest", member.size, MANIFEST_MAX)
    found = json.load(tar.extractfile(member))
    files = found.get("files") if isinstance(found, dict) else None
    if isinstance(files, list) and len(files) > FILES_MAX:
        raise backup.BackupError(f"{archive}: its manifest names {len(files)} files, over the "
                                 f"limit of {FILES_MAX}")
    return found


def members(tar: tarfile.TarFile, manifest: dict) -> None:
    """Refuse an archive that would expand too far, from its headers, before one byte is
    expanded: any one member the manifest names over ``MEMBER_MAX``, or all of them over
    ``TOTAL_MAX``. Each member counts once, however often it is named. A member that is
    missing or no regular file is the caller's to report. The archive is not named: a restore
    reads a private copy, and the caller says which archive it is."""
    sizes: dict[str, int] = {}
    for entry in manifest["files"]:
        try:
            member = tar.getmember(entry["member"])
        except KeyError:
            continue
        if member.isfile():
            within(f"{entry['path']}: member {entry['member']}", member.size, MEMBER_MAX)
            sizes[member.name] = member.size
    within("what the archive expands to", sum(sizes.values()), TOTAL_MAX)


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
