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

_open: list[list[int]] = []


@contextlib.contextmanager
def recording():
    made: list[int] = []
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
    out after the shield's grace, it gives the POST up, and that is the unanswered case."""
    url = body["config"]["url"]
    unsure.add(url)
    with shield.deferred() as held:
        result, status = shield.awaited(lambda: (gh.api(
            loop, f"/repos/{loop['repo']}/hooks", method="POST", body=body, login=login),
            gh.last_status()), held)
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
