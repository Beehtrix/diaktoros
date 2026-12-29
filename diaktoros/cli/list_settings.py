"""List settings on the command line, on every path that sets a setting: ``init`` and ``setup``
(the flag, repeated, else the plugin setting) and ``set`` (the flag replaces the list, the
``--no-…`` flag clears it). The form, ``apply``, ``show`` and the loop file's check are where every
other setting's are.

- ``ci_setup_steps`` (#670, review of #3092 F7): the exact names of the workflow steps that count
  as setup for the infrastructure rerun (``ci_infra``).
- ``release_signers`` (#3488): the agents ``hermes dk release`` tells apart by signature.
- ``release_code`` (#3488): the files whose changed lines it counts.
"""
from __future__ import annotations

from typing import Callable, NamedTuple

from ..config import lists


class ListSetting(NamedTuple):
    key: str
    flag: str
    clear: str
    help: str
    clear_help: str
    split: Callable[[object], list]
    check: Callable[[object, str], list]
    metavar: str = "NAME"

    def given(self, args) -> list | None:  # noqa: ANN001
        return getattr(args, self.flag.lstrip("-").replace("-", "_"), None)

    def cleared(self, args) -> bool:  # noqa: ANN001
        return bool(getattr(args, self.clear.lstrip("-").replace("-", "_"), False))

    def asked(self, args, d: dict) -> list:  # noqa: ANN001
        """The flags, else the plugin setting (``d``), not yet checked."""
        given = self.given(args)
        return self.split(d.get(self.key)) if given is None else given


SETTINGS = (
    ListSetting("ci_setup_steps", "--ci-setup-step", "--no-ci-setup-steps",
                "a workflow step, named exactly as GitHub shows it, that counts as setup: a PR job "
                "that failed there before any test ran is infrastructure, rerun once (#670); a "
                "step not listed is a test step, whatever its name (repeat it)",
                "clear the list: only GitHub's own steps and the checkout, setup-* and cache "
                "actions count as setup",
                lists.split_check_names, lists.check_ci_setup_steps),
    ListSetting("release_signers", "--release-signer", "--no-release-signers",
                "an agent that signs its pull requests' descriptions with a line of its own, "
                "`— NAME` or `--NAME`: `release` counts the pull requests of an account several "
                "agents share by who signed them (#3488) (repeat it)",
                "clear the list: `release` reads no signature",
                lists.split_human_paths, lists.check_release_signers),
    ListSetting("release_code", "--release-code", "--no-release-code",
                "a glob naming the repository's production code, such as 'src/*' (`*` crosses "
                "`/`): `release` counts the lines added and removed in the files it matches "
                "(#3488) (repeat it)",
                "clear the list: `release` counts no lines",
                lists.split_human_paths, lists.check_release_code, "GLOB"),
)


def add(parser, *, replaces: bool = False) -> None:  # noqa: ANN001
    """Each setting's flag; with ``replaces`` (``set``) it replaces the list, and the ``--no-…``
    flag clears it."""
    for setting in SETTINGS:
        if not replaces:
            parser.add_argument(setting.flag, action="append", default=None, metavar=setting.metavar,
                                help=setting.help + " (default: the plugin setting, else none)")
            continue
        group = parser.add_mutually_exclusive_group()
        group.add_argument(setting.flag, action="append", default=None, metavar=setting.metavar,
                           help=setting.help + "; replaces the list")
        group.add_argument(setting.clear, action="store_true", help=setting.clear_help)


def init_values(args, d: dict) -> dict:  # noqa: ANN001
    """``init``'s lists, checked, or ConfigError."""
    return {setting.key: setting.check(setting.asked(args, d), setting.flag) for setting in SETTINGS}


def setup_argv(args, d: dict) -> list[str]:  # noqa: ANN001
    """What ``setup`` hands ``init``: each name as asked, else the plugin setting's."""
    return [f"{setting.flag}={name}" for setting in SETTINGS for name in setting.asked(args, d)]


def set_changes(args, loop: dict, changes: dict) -> None:  # noqa: ANN001
    """``set``: each new list into ``changes`` when it moves; ConfigError when it is refused."""
    for setting in SETTINGS:
        cleared = setting.cleared(args)
        if setting.given(args) is None and not cleared:
            continue
        names = setting.check([] if cleared else setting.given(args), setting.flag)
        if names != (loop.get(setting.key) or []):
            changes[setting.key] = names
