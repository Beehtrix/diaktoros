"""The finish step's third part at a terminal: GitHub tells the loop at once (#3378).

The loop the wizard makes hears of a pull request from the watchdog's sweep, some minutes
after it happens, and needs no address GitHub can reach. This part moves it onto repository
webhooks, for a person whose Hermes gateway has such an address. A no is a normal answer and
is kept.

It adds no way of its own to do any of it. In order:

    ``set --host ADDRESS --ingress repo-hooks``, bound to the loop that was shown
        (``--if-config``): that loop is moved, or nothing is changed.
    ``apply --hooks``, which creates the loop's webhooks, paused.
    ``arm``, which makes them live and has GitHub ping each one.
    Then each ping is read back, and one that was not answered by the gateway is a failure
    (``hook_ping.answered``): ``arm`` alone takes a ping nobody saw arrive as a warning. Only
    a delivery that was not there just before ``arm`` counts.

Any of those failing, or Ctrl-C at any point from the ``set`` on, undoes what was done
(``start_finish_webhooks_undo``): the webhooks this part created are deleted, by the IDs GitHub
gave when it made them and no other; the loop is set back onto the sweep as it was, bound to
the loop as this part left it; ``apply`` puts its routes back. With a webhook for one of the
loop's routes already on the repository the part does not start, and it looks again just
before creating. What could not be undone is said, with the command for it. A pull request
opened between the move and arming is not announced, nor picked up later: the end says so.

Webhooks are managed as an account the loop already has a token for, its reader unless
``--hook-admin`` names another. When that account cannot, an admin's token is asked for, and
mapped in the same bound ``set`` as the move (``start_finish_webhooks_admin``). A paused loop
is not offered the part: arming proves the webhooks, and would start a loop someone paused.
"""
from __future__ import annotations

import json
import shlex

from .. import config, gh, hook_ping
from .. import routes, wizard_finish, wizard_steps
from ..doctor import hook_checks
from . import as_seen, hooks_made, start_declined
from . import start_finish, start_fix_paused
from . import start_finish_webhooks_admin as admins
from . import start_finish_webhooks_undo as undo
from . import common as cli_common
from .start_finish_triage import _answer
from .start_review import _yes
from .try_output import _line

STEP = wizard_finish.WEBHOOKS
_HOST, _ADMIN, _TOKEN = STEP.asks


def _stop(repo: str) -> int:
    print("That is fine: the loop goes on hearing from the watchdog's sweep. When you want "
          f"webhooks: `hermes dk start --repo={shlex.quote(repo)} --webhook-host "
          "https://YOUR-GATEWAY`.")
    return 0


def _ours(loop: dict, hooks: list) -> list:
    """The hooks among ``hooks`` that post to one of this loop's route names, at any address."""
    names = set(cli_common._hook_route_names(loop))
    return [hook for hook in hooks
            if routes.route_name_of(str((hook.get("config") or {}).get("url") or "")) in names]


def _taken(moved: dict, admin: str) -> tuple[list | None, str]:
    """The IDs of the repository's hooks that post to one of the loop's route names, at any
    address; ``(None, error)`` when the hooks cannot be read."""
    hooks, error = gh.hooks_read(moved, admin)
    return (None, error) if error else ([hook.get("id") for hook in _ours(moved, hooks)], "")


def _ready(loop: dict, moved: dict, admin: str) -> tuple[str, bool]:
    """``("", False)`` when the part may start, else ``(why not, whether the token of the
    account named would do)``. ``moved``: the loop as it would be on webhooks.

    The account the loop reads with must read the repository's webhooks whoever creates them:
    on webhooks the gates and the watchdog ask as it whether the loop is armed
    (``gate.hooks_read``), and a loop they cannot ask about is silent (#3498)."""
    reader, repo = str(loop.get("read_token") or ""), loop["repo"]
    taken, error = _taken(moved, reader)
    if taken is None:
        return admins.reader_must(reader, repo, error), False
    if taken:
        return admins.there(loop, moved, taken), False
    if cli_common.admin_unmapped(loop, admin):
        return f"The loop has no token for {admin}", True
    error = "" if admin == reader else _taken(moved, admin)[1]
    return (f"{admin} cannot read the webhooks of {repo} ({error}). Give the token the loop "
            f"has for {admin} that permission, or name another account") if error else "", False


