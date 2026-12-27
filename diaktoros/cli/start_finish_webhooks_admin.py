"""The webhooks part's one token: an admin's, asked only when the loop's own account cannot (#3378).

``start_finish_webhooks`` creates a repository's webhooks as an account the loop already has a
token for. When ``--hook-admin`` names one it has no token for, or a token file is given
(``--hook-admin-token-file``), this takes the token of the account that will: typed, hidden,
or the file. It is never printed, never an argument, never sent to a sandbox.

It is the account that creates, arms and deletes the webhooks. It does not stand in for the
account the loop reads with: once on webhooks the loop checks its own webhooks as that one
(``gate.hooks_read``), so that one must be able to read them whoever creates them, and the
part does not start when it cannot (``start_finish_webhooks._ready``).

Before anything is saved or changed it is checked: whose it is (GitHub's answer), that it reads
the repository's webhooks, and that its account is not one the loop already has a token for,
whose token saving this one would replace. Nothing is saved here. ``Admin.save`` writes a typed
token to its own file (``start_keys``: mode 0600, never over a file that is there) and is called
by the part after its last yes; the mapping goes into the same bound ``set`` as the move. A
file the person gave is read where it is and never written or deleted. The part's undo takes
the mapping back and deletes the file this run wrote (``start_finish_webhooks_undo``).
"""
from __future__ import annotations

import pathlib
import shlex
import shutil
import tempfile
from typing import NamedTuple

from .. import config, gh, try_stage, try_target, util, wizard_finish
from ..trusted_fetch import FetchDenied
from . import start_keys
from .try_output import _line

ASK = wizard_finish.WEBHOOKS_ASKS[2]


class Admin(NamedTuple):
    login: str
    file: pathlib.Path          # where the loop will read the token
    value: str                  # the token, when this run saves it at ``file``; "" for their file
    held: pathlib.Path          # this run's scratch directory

    @property
    def tokens(self) -> dict:
        return {self.login: str(self.file)}

    def says(self, redact) -> str:
        who = _line(redact, self.login)
        return (f"{who}'s token is saved, mode 0600, to {self.file}, and the loop is told to "
                "manage its webhooks with it. " if self.value else
                f"The loop is told to manage its webhooks with {who}'s token, read from "
                f"{self.file}. ")

    def save(self) -> tuple[str, bool]:
        """``("", whether this run made the file)``, or ``(what stopped it, False)``. Whether
        it made it is the exclusive create's own answer (``start_keys.write``), not a look
        before it: only a file this run made is this run's to delete."""
        return start_keys.write(self.value, self.file) if self.value else ("", False)

    def done(self) -> None:
        shutil.rmtree(self.held, ignore_errors=True)


def _has(loop: dict, login: str) -> bool:
    """Whether ``login`` is an account the loop already acts as or has a credential for."""
    seats = [seat.get("login") for seat in (loop.get("seats") or {}).values()]
    known = [loop.get("read_token"), (loop.get("adjudicator") or {}).get("login"), *seats,
             *(loop.get("tokens") or {}), *(loop.get("apps") or {})]
    return util.login_key(login) in {util.login_key(str(one)) for one in known if one}


def _checked(token: pathlib.Path, loop: dict, wanted: str, redact) -> tuple[str, str]:
    """``(login, "")`` when ``token`` can be the hook admin, else ``("", why not)``."""
    repo = loop["repo"]
    try:
        login = try_target.login(token, repo)
    except FetchDenied as exc:
        return "", f"can't tell whose token that is: {_line(redact, try_target.why(exc))}"
    if wanted and util.login_key(wanted) != util.login_key(login):
        return "", f"that token is {login}'s, and --hook-admin names {wanted}"
    if _has(loop, login):
        return "", (
            f"that is {login}, an account this loop already has a token for, and saving this "
            f"one would replace it. Give the token the loop has for {login} the permission "
            f"({gh.credential_path(loop, login) or 'see `hermes dk show`'}), or use another "
            "account that is an admin of the repository")
    _hooks, error = gh.hooks_read(try_stage._loop(repo, token), try_stage.READER)
    if error:
        return "", (
            f"{login}'s token cannot read the webhooks of {_line(redact, repo)} either "
            f"({_line(redact, error)}). It takes an admin of the repository, and a token that "
            "allows it (classic: `admin:repo_hook`; fine-grained: Webhooks, read and write)")
    return login, ""


