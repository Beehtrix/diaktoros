"""Where the wizard's review step saves a token the person typed, and how (#2965).

One file per account, ``$HERMES_HOME/keys/<login>-pat``, written once and never over anything.
What is checked is the place as well as the file (#3016 review, F1): a token is a credential
the loop will act with, so it is saved only into a directory that is this user's own and
closed to everyone else, and an existing file is taken as that token only if it is a regular
file of this user's, closed to everyone else, holding exactly it. Anything else is refused with
what to change, and nothing is corrected here: a directory or file someone else could write is
theirs to have changed already.

Every check and the write go through one open handle on the directory, so what was checked is
what is written into, whatever a path is swapped for meanwhile. The loop reads the token by
its path afterwards, so the way to the directory is checked too (``path_safety``): nothing on
it may be replaceable by anyone but this user or root.
"""
from __future__ import annotations

import os
import pathlib
import secrets
import shlex
import stat

from .. import config, path_safety

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SLACK = 16                      # whitespace a token file may carry around its token


def destination(login: str) -> pathlib.Path:
    """Where ``login``'s token is saved. Absolute: the loop reads it by this path from
    wherever it runs, not from the directory the wizard was started in."""
    return pathlib.Path(os.getcwd(), config.home(), "keys", f"{login}-pat")


def _directory(path: pathlib.Path, make: bool) -> tuple[int | None, str]:
    """``(open handle, "")`` on a directory that is safe to hold a token, ``(None, "")`` when
    it is not there and ``make`` is off, else ``(None, why not)``."""
    # The way to it (``path_safety``): the loop reads the token by its path, later, not through
    # this handle. Every directory on it has to be there: one made here would be as the umask
    # leaves it and on the way unchecked (#3016 review, round 6). The directory itself is
    # checked below, harder.
    unsafe = path_safety.way(path.parent)
    if unsafe:
        made = ", and this makes no directory but the last" if unsafe.endswith("is not there") else ""
        return None, (f"a token cannot be saved under {path.parent}, where someone else could "
                      f"swap it for theirs: {unsafe}{made}")
    try:
        if make:                          # this one directory, and never one above it
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass                      # checked below like any that was already there
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:                # a link, a file, or one that cannot be opened
        return None, (f"{path} is not a directory this can use ({exc.strerror or exc}): it "
                      "must be a real directory of your own, not a link")
    info = os.fstat(fd)
    wrong = ""
    if info.st_uid != os.getuid():
        wrong = f"{path} is owned by uid {info.st_uid}, not you ({os.getuid()})"
    elif info.st_mode & 0o077:
        wrong = (f"{path} is mode {info.st_mode & 0o777:03o}: group or other can get into it "
                 f"(chmod 700 {shlex.quote(str(path))})")
    if wrong:
        os.close(fd)
        return None, wrong
    return fd, ""