def _proven(lid: str, admin: str, before: dict) -> str:
    """"" when the loop's webhooks are the ones this part created and each was pinged and
    answered since ``before`` (per hook, the deliveries it had before ``arm``); else what is
    not."""
    try:
        loop = config.load_id(lid)
    except config.ConfigError as exc:
        return f"the loop cannot be read ({exc})"
    hooks, error = cli_common._loop_hooks(loop, admin)
    if hooks is None:
        return f"the repository's webhooks cannot be read ({error})"
    if {hook["id"] for hook in hooks} != set(before):
        return ("the loop's webhooks on the repository are not the ones this part created "
                f"({', '.join(str(hook['id']) for hook in hooks) or 'none'}, not "
                f"{', '.join(map(str, before))})")
    silent = [str(number) for number in before
              if not hook_ping.answered(loop, number, admin, before[number])]
    return (f"GitHub's ping of webhook {', '.join(silent)} was not answered by the gateway at "
            f"{loop.get('host')}") if silent else ""


def _steps(lid: str, moved: dict, admin: str, verb, made: list) -> str:
    """After the move: create the webhooks, arm them, prove them. "" or what failed. ``made``
    is filled with the ID of each webhook created, as it is created."""
    flag = [] if admin == moved.get("read_token") else [f"--admin-token={admin}"]
    taken, error = _taken(moved, admin)     # again: the person may have taken a while to say yes
    if taken is None or taken:
        return (f"the repository's webhooks could not be read ({error})" if taken is None else
                "a webhook for one of the loop's routes appeared on the repository meanwhile "
                f"({', '.join(map(str, taken))}), and this part does not start over one")
    with hooks_made.recording() as ids:
        try:
            # --no-form: the settings form may name another address, which a plain apply would
            # put back, and settings nobody was asked about here (#3508).
            code = verb("apply", f"--loop={lid}", "--hooks", "--no-form", *flag)
        finally:
            made.take(ids)
    if code or len(made) != len(config.hook_roles(moved)):
        return ("`apply --hooks` could not create them" if code else
                "`apply --hooks` did not create every webhook itself: one for the loop's routes "
                "appeared on the repository meanwhile")
    before = {number: hook_ping.known(moved, number, admin) for number in made}
    if None in before.values():
        return ("the new webhooks' deliveries could not be read, so a ping could not be told "
                "from an older one")
    if verb("arm", f"--loop={lid}", *flag):
        return "`arm` could not make them live, or the gateway refused GitHub's ping"
    return _proven(lid, admin, before)


def _move(args, loop: dict, seen: bytes, host: str, admin: str, name: str, given=None,
          wrote: bool = False) -> int:
    """``given``: the admin whose token this run maps on the loop (``admins.Admin``), if one
    was asked for; ``wrote``: whether its file is this run's to delete."""
    from . import setup_command
    lid, verb, old = loop["id"], setup_command._verb, json.loads(seen).get("host")
    made, tokens = hooks_made.Made(), given.tokens if given else {}
    saved = (given.file, given.value) if wrote else None
    moved = {**loop, "host": host, "ingress": "repo-hooks",
             **({"tokens": {**(loop.get("tokens") or {}), **tokens}} if tokens else {})}

    def undone(what: str) -> int:
        return undo.failed(lid, name, what,
                           undo.undo(lid, seen, host, made, admin, verb, tokens, saved))
    args.dk_loop = lid                    # from here an interrupt has a changed loop to speak of
    try:
        code = verb("set", f"--loop={lid}", f"--host={host}", "--ingress=repo-hooks",
                    *(f"--token={login}={file}" for login, file in tokens.items()),
                    f"{as_seen.FLAG}={as_seen.digest(seen)}")
        at = undo.state(lid, seen, host, tokens=tokens)
        if at != "moved":
            print(f"\nWebhooks were not set up: `set` {'did not finish' if code else 'finished'} "
                  f"(exit {code}), and what it said is above. {undo.unmoved(lid, at, saved)}")
            return code or 1
        what = (f"`set` did not finish (exit {code})" if code else
                _steps(lid, moved, admin, verb, made))
    except KeyboardInterrupt:
        # Wherever it lands, `set` included: what the loop is now decides what is put back.
        at = undo.state(lid, seen, host, tokens=tokens)
        print("\nInterrupted.")
        if at == "moved" or made:
            undone("it was interrupted")
        else:
            print(undo.unmoved(lid, at, saved))
        raise
    if what:
        return undone(what)
    print(f"\nWebhooks are in place: GitHub tells the loop on {name} of a pull request when it "
          f"happens, at {host}, and each webhook's ping was answered. {undo.missed(lid)} To go "
          f"back: `hermes dk set --loop {lid} "
          + (f"--host {shlex.quote(old)} " if old else "")
          + "--ingress sweep`, then delete the webhooks on the repository's settings page.")
    return 0


