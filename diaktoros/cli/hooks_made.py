"""The repository webhooks a command created, by ID, for a caller that must take them back.

``apply --hooks`` creates what is missing and says so in lines. A caller that runs it as a verb
and may have to undo it (the wizard's webhooks part, #3378) must delete the hooks that run
created and no other: a hook with the same route name can be another installation's, made a
moment before. ``common._create_hooks`` notes each hook GitHub confirmed here; ``recording``
collects them for the length of a ``with``. While one is open, the cleanup inside that create
(``hook_rollback``) deletes confirmed hooks alone too, and names one it cannot be sure of.
"""
from __future__ import annotations

import contextlib

from .. import gh
from . import shield

class Made(list):
    """The IDs of the hooks created; ``unresolved``, the URLs of creates GitHub did not answer:
    it may still make one there, whatever hook is there now."""

    def __init__(self, *ids):
        super().__init__(*ids)
        self.unresolved: list[str] = []

    def take(self, other: Made) -> None:
        self.extend(other)
        self.unresolved += other.unresolved


_open: list[Made] = []


@contextlib.contextmanager
def recording():
    made = Made()
    _open.append(made)
    try:
        yield made
    finally:
        _open[:] = [each for each in _open if each is not made]


def post(loop: dict, body: dict, login: str | None, created: list, unsure: set) -> bool:
    """POST one hook; whether GitHub confirmed it. Its ID goes onto ``created`` and to every
    recording. ``unsure`` holds the hook's URL from before the POST until GitHub has answered,
    yes or a refusal (4xx): only an unanswered POST may have made a hook nobody has the ID of.

    A Ctrl-C cannot come between GitHub's answer and that bookkeeping, however long the POST
    took (``shield.deferred`` and ``awaited``): it is delivered after, or, with the POST still
    out after the shield's grace, it gives the POST up (``shield.GaveUp``, which leaves here
    carrying the hook's ``url``). The POST itself goes on, and ``hook_rollback`` settles it."""
    url = body["config"]["url"]
    unsure.add(url)
    with shield.deferred() as held:
        try:
            result, status = shield.awaited(lambda: (gh.api(
                loop, f"/repos/{loop['repo']}/hooks", method="POST", body=body, login=login),
                gh.last_status()), held)
        except shield.GaveUp as gave_up:
            gave_up.url = url
            raise
        made = isinstance(result, dict) and isinstance(result.get("id"), int)
        if made:
            created.append(result["id"])
            note(result["id"])
        if made or (result is None and 400 <= (status or 0) < 500):
            unsure.discard(url)
    return made


def tracked() -> bool:
    """Whether a caller is recording: it deletes by these IDs, so nothing is to be guessed."""
    return bool(_open)


def note(hook_id: int) -> None:
    for made in _open:
        made.append(hook_id)


def unresolved(url: str) -> None:
    for made in _open:
        made.unresolved.append(url)


def unanswered(what: str, repo: str, url: str, there: list) -> str:
    """What is said of a create for ``url`` that GitHub did not answer. Of ``there``, hooks this
    run has no ID for, one at ``url`` may be it, or someone else's with it still to come."""
    ids = " or ".join(str(hook["id"]) for hook in there if hook["config"]["url"] == url)
    return (f"the create of the {what} for {url} got no answer and GitHub may still make it"
            + (f", unless {what} {ids} is it" if ids else "")
            + f". The address does not show whose a {what} is: look at those there (`gh api "
            f"repos/{repo}/hooks`), now and again later, and delete only one this run made")