def _there(fd: int, to: pathlib.Path, value: str) -> str | None:
    """``None`` when no file is at ``to``; "" when the file there is safely this token; else
    why it cannot be used."""
    try:
        held = os.open(to.name, os.O_RDONLY | _NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (f"{to} is already there and is not a file this can use "
                f"({exc.strerror or exc}); nothing was written over it")
    with os.fdopen(held, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            return f"{to} is already there and is not a regular file"
        if info.st_uid != os.getuid():
            return f"{to} is already there, owned by uid {info.st_uid}, not you ({os.getuid()})"
        if info.st_mode & 0o077:
            return (f"{to} is already there with mode {info.st_mode & 0o777:03o}: group or "
                    f"other can read it (chmod 600 {shlex.quote(str(to))}, if it is yours)")
        # The whole file, as the loop will read it (``gh.token`` strips it): a file that only
        # starts with this token is another credential (#3016 review, F3). A longer file is
        # not read further than it takes to know that.
        if file.read(len(value.encode()) + _SLACK + 1).decode("utf-8", "replace").strip() != value \
                or info.st_size > len(value.encode()) + _SLACK:
            return (f"{to} is already there and holds something else. Nothing was written "
                    "over it: move it away, or give the token as a file")
    return ""


def check(value: str, to: pathlib.Path) -> str:
    """Why ``value`` cannot be saved at ``to``, or "": asked before the person is, and nothing
    is created. A directory that is not there yet is fine: ``save`` makes it."""
    fd, wrong = _directory(to.parent, make=False)
    if fd is None:
        return wrong
    try:
        return _there(fd, to, value) or ""
    finally:
        os.close(fd)


def save(value: str, to: pathlib.Path) -> str:
    """Save ``value`` at ``to``, mode 0600. "" when it is there (now, or already and safely
    the same token), else what stopped it; never written over a file that is there."""
    return write(value, to)[0]


def write(value: str, to: pathlib.Path) -> tuple[str, bool]:
    """``save``, and whether this call made the file: ``("", True)`` only when its own
    exclusive create did. A file that was already there holding the same token is ``("",
    False)``, whoever wrote it and however lately: a caller that deletes what it wrote must not
    take another writer's file for its own (#3498)."""
    fd, wrong = _directory(to.parent, make=True)
    if fd is None:
        return wrong or f"could not make {to.parent}", False
    try:
        there = _there(fd, to, value)
        if there is not None:
            return there, False
        try:
            new = os.open(to.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600,
                          dir_fd=fd)
        except OSError as exc:            # it appeared since the look above: not written over
            return f"could not write {to}: {exc.strerror or exc}", False
        made = os.fstat(new)
        try:
            with os.fdopen(new, "w") as out:
                out.write(value + "\n")
                out.flush()
                os.fsync(out.fileno())
        except BaseException as exc:      # a full disk, Ctrl-C: no half-written token is left
            kept = _unmake(fd, to, made)
            if not isinstance(exc, OSError):
                if kept:
                    print(kept)
                raise
            return f"could not write {to}: {exc.strerror or exc}" + (f". {kept}" if kept else ""), False
        return "", True
    finally:
        os.close(fd)


def _unmake(fd: int, to: pathlib.Path, made: os.stat_result) -> str:
    """Take back the file ``write`` has just made and could not finish: it is this call's own,
    whatever it holds so far. "" when it is gone, else that it is still there. Only the very
    file that was made is unlinked: a name that now leads elsewhere is left."""
    try:
        now = os.stat(to.name, dir_fd=fd, follow_symlinks=False)
        if (now.st_dev, now.st_ino) == (made.st_dev, made.st_ino):
            os.unlink(to.name, dir_fd=fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return (f"A token file that could not be finished is still at {to} "
                f"({exc.strerror or exc}): delete it")
    return ""


def remove(value: str, to: pathlib.Path) -> str:
    """Delete the token file at ``to`` if it holds exactly ``value``; "" when it is gone, else
    why something is still there. Never deletes anything else, whatever is done to the name
    meanwhile (#3498).

    A look and then an unlink by name could delete a file put there in between. So the file is
    first moved aside under a name of this call's own, which takes whatever the name held at
    that one instant; it is checked there, as ``save`` checks one (a regular file of this
    user's, closed to others, holding exactly the token), and only then unlinked. Anything else
    is put back, by a link that writes over nothing: if another file has taken the name by
    then, what was moved stays aside and is named."""
    fd, wrong = _directory(to.parent, make=False)
    if fd is None:
        return wrong and f"the token saved at {to} was not deleted: {wrong}"
    aside = to.with_name(f".{to.name}.{secrets.token_hex(8)}.removing")
    try:
        try:
            os.rename(to.name, aside.name, src_dir_fd=fd, dst_dir_fd=fd)
        except FileNotFoundError:
            return ""
        if _there(fd, aside, value) == "":
            os.unlink(aside.name, dir_fd=fd)
            return ""
        try:
            os.link(aside.name, to.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except OSError:
            return (f"{to} did not hold the token this run saved, and another file took its "
                    f"place while that was checked. Nothing was deleted: what was there is at "
                    f"{aside}")
        os.unlink(aside.name, dir_fd=fd)
        return f"{to} no longer holds the token this run saved, so it was left"
    except OSError as exc:
        return f"the token saved at {to} was not deleted ({exc.strerror or exc}): delete that file"
    finally:
        os.close(fd)