def ask(args, loop: dict, why: str, wanted: str, redact) -> Admin | None:
    """The admin whose token the person gives, checked; ``None`` after saying what is wrong.
    ``why``: what the loop's own account could not do, or that a token was given as a flag,
    which is then the one used. ``wanted``: ``--hook-admin``'s login, if one was named. A
    flag's file is not asked again; the keyboard is, a few times."""
    from . import start_command, try_command
    print(f"   {why}.\n   An admin of the repository can manage its webhooks. Its token is asked "
          "for next, checked against GitHub, and saved for the loop only if you then say yes to "
          "the move. Nothing is saved or changed before that.")
    named = getattr(args, ASK.key, "")
    held = pathlib.Path(tempfile.mkdtemp(prefix="dk-hook-admin-"))
    try:
        for _attempt in range(1 if named else start_command.TRIES):
            typed = "" if named else start_command._typed(ASK)
            if not named and not typed:
                print(f"   {ASK.question}: not given. ({ASK.flag})")
                break
            token, wrong = try_command.token_file(held, named, typed)
            if token is None:
                print(f"   {_line(redact, wrong)}")
                break
            redact.add_file(token)
            login, wrong = _checked(token, loop, wanted, redact)
            if login:
                mine = held.resolve() in token.resolve().parents
                file = start_keys.destination(login) if mine else token.resolve()
                value = token.read_text().strip() if mine else ""
                wrong = value and start_keys.check(value, file)
                if not wrong:
                    return Admin(login, file, value, held)
            print(f"   {wrong}.")
    except BaseException:
        shutil.rmtree(held, ignore_errors=True)
        raise
    shutil.rmtree(held, ignore_errors=True)
    print("Nothing was changed and no token was saved.")
    return None


def reader_must(reader: str, repo: str, error: str) -> str:
    """Why the part does not start when the loop's own account cannot read the webhooks."""
    return (f"{reader}, the account the loop reads with, cannot read the webhooks of {repo} "
            f"({error}). On webhooks the loop checks its own webhooks as that account, so its "
            "token must be able to read them (classic: `repo` or `read:repo_hook`; fine-grained: "
            "Webhooks, read), whichever account creates them. Give its token that and run this "
            "again")


def there(loop: dict, moved: dict, taken: list) -> str:
    """Why the part does not start over webhooks ``taken`` that are on the repository for the
    loop's routes, whoever saw them, and the three commands that do it by hand."""
    lid = shlex.quote(loop["id"])
    return (f"{loop['repo']} already has webhooks for this loop's routes "
            f"({', '.join(map(str, taken))}). This part creates the webhooks it then answers "
            "for, and would delete them to undo itself, so it does not start over ones that are "
            f"there. By hand: `hermes dk set --loop {lid} --host {shlex.quote(moved['host'])} "
            f"--ingress repo-hooks`, then `hermes dk apply --loop {lid} --hooks` and `hermes dk "
            f"arm --loop {lid}`")


def remove(file: pathlib.Path, value: str) -> str:
    """Delete the token file this run wrote; "" when it is gone, else why it is still there.
    Only a file that still holds exactly that token is deleted."""
    try:
        if file.read_text().strip() != value:
            return f"{file} no longer holds the token this run saved, so it was left"
        file.unlink()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        return f"the token saved at {file} was not deleted ({exc}): delete that file"
    return ""


def unmapped(lid: str, login: str) -> str:
    """What to do about a mapping the undo could not take back."""
    return (f"the loop still maps {login}'s token: remove its line under \"tokens\" in "
            f"{config.config_dir() / (lid + '.json')}, with nothing else running on the loop")
