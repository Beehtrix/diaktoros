"""Putting back what the wizard's webhooks part did (``start_finish_webhooks``, #3378).

``undo`` deletes the webhooks that part created, by the IDs GitHub gave when it made them
(``hooks_made``), and no other: a hook that posts to this loop's address and is not one of
those is named and left. It then sets the loop back onto the sweep with ``set``, bound to the
loop as the part left it, and only while it is that loop. A loop that had no address gets none
back from ``set`` (which takes no blank one), so the one the part gave it is taken off again
under the same locks a config write takes, and only from exactly the loop ``set`` left. Then
``apply`` puts the routes back. What could not be done is returned, each with its command.
"""
from __future__ import annotations

import json
import shlex

from .. import config, gh, route_rebind
from . import as_seen, hooks_made, host_lock, token_command
from . import start_finish_webhooks_admin as admins
from . import common as cli_common


def _with(was: dict, tokens: dict | None) -> dict:
    """``was``'s token mapping with ``tokens`` (the admin's, when the part mapped one) added."""
    return {"tokens": {**(was.get("tokens") or {}), **tokens}} if tokens else {}


def state(lid: str, before: bytes, host: str, now: bytes | None = None,
          tokens: dict | None = None) -> str:
    """Where the loop is against the one the part showed: ``"moved"`` (that loop, on webhooks
    at ``host``, with ``tokens`` mapped if the part mapped an admin's, nothing else different),
    ``"as it was"``, ``"other"`` or ``"unknown"``. ``now``: the loop's bytes already read, for
    a caller that then binds a change to them."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid) if now is None else now)
    except (ValueError, TypeError, OSError, config.ConfigError):
        return "unknown"
    if now == was:
        return "as it was"
    return "moved" if now == {**was, "host": host, "ingress": "repo-hooks",
                              **_with(was, tokens)} else "other"


def _hooks(moved: dict, made: list, admin: str) -> list[str]:
    left, repo = [], moved["repo"]
    there, error = cli_common._loop_hooks(moved, admin)
    if there is None:
        left.append(f"the repository's webhooks could not be read ({error}): see `gh api "
                    f"repos/{repo}/hooks`")
    present = None if there is None else {hook["id"] for hook in there}
    for number in made:
        if present is not None and number not in present:
            continue                                    # already gone: `apply` took it back
        _, error = gh.fetch(moved, f"/repos/{repo}/hooks/{number}", method="DELETE", login=admin)
        if error:
            left.append(f"webhook {number} was not deleted ({error}): `gh api -X DELETE "
                        f"repos/{repo}/hooks/{number}`")
    others = [hook for hook in there or [] if hook["id"] not in made]
    for url in getattr(made, "unresolved", ()):
        left.append(hooks_made.unanswered("webhook", repo, url, others))
    for number in sorted((present or set()) - set(made)):
        left.append(f"webhook {number} posts to this loop's address and is not one this part "
                    "created, so it was left. If it should not be there: `gh api -X DELETE "
                    f"repos/{repo}/hooks/{number}`")
    return left


def _unhost(lid: str, seen: bytes, more: dict) -> bool:
    """Take back what ``set`` cannot (``more``: the address of a loop that had none, the
    admin's token mapping): the shown bytes are written back, under the locks, only over
    exactly that loop with ``more`` added."""
    path, done = config.config_dir() / f"{lid}.json", []

    def change() -> int:
        with route_rebind.rebinding({"id": lid}), config.push_policy_lock():
            if json.loads(path.read_bytes()) == {**json.loads(seen), **more}:
                cli_common._restore_config_locked(path, seen)
                done.append(True)
        return 0
    try:
        host_lock.held(change)
    except (OSError, ValueError, config.ConfigError):
        return False
    return bool(done)


def unmoved(lid: str, at: str, saved: tuple | None) -> str:
    """What is said of a loop the part's ``set`` did not leave moved (``state``), and of the
    token this run had Hermes keep (``saved``), which no failed run may leave unsaid (#3498).

    As it was: nothing maps the token, so it is deleted. Anything else: the loop is not the one
    shown, and may be using it, so it is left and named."""
    if at == "as it was":
        wrong = _unsaved(saved)
        return ("The loop is as it was; nothing was changed." + (
            "" if not saved else f" {wrong[0]}." if wrong else
            " The token this run saved was deleted."))
    return ("The loop is not the one this part showed you, so nothing more was done here. Look "
            f"before running anything again: `hermes dk status --loop {lid}`." + (
                "" if not saved else
                f" Hermes still keeps the token this run saved for {saved[0]}, since the loop may "
                f"be using it: `hermes dk token --remove {saved[0]}` if `hermes dk show --loop "
                f"{lid}` does not name that account."))


def missed(lid: str) -> str:
    """What is said, however the part ended, of a pull request opened while it ran. However
    long that was: nothing bounds it, so no "last few minutes"."""
    return ("A pull request opened since this part began was not announced to the loop, and is "
            f"not picked up by itself: `hermes dk explain --loop {lid} --pr N` says whether the "
            f"loop has seen it, and `hermes dk review --loop {lid} --pr N` asks for its review.")


def failed(lid: str, name: str, what: str, left: list[str]) -> int:
    """Say that the part failed, what ``undo`` left (or that it left nothing), and ``missed``."""
    print(f"\nWebhooks were not set up: {what}.")
    if left:
        print("Undoing it did not finish. Still to do, in this order:\n   "
              + "\n   ".join(left) + f"\nThen check: `hermes dk doctor --loop {lid}`.")
    else:
        print("It was undone: the webhooks this part created are deleted and the loop on "
              f"{name} hears from the watchdog's sweep again, as before. Nothing was saved.")
    print(missed(lid))
    return 1


def undo(lid: str, seen: bytes, host: str, made: list, admin: str, verb,
         tokens: dict | None = None, saved: tuple | None = None) -> list[str]:
    """``tokens``: the admin's token mapping the part added with its move, if it asked for one.
    ``saved``: ``(login, token)`` when this run had Hermes keep that token. The mapping is taken
    back with the move, and only then is the token deleted: while the loop still maps it, for
    whatever reason, it stays and is named."""
    was = json.loads(seen)
    old, mapped = was.get("host"), _with(was, tokens)
    left = _hooks({**was, "host": host, "ingress": "repo-hooks", **mapped}, made, admin)
    by_hand = (f"`hermes dk set --loop {lid} " + (f"--host {shlex.quote(old)} " if old else "")
               + "--ingress sweep`")
    still = [admins.unmapped(lid, login) for login in tokens or {}]
    try:        # one read: the bytes checked as moved are the bytes the `set` is bound to
        now = as_seen.read(lid)
    except (OSError, config.ConfigError):
        now = b""
    at = state(lid, seen, host, now, tokens)
    if at == "as it was":                   # the move never landed: nothing maps the token
        return left + _unsaved(saved)
    if at != "moved":
        return [*left, "the loop is no longer as this part left it, so it was not set back "
                f"onto the sweep. Look first (`hermes dk status --loop {lid}`), then: {by_hand}",
                *still]
    if verb("set", f"--loop={lid}", *([f"--host={old}"] if old else []), "--ingress=sweep",
            f"{as_seen.FLAG}={as_seen.digest(now)}"):
        return [*left, f"the loop was not set back onto the sweep: {by_hand}", *still]
    more = {**({} if old else {"host": host}), **mapped}
    if more and not _unhost(lid, seen, more):
        if not old:
            left.append(f"the loop is back on the sweep, but the address {host} is still "
                        f"recorded on it, and it had none: see `hermes dk status --loop {lid}`")
        left += still
    else:
        left += _unsaved(saved)
    if verb("apply", f"--loop={lid}", "--no-form"):
        left.append(f"its routes were not put back: `hermes dk apply --loop {lid} --no-form`")
    return left


def _unsaved(saved: tuple | None) -> list[str]:
    """Delete the token this run had Hermes keep, now that this loop does not map it; why it is
    still there, when it is: another loop may use it by now."""
    wrong = token_command.take_back(*saved) if saved else ""
    return [wrong] if wrong else []
