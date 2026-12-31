"""The ``diaktoros.run_supervisor`` commands printed for the operator to paste (#3569).

Every notice, ``status``/``explain`` line and refusal that names one builds it here, so it runs as
printed from any directory on the host that printed it: this process's own Python and Hermes
home, the plugin's folder on ``PYTHONPATH``, and the ledger's full path, each quoted for a shell. ``-P`` keeps another
checkout in the current directory from being imported instead.

These carry host paths, so they are for the operator's terminal and notices only. The Desktop page
gets ``ON_PAGE``, and text posted to GitHub names no host path (``ruled_wording.cite``).
"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

from . import claimant, config
from .config import launch

MODULE = "diaktoros.run_supervisor"
# The acknowledgement ``reconcile`` requires on macOS (``run_supervisor.recovery``).
NATIVE_ACK = "--acknowledge-native-descendants-stopped"
# What the Desktop page says in place of the ``reconcile`` command, which names host paths.
ON_PAGE = "the reconcile command `hermes dk status` prints for an uncertain run on the host"


def command(operation: str, db, *args: str) -> str:
    """The shell command that runs ``operation`` on ledger ``db`` with ``args``."""
    # The home too: a shell with another one would read other loops, so ``reconcile`` would settle
    # the run and keep its claim (``workers._release_claim``), and a named profile's is refused.
    home = launch.as_launched(config.home()).absolute()
    words = [sys.executable or "python3", "-P", "-m", MODULE, operation,
             str(Path(db).absolute()), *args]
    return (f"HERMES_HOME={shlex.quote(str(home))} "
            f"PYTHONPATH={shlex.quote(str(claimant.plugin_root()))} {shlex.join(words)}")


def reconcile(db, run: str) -> str:
    """The command that settles uncertain run ``run``; only ``REASON`` is the operator's to fill
    in. On macOS it carries the native acknowledgement: print ``native_step`` with it."""
    native = [NATIVE_ACK] if sys.platform == "darwin" else []
    return command("reconcile", db, str(run), "--reason", "REASON",
                   "--acknowledge-no-live-worker", *native)


def for_page(text: str, db, run: str) -> str:
    """``text`` for the Desktop page: its ``reconcile`` command for ``run`` as ``ON_PAGE``."""
    return text.replace(f"`{reconcile(db, run)}`", ON_PAGE)


def native_step() -> str:
    """What the operator must also do on macOS before ``reconcile``'s command, which attests it;
    ``""`` elsewhere."""
    return ("; on macOS, also stop its native processes (or reboot), which the command attests"
            if sys.platform == "darwin" else "")
