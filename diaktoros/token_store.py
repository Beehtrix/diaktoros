"""GitHub tokens Hermes keeps for this plugin, and ones held only while a command runs (#3514).

A loop's ``tokens`` maps each login to where its token is: a file of the person's own, or the
word ``hermes``. Hermes then keeps it with its other secrets, in the root home's ``.env``, under
the one name this plugin declares (``SECRET``): a JSON object of login to token. One declared name
and not one a login, because Hermes lets a plugin save only the names in its manifest, and keeps
only those out of the terminals of the agents it runs.

Saving and deleting go through the plugin's context (``ctx.set_declared_secret``), so only a
``hermes dk`` command can. Reading goes through ``agent.secret_scope.get_secret``, bound to the root
home: this plugin never opens ``.env``. A gate started by the gateway runs on an interpreter that
cannot import Hermes, and so does the worker it starts; there Hermes's own interpreter is asked in
a short process of its own, as ``seat_model`` asks it for a seat's model.

A token typed at a prompt is held in this process (``hold``) until the person says it may be kept,
and is never written anywhere before that.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import subprocess
import time

from . import config, hostdirs, util

SECRET = "DIAKTOROS_GITHUB_TOKENS"
HERMES = "hermes"                # a loop's ``tokens`` value for a token Hermes keeps
KEEP_S = 300                     # a process reads the secret again after this long
TIMEOUT_S = 60
_HOLD = "held:"
_held: dict[str, str] = {}
_read: tuple[float, dict] | None = None

# Runs on Hermes's interpreter. Anything Hermes prints goes to stderr; the answer is alone on stdout.
_READER = """
import os, sys
answer = os.dup(1); os.dup2(2, 1)
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from agent.secret_scope import build_profile_secret_scope, get_secret, set_secret_scope
home = os.environ["HERMES_HOME"]
set_secret_scope(build_profile_secret_scope(Path(home)), profile_home=home)
os.write(answer, (get_secret(sys.argv[2]) or "").encode())
"""


class StoreError(Exception):
    """Hermes could not be asked, or refused. The message never holds a token."""


def kept(value) -> bool:
    """Whether a loop's ``tokens`` value says Hermes keeps the token."""
    return str(value or "").strip() == HERMES


def entry(loop: dict, login: str | None = None) -> str:
    """The loop's ``tokens`` value for ``login`` (the reader when none is named), or ""."""
    return str(util.login_entry(loop.get("tokens"), login or loop.get("read_token")) or "")


def stored(loop: dict, login: str | None = None) -> bool:
    """Whether ``login``'s PAT is mapped, and is in no file: Hermes keeps it, or it is held here."""
    raw = entry(loop, login)
    return kept(raw) or held(raw) is not None


def credential_key(loop: dict, login: str | None = None) -> str | None:
    """What ``login``'s credential is, for "is one mapped" and "are these two distinct": its file
    with every link followed, or the login whose token is in no file. None when none is mapped."""
    if stored(loop, login):
        return f"{entry(loop, login)}:{util.login_key(str(login or loop.get('read_token')))}"
    from . import gh
    path = gh.credential_path(loop, login)
    return str(path.resolve()) if path is not None else None


# -- held while a command runs ---------------------------------------------------------------


def hold(token: str) -> pathlib.Path:
    """Hold ``token`` in this process: what stands for it where a token file's path would."""
    name = f"{_HOLD}{len(_held) + 1}"
    _held[name] = token.strip()
    return pathlib.Path(name)


def held(value) -> str | None:
    """The token ``value`` stands for, when ``hold`` made it; else None."""
    return _held.get(str(value))


# -- kept by Hermes --------------------------------------------------------------------------


def _here() -> str:
    """The secret, read in this process; ImportError where Hermes cannot be imported."""
    from agent.secret_scope import (build_profile_secret_scope, get_secret, reset_secret_scope,
                                    set_secret_scope)
    home = config.home()
    bound = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    try:
        return get_secret(SECRET) or ""
    finally:
        reset_secret_scope(bound)


