"""``hermes dk history --since DATE --out DIR``: every merged PR the loop worked on since a date,
one file each, from the same ``history.collect`` as ``--pr N``. For publishing several cycles at
once (the site's run viewer, #1749) instead of one PR at a time.

The PRs are the ones the run ledger has a turn for since the date. Each is collected whole (its
turns before the date included) and written only when GitHub says it merged; with ``--offline``
the merge cannot be read, so a PR is written whether it merged or not and the listing says so.
A write that fails stops the export there, keeping the files before it. Nothing is written
outside ``DIR``; a file of the same name is replaced whole (``util.atomic_write``): a write that
fails before the rename leaves it as it was, and only a failed sync of ``DIR`` comes after the
rename, with the new file already in place (#3238). With no PR turn in the window, ``DIR`` is
not made: a temporary file opened (and removed at once) in it or its nearest existing parent shows
whether it could be. A PR with a turn there makes it, even one then skipped as not merged (#2494).
"""
from __future__ import annotations

import errno
import json
import os
import secrets
import sqlite3
import stat
import tempfile
from functools import partial
from pathlib import Path

from . import history, history_render, util
from .run_supervisor import ISSUE_SEATS, views

_SUFFIX = {"json": "json", "markdown": "md", "text": "txt"}
_ACL = "system.posix_acl_access"    # the Linux xattr a file's POSIX ACL is kept in
NO_LEDGER = "no run ledger"         # an empty window; every other gap is an unreadable ledger


def prs_since(db: Path, repo: str, since: float) -> tuple[list[int], str]:
    """``(PR numbers with a turn since `since`, oldest first; a gap or "")``. Read-only. The issue
    seats' rows are keyed by issue number, so they are left out, as ``views.closed_history``
    leaves them out (#2179). Only an absent ledger is ``NO_LEDGER``: a directory or other
    non-file at its path is unreadable, never an empty window (#2181)."""
    try:
        con = views.read_only_connect(db)
    except sqlite3.Error as exc:
        return [], f"the run ledger is unreadable ({type(exc).__name__})"
    if con is None:     # nothing at the path is an empty window; a directory there is not
        return [], (f"the run ledger is not a file ({db})" if os.path.lexists(db) else NO_LEDGER)
    try:
        seats = ",".join("?" * len(ISSUE_SEATS))
        rows = con.execute("SELECT pr, MIN(created) AS first FROM runs WHERE repo=? AND "
                           f"created>=? AND pr IS NOT NULL AND seat NOT IN ({seats}) "
                           "GROUP BY pr ORDER BY first, pr",
                           (repo, since, *ISSUE_SEATS)).fetchall()
    except sqlite3.Error as exc:
        return [], f"the run ledger's runs are unreadable ({type(exc).__name__})"
    finally:
        con.close()
    return [int(row[0]) for row in rows], ""


def render(data: dict, fmt: str) -> str:
    """One cycle in ``fmt``, exactly as ``--pr N --format fmt`` prints it."""
    if fmt == "json":
        body = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
    else:
        body = history_render.markdown(data) if fmt == "markdown" else history_render.text(data)
    return body + "\n"         # the newline print adds, in every format (#2174)


def export(loop: dict, db: Path, since: float, out: Path, fmt: str, offline: bool,
           redact) -> dict:
    """Write each merged cycle to ``out/pr-N.<suffix>``. Returns ``{written, skipped, failed,
    gap, unreadable}``: ``written`` as ``[{pr, file}]``, ``skipped`` as ``[{pr, why}]`` (not
    merged, its state), ``failed`` as ``{pr, file, why}`` when a write failed, which stops the
    export there with the files before it kept (#2200); ``unreadable`` when the ledger could not
    be read, so nothing is known of the window (#2181). A ``DIR`` that cannot be made raises
    ``OSError``."""
    numbers, gap = prs_since(db, loop["repo"], since)
    result: dict = {"written": [], "skipped": [], "failed": None, "gap": gap,
                    "unreadable": gap not in ("", NO_LEDGER)}
    if not numbers:
        _probe(out)         # an unwritable DIR refuses even with no PR in the window (#2204)
        return result
    _make(out)
    for number in numbers:
        data = history.collect(loop, db, number, offline, redact)
        if not offline and not data["merged"]:
            result["skipped"].append({"pr": number, "why": data["state"] or "state unknown"})
            continue
        name = f"pr-{number}.{_SUFFIX[fmt]}"
        try:
            util.atomic_write(out / name, render(data, fmt), permit=partial(_permit, out / name))
        except OSError as exc:
            result["failed"] = {"pr": number, "file": name,
                                "why": exc.strerror or type(exc).__name__}
            break
        result["written"].append({"pr": number, "file": name})
    return result


