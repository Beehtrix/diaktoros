"""``hermes dk token``: the GitHub tokens Hermes keeps for this plugin (#3514).

The wizard has Hermes keep the ones typed into it. This lists them (logins, never a value), adds
or replaces one, and removes one. A loop uses a kept token where its ``tokens`` say ``hermes`` in
place of a file: ``--token LOGIN=hermes`` wherever ``--token LOGIN=/path`` is taken.
"""
from __future__ import annotations

import pathlib

from .. import config, gh, token_store, util, wizard_steps
from ..config import install_marker
from . import host_lock, try_command


def _users(login: str) -> list[str]:
    """The loops whose token for ``login`` is the one Hermes keeps."""
    return [loop["id"] for loop in config.all_loops()
            if token_store.kept(util.login_entry(loop.get("tokens"), login))]


def _list() -> int:
    logins = token_store.logins()
    for login in logins:
        users = _users(login)
        print(f"{login}: " + (f"used by {', '.join(users)}" if users else "used by no loop"))
    if not logins:
        print("Hermes keeps no GitHub token for this plugin.")
    return 0


def _given(login: str, file: str) -> pathlib.Path | None:
    """The token to keep, held in memory: the file's, else typed; None after saying why."""
    from . import start_command
    if file:
        path, wrong = try_command.token_file(file)
        if path is None:
            print(f"refused: {wrong}; nothing changed")
            return None
        return token_store.hold(path.read_text())
    ask = wizard_steps.Ask("token", "--from-file", f"GitHub token of {login}", "", lambda text: "",
                           secret=True)
    typed = start_command._typed(ask)
    if not typed:
        print("no token given; nothing changed")
    return token_store.hold(typed) if typed else None


def _save(login: str, file: str) -> int:
    held = _given(login, file)
    if held is None:
        return 2
    loop, error = {"read_token": login, "tokens": {login: str(held)}}, None

    def read(path: str):
        nonlocal error
        answer, error = gh.fetch(loop, path, login=login)
        return answer
    account = gh.principal(loop, login, fetch=read)
    whose = str((account or {}).get("login") or "")
    if error or util.login_key(whose) != util.login_key(login):
        print(f"refused: that token is {whose}'s, not {login}'s; nothing changed" if whose else
              f"refused: GitHub did not say whose token that is ({gh.failure_reason(error)}); "
              "nothing changed")
        return 2
    wrong, added = token_store.save(login, token_store.held(held) or "", replace=True)
    if wrong:
        print(f"refused: {wrong}")
        return 1
    print(f"Hermes {'now keeps' if added else 'already kept'} that token for {login}.")
    users = _users(login)
    print(f"Used by {', '.join(users)}, from the next turn on." if users else
          f"No loop uses it yet: give {login}=hermes where a command takes LOGIN=/path/to/pat.")
    return 0


def _remove(login: str) -> int:
    users = _users(login)
    if users:
        print(f"refused: {', '.join(users)} would lose {login}'s token. Give the loop another one "
              f"first (`hermes dk show --loop {users[0]}` says what {login} is there); nothing "
              "changed")
        return 2
    if not token_store.has(login):
        print(f"Hermes keeps no token for {login}; nothing changed")
        return 0
    wrong = token_store.remove(login)
    print(wrong or f"Removed: Hermes no longer keeps {login}'s token. It still works on GitHub "
                   "until it is revoked there.")
    return 1 if wrong else 0


def take_back(login: str, value: str) -> str:
    """Delete the token a run of the wizard had Hermes keep, unless a loop uses it by now: "" when
    it is gone, else where it is and why. Which loops use it is asked, and the token deleted,
    under the host's install lock. Every command that maps a token on a loop holds that, so none
    can start using it in between (review of #3520, F1)."""
    stays = f"Hermes still keeps the token this run saved for {login}"
    try:
        with install_marker.held():
            users = _users(login)
            return (f"{stays}: {', '.join(users)} uses it now, so leave it" if users else
                    token_store.remove(login, value))
    except (install_marker.Busy, install_marker.Unusable, config.ConfigError) as exc:
        why = "another command is changing loops" if isinstance(exc, install_marker.Busy) else exc
        return (f"{stays}, because which loops use it could not be told ({why}): "
                f"`hermes dk token --remove {login}` deletes it if none does")


@host_lock.exclusive
def cmd_token(args) -> int:
    """0 when it is done or there is nothing to do, 1 when Hermes could not, 2 when refused."""
    try:
        if args.save:
            return _save(args.save.strip(), args.from_file)
        if args.from_file:
            print("refused: --from-file goes with --save LOGIN; nothing changed")
            return 2
        return _remove(args.remove.strip()) if args.remove else _list()
    except config.ConfigError as exc:            # which loops use it cannot be told
        print(f"refused: {exc}")
        return 2
    except token_store.StoreError as exc:
        print(f"refused: {exc}")
        return 1


def add_token(sub) -> None:  # noqa: ANN001
    """The ``token`` subcommand's parser, registered by ``cli.register_cli``."""
    token = sub.add_parser("token", help="List, save or remove the GitHub tokens Hermes keeps for "
                                         "your loops")
    what = token.add_mutually_exclusive_group()
    what.add_argument("--save", default="", metavar="LOGIN",
                      help="have Hermes keep LOGIN's token, asked for and not shown; replaces the "
                           "one it keeps. A loop uses it as LOGIN=hermes")
    what.add_argument("--remove", default="", metavar="LOGIN",
                      help="have Hermes delete LOGIN's token; refused while a loop uses it")
    token.add_argument("--from-file", default="", metavar="PATH",
                       help="with --save: take the token from this file instead of asking. The "
                            "file is left as it is")
    token.set_defaults(func=cmd_token)
