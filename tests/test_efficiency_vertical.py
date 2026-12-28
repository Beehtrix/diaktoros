#!/usr/bin/env python3
"""tools/efficiency.py measures this version with a real Hermes in the real sandbox (#3489).

A change that breaks the scripted cycle (an event no longer acted on, a request the scripted
GitHub cannot answer) fails here, on the pull request that makes it, and not at the release that
needs the numbers. ``test_efficiency.py`` holds what the script refuses to count."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import shutil
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import efficiency  # noqa: E402


@_home_guard.needs_real_hermes(bool(shutil.which("bwrap")), reason="offline sandbox prerequisites absent")
class ThisVersion(unittest.TestCase):
    def test_both_scenarios_end_right_and_are_counted(self):
        hermes = _home_guard.HERMES_AGENT_SOURCE
        assert hermes is not None
        scenarios = efficiency.measure("HEAD", hermes)["scenarios"]
        cycle, idle = (efficiency.figures(scenarios[name]) for name in ("Full cycle", "Idle sweep"))
        for figures in (cycle, idle):
            for name in ("  reads", "  writes", "GitHub calls that spend"):
                self.assertGreater(figures[name], 0, name)
        self.assertEqual(scenarios["Full cycle"]["fix"]["git"], {"worker": {"fetch": 1, "push": 1}})
        self.assertLess(idle["GitHub calls that spend"], cycle["GitHub calls that spend"])


if __name__ == "__main__":
    unittest.main()