def _permit(path: Path, fd: int) -> None:
    """Give ``fd``, the empty temp file about to become ``path``, the permissions writing ``path``
    directly would have left: those of the file it replaces, else those of a new file there.
    Exports are for publishing, so not ``atomic_write``'s private default (#3238). A link is
    replaced, not followed, so its target's permissions don't count."""
    try:
        old = path.lstat()
    except FileNotFoundError:
        old = None
    if old is None or not stat.S_ISREG(old.st_mode):
        os.fchmod(fd, _new_file_mode(path))
        return
    _copy_acl(path, fd)
    mode, new = stat.S_IMODE(old.st_mode), os.fstat(fd)
    if new.st_uid != old.st_uid:        # a set-ID bit must not come to name another owner
        mode &= ~stat.S_ISUID
    if new.st_gid != old.st_gid:
        mode &= ~stat.S_ISGID
    os.fchmod(fd, mode)


def _new_file_mode(path: Path) -> int:
    """The mode a plain ``open`` gives a new file beside ``path``. Only making one tells: a default
    ACL on the directory takes the umask's place. The empty file made for it is removed at once."""
    probe = path.with_name(f".{path.name}.{secrets.token_hex(4)}{util.TEMP_SUFFIX}")
    fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o666)
    try:
        return stat.S_IMODE(os.fstat(fd).st_mode)
    finally:
        os.close(fd)
        os.unlink(probe)


def _copy_acl(path: Path, fd: int) -> None:
    """Give ``fd`` the POSIX access ACL of ``path``, or none when it has none. Under an ACL the
    mode's group bits are its mask, so the mode alone would open the file to the owning group; and
    one inherited from the directory may name users the old file kept out. Linux only."""
    if not hasattr(os, "getxattr"):
        return
    absent = (errno.ENODATA, errno.ENOTSUP)         # no ACL, or a filesystem without them
    try:
        acl = os.getxattr(path, _ACL, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in absent:
            raise
        acl = None
    if acl is not None:
        os.setxattr(fd, _ACL, acl)
        return
    try:
        os.removexattr(fd, _ACL)
    except OSError as exc:
        if exc.errno not in absent:
            raise


def _make(out: Path) -> None:
    """Make ``out`` and its missing parents, as every export with a PR to write does. An ``out``
    that is a file is "Not a directory", as a parent that is a file is, so the refusal reads the
    same as ``_probe``'s (#2251)."""
    try:
        out.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(out)) from None


def _probe(out: Path) -> None:
    """Raise the OSError ``_make`` and a write would raise for ``out``, creating and removing no
    directory, so it can never touch one another process makes (#2489 review): its nearest
    existing part must be a directory, and a nameless temporary file must open there. That write
    is what catches a read-only filesystem the permission bits don't show (#2252). A link to
    nothing counts as existing, as ``mkdir`` finds it, so it is "Not a directory" here too (#2493)."""
    for part in (out, *out.parents):
        if os.path.lexists(part):
            if not part.is_dir():
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(part))
            with tempfile.TemporaryFile(dir=part) as probe:
                probe.write(b"\n")
            return


def listing(result: dict, out: Path, offline: bool) -> str:
    """What was written and what was left out, for the terminal."""
    lines = [f"gap: {result['gap']}"] if result["gap"] else []
    for row in result["written"]:
        lines.append(f"wrote {row['file']} (#{row['pr']})")
    for row in result["skipped"]:
        lines.append(f"skipped #{row['pr']}: not merged ({row['why']})")
    failed = result.get("failed")
    if failed:                                  # #2213: true with none written before it too
        kept = "the files above were kept" if result["written"] else "none was written before it"
        lines.append(f"could not write {failed['file']} (#{failed['pr']}): {failed['why']}; "
                     f"stopped there, so this export is partial ({kept})")
    if offline and result["written"]:
        lines.append("--offline: merge state not read, so a PR was written whether it merged or "
                     "not" + (" (up to the failure above)" if failed else ""))   # #2229
    if result["written"] or failed:
        lines.append(f"{len(result['written'])} cycle(s) written to {out}")
    elif result.get("unreadable"):         # #2181: the window is unknown, not empty
        lines.append("the run ledger could not be read, so the window is unknown: nothing written")
    else:
        lines.append("no merged PR with a turn in that window: nothing written")
    return "\n".join(lines)


def exit_code(result: dict) -> int:
    """2 for a partial export (#2200) or an unreadable ledger (#2181), so a publishing job can
    tell either from an empty window; else 0."""
    return 2 if result["failed"] or result.get("unreadable") else 0
