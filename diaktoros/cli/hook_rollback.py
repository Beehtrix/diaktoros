"""Removing the repo hooks an unfinished hook install made (#2920).

``cli.common._install_hooks`` creates a loop's hooks one POST at a time. When one fails, or
the operator presses Ctrl-C partway, the ones already made are deleted here, so the repo is
left as it was found. Ctrl-C is held off while that runs, and the whole of it is given
``LIMIT`` seconds (``shield``): a GitHub call's own timeout starts only when the request is
sent, and what comes before it (a credential, a cache read) can wait with no end.

It does not import ``cli.common``, which uses it: the caller passes its own hook listing.
"""
from __future__ import annotations

from .. import config, gh
from . import hooks_made
from .shield import Stalled, bounded, shielded

LIMIT = 120.0         # seconds for the whole cleanup: a few GitHub calls, each with a timeout
SETTLE = 8.0          # seconds the cleanup waits for a create that was given up; under GRACE


def _settle(gave_up, created: list, unsure_urls: set) -> tuple[list, set]:
    """A create that Ctrl-C gave up is still on its way to GitHub. Wait ``SETTLE`` seconds
    for it: confirmed, its hook is this run's by ID; refused (4xx), it made none. Still out,
    or answered with neither, its URL stays among the unanswered ones."""
    answered, value = gave_up.pending.result(SETTLE)
    result, status = value if answered else (None, None)
    if isinstance(result, dict) and isinstance(result.get("id"), int):
        hooks_made.note(result["id"])
        return [*created, result["id"]], unsure_urls - {gave_up.url}
    if answered and result is None and 400 <= (status or 0) < 500:
        return created, unsure_urls - {gave_up.url}
    return created, unsure_urls


def _unanswered(loop: dict, url: str, found: list) -> str:
    """A create GitHub did not answer. Neither an empty address nor a new hook there (one of
    ``found``, maybe someone else's: #3490) is proof that none will come: GitHub may still act
    on a request it received. Said, and told to a recording."""
    hooks_made.unresolved(url)
    return hooks_made.unanswered("hook", loop["repo"], url, found)


def take_back(loop: dict, login: str | None, baseline: list, unsure_urls: set, created: list,
              listing, guess: bool = True, gave_up=None) -> list[str]:
    """Delete the hooks made since ``baseline``; what could not be undone, as lines.

    ``created`` is the ids GitHub confirmed. A POST whose response was lost may still have made
    a hook, and Ctrl-C in the middle of one leaves exactly that. ``unsure_urls`` is the URL of
    such a POST (empty when every POST was answered, a refusal included: then only ``created``
    is deleted). ``listing()`` (the repo's hooks now) is compared with ``baseline``: a hook at
    one of ``unsure_urls`` that was not there before is taken to be this install's and deleted.

    That is a guess: the hook can be someone else's, made at the same address in the same
    moment, so it is said. But it is most likely this install's, and left behind it would post
    to routes a failed ``init`` takes back, live if that was ``--arm``. A caller that answers
    for exactly the hooks it created (``hooks_made``, the wizard's webhooks part, #3487) passes
    ``guess=False``: such a hook is left and named.

    ``gave_up``: the ``shield.GaveUp`` of a create that Ctrl-C stopped waiting for
    (``_settle``). An unanswered create is a failure too, whatever the listing shows
    (``_unanswered``)."""
    failures, found = [], []
    try:
        with shielded(), bounded(LIMIT):
            if gave_up is not None:
                created, unsure_urls = _settle(gave_up, created, unsure_urls)
            try:
                known = {hook["id"] for hook in baseline} | set(created)
                found = [hook for hook in (listing() if unsure_urls else [])
                         if hook["id"] not in known and hook["config"]["url"] in unsure_urls]
            except Stalled:
                raise
            except Exception as read_exc:
                failures.append(f"cannot identify newly created hooks: {read_exc}")
            finally:                # whatever the listing showed, or if it could not be read
                failures += [_unanswered(loop, url, found) for url in sorted(unsure_urls)]
            maybe = [hook["id"] for hook in found]
            failures += [
                f"hook {number} appeared while a hook's creation went unanswered. It may be that "
                "hook or someone else's, " + (
                    "and was taken to be that hook, to be deleted" if guess else
                    f"so it was left: `gh api -X DELETE repos/{loop['repo']}/hooks/{number}`")
                for number in maybe]
            if guess:
                created = [*created, *maybe]
            for hook_id in created:
                try:
                    gh.api(loop, f"/repos/{loop['repo']}/hooks/{hook_id}", method="DELETE",
                           login=login)
                    if any(hook["id"] == hook_id for hook in listing()):
                        raise config.ConfigError("still present after DELETE")
                except Stalled:
                    raise
                except Exception as rollback_exc:
                    failures.append(f"hook {hook_id}: {rollback_exc}")
    except Stalled as stop:
        failures.append(f"the hook cleanup was {stop}; hooks it created may still be there")
    return failures