def offer(args, repo: str, redact, interactive: bool, settings=None,
          later: bool = False) -> int | None:
    """``None`` when there is no loop here on the sweep to move, nobody to ask, the loop is
    paused, or (on a later run) a no. Else 0 when the person declines or the webhooks are in
    place and proven, 2 when it could not start, 1 when it failed."""
    found = start_finish.unfinished(repo, STEP.key) if interactive else None
    if not found:
        return None
    loop, seen = found
    if start_finish.kept_no(args, loop, STEP.key, STEP.asks, later):
        return None
    lid, name = loop["id"], _line(redact, loop["repo"])
    if start_fix_paused._paused(lid) is not False:
        if getattr(args, _HOST.key, ""):
            print(f"\n{_HOST.flag}: the loop on {name} is paused, and setting up webhooks would "
                  f"start it. Arm it first: `hermes dk arm --loop {lid}`.")
        return None
    print(f"\nAnother part of \"{start_finish.STEP.title}\", if you want it: {STEP.title.lower()}."
          f"\nIt needs {STEP.needs}.")
    print(f"   The loop on {name} ([{lid}]) hears of a pull request from the watchdog's sweep, "
          "some minutes after it happens. With webhooks GitHub tells it at once. That takes an "
          "address GitHub can reach your Hermes gateway at from the internet; without one, "
          "say no: the sweep needs none and loses nothing but the minutes.")
    if not _yes("Set up webhooks?"):
        return start_finish.declined(args, loop, STEP.key, "webhooks", _HOST) \
            if later else (start_declined.said_no(loop, STEP.key) or _stop(loop['repo']))
    print(f"\n{STEP.title}")
    host = _answer(args, _HOST)
    admin = getattr(args, _ADMIN.key, "") or str(loop.get("read_token") or "")
    if not host or wizard_steps.problem(_ADMIN, admin):
        if host:
            print(f"   {_ADMIN.flag}: {wizard_steps.problem(_ADMIN, admin)}.")
        return 2
    host = config.webhook_host(host, required=True)
    moved = {**loop, "host": host, "ingress": "repo-hooks"}
    wrong, askable = _ready(loop, moved, admin)
    if not wrong and getattr(args, _TOKEN.key, ""):     # given: that account manages them
        wrong, askable = f"A token to manage the webhooks with was given ({_TOKEN.flag})", True
    given = admins.ask(args, loop, wrong, getattr(args, _ADMIN.key, ""), redact) if askable else None
    if wrong and not given:
        if not askable:
            print(f"   {wrong}.\nNothing was changed.")
        return 2
    try:
        admin = given.login if given else admin
        listening, how = hook_checks.gateway_reachable(host)
        print(f"\n   This moves the loop on {name} onto webhooks: its address becomes {host}, "
              f"{_line(redact, admin)} creates the loop's webhooks on the repository, and GitHub "
              "pings each one. " + (given.says(redact) if given else "")
              + "If a ping is not answered, the wizard tries to undo all of it and put the loop "
              "back on the sweep, and lists anything left for you to do. "
              + ("" if listening else
                 f"From this host nothing answers at that address ({how}); it may "
                 "still answer GitHub, and the ping is what finds out. "))
        if not _yes("Move the loop onto webhooks?"):
            return _stop(loop['repo'])
        wrong, wrote = given.save() if given else ("", False)
        if wrong:
            print(f"   {wrong}\nNothing was changed.")
            return 2
        return _move(args, loop, seen, host, admin, name, given, wrote)
    finally:
        if given:
            given.done()