def _asked() -> str:
    """The secret, read by a process on Hermes's own interpreter."""
    from . import seat_model
    path = config.host_path("runtime")
    try:
        settings = seat_model.load_runtime(path) if path.exists() else None
        python, source = seat_model.hermes_interpreter(settings)
    except (OSError, ValueError, seat_model.SeatModelError) as exc:
        raise StoreError(f"cannot find Hermes to ask for the tokens it keeps ({exc})") from None
    home = config.home()
    env = util.leak_guard_env(seat_model.child_env(home), pythonpath=False)
    try:
        done, said = seat_model._run_child(
            [python, "-E", "-s", "-B", "-c", util.leak_guard_code(_READER), source, SECRET],
            env, home, TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StoreError("Hermes could not be asked for the tokens it keeps "
                         f"({type(exc).__name__}, {python})") from None
    if done.returncode:
        last = (said.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
        raise StoreError("Hermes did not give the tokens it keeps "
                         f"(exit {done.returncode}: {seat_model._redact(last)})")
    return done.stdout.decode("utf-8")


def _load() -> dict[str, str]:
    """Every token Hermes keeps for this plugin, by login key; read from Hermes now."""
    try:
        text = _here()
    except StoreError:
        raise
    except Exception:  # noqa: BLE001 - not importable here, or only in part: ask Hermes's own
        text = _asked()
    try:
        found = json.loads(text or "{}")
        return {util.login_key(str(login)): str(token) for login, token in found.items()}
    except (ValueError, AttributeError):
        raise StoreError(f"{SECRET} is not the JSON object this plugin saves there. Nothing was "
                         f"changed. Remove it with `hermes config unset {SECRET}`, then save each "
                         "token again") from None


def _all() -> dict[str, str]:
    global _read
    if _read is None or time.monotonic() - _read[0] > KEEP_S:
        _read = (time.monotonic(), _load())
    return _read[1]


def drop() -> None:
    """Read the secret again at the next use: GitHub refused a token, so it may have been
    replaced."""
    global _read
    _read = None


def token(login: str, value) -> str:
    """The token ``value`` stands for as ``login``'s: held here, or kept by Hermes. Raises
    ``StoreError`` when there is none."""
    mine = held(value)
    if mine is None:
        mine = _all().get(util.login_key(login))
    if not mine:
        raise StoreError(f"Hermes keeps no token for {login}: {save_command(login)}")
    return mine


def has(login: str) -> bool:
    """Whether Hermes keeps a token for ``login``. Raises ``StoreError`` when it cannot say."""
    return bool(_all().get(util.login_key(login)))


def logins() -> list[str]:
    return sorted(_all())


def save_command(login: str) -> str:
    return f"`hermes dk token --save {login}`"


def will_keep(logins: list[str]) -> str:
    """What the person is told before they say yes: whose tokens Hermes will be given."""
    return (f"Hermes keeps {' and '.join(f'{login}{chr(39)}s' for login in logins)} token"
            f"{'s' if len(logins) > 1 else ''} with its own secrets ({config.home() / '.env'}), "
            f"as {SECRET}. No agent this plugin runs can read it, and Hermes leaves it out of "
            "its other agents' terminals.")


@contextlib.contextmanager
def _changing():
    """One change at a time: the secret holds every login's token, so a save rewrites them all."""
    path = hostdirs.ensure(config.home() / "state") / "diaktoros-tokens.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _context():
    """The plugin's context, which Hermes gives the process that runs ``hermes dk``."""
    from .cli import common
    return common._CTX


def _write(tokens: dict[str, str]) -> None:
    ctx = _context()
    if not hasattr(ctx, "set_declared_secret"):
        raise StoreError("this Hermes cannot keep a plugin's tokens: update it (`hermes update`), "
                         "or give the token as a file")
    try:
        if tokens:
            ctx.set_declared_secret(SECRET, json.dumps(tokens, sort_keys=True))
        else:
            ctx.delete_declared_secret(SECRET)
    except Exception as exc:  # noqa: BLE001 - Hermes's refusal (a managed .env, a full disk), said
        raise StoreError(f"Hermes did not save it ({type(exc).__name__}: "
                         f"{_without(tokens, str(exc))})") from None
    drop()


def _without(tokens: dict[str, str], text: str) -> str:
    for one in tokens.values():
        text = text.replace(one, "[REDACTED]")
    return text


def problem(login: str, value: str) -> str:
    """Why ``value`` cannot be kept as ``login``'s, or "": asked before the person is, and
    nothing is changed. Another token already kept for that login is never written over here."""
    try:
        have = _load().get(util.login_key(login))
    except StoreError as exc:
        return str(exc)
    if have and have != value:
        return (f"Hermes already keeps another token for {login}. To replace it: "
                f"{save_command(login)}")
    return ""


def save(login: str, value: str, *, replace: bool = False) -> tuple[str, bool]:
    """Have Hermes keep ``value`` as ``login``'s token: ``("", whether this call added it)``, or
    ``(why not, False)``. Read back before it is called kept. A save that fails is undone, since
    Hermes may have written it before it failed; when that cannot be told, the reason says so."""
    key = util.login_key(login)
    try:
        with _changing():
            now = _load()
            if now.get(key) == value:
                return "", False
            if now.get(key) and not replace:
                return problem(login, value), False
            try:
                _write({**now, key: value})
                if _load().get(key) == value:
                    return "", True
            except StoreError as exc:
                return str(exc) + _put_back(now, login), False
            return (f"Hermes did not keep {login}'s token: something else sets {SECRET} (its "
                    f"environment, or an administrator). It may be in {config.home() / '.env'} all "
                    "the same: once nothing else sets that name, "
                    f"`hermes dk token --remove {login}` deletes it"), False
    except (StoreError, OSError) as exc:
        return str(exc), False


def _maybe(login: str) -> str:
    return (f". It may be in {config.home() / '.env'} all the same: `hermes dk token` lists what is "
            f"kept, and `hermes dk token --remove {login}` deletes it")


def _put_back(was: dict[str, str], login: str) -> str:
    """After a save that failed: make the secret what it ``was``. "" when it is, else what to say."""
    try:
        same = _load() == was
    except StoreError:
        same = False                        # not to be told, so it is written back all the same
    try:
        if not same:
            _write(was)
        return "" if _load() == was else _maybe(login)
    except StoreError:
        return _maybe(login)


def remove(login: str, value: str | None = None) -> str:
    """Delete ``login``'s token from Hermes; "" when it is gone, else why it is still there.
    ``value``: only if it is that one."""
    key = util.login_key(login)
    try:
        with _changing():
            now = _load()
            if key not in now:
                return ""
            if value is not None and now[key] != value:
                return f"Hermes keeps another token for {login} by now, so it was left"
            wrong = ""
            try:
                _write({name: one for name, one in now.items() if name != key})
            except StoreError as exc:       # and yet it may be gone: what is there now decides
                wrong = str(exc)
            if key not in _load():
                return ""
            return (f"{login}'s token is still kept by Hermes ({wrong}): `hermes dk token --remove "
                    f"{login}`" if wrong else
                    f"Hermes still has {login}'s token: something else sets {SECRET}")
    except (StoreError, OSError) as exc:
        return (f"{login}'s token may still be kept by Hermes ({exc}): `hermes dk token --remove "
                f"{login}`")
