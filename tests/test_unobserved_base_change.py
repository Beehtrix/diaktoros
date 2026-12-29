"""A pull request that comes onto the loop's base before a sweep saw it elsewhere is reviewed (#3630).

``opened`` against another branch is declined, and rightly. When its base is then changed to the
loop's (the author picked the wrong one, or its parent branch merged), GitHub sends ``edited``
with ``changes.base``: the last event it will send. If the watchdog happened to sweep in between,
the gate starts one review; if not, nothing ever did.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402

FROM_DEV = {"base": {"ref": {"from": "dev"}, "sha": {"from": "d" * 40}}}


class UnobservedBaseChange(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._env = dict(os.environ)
        t.HOST = t.start_sink()
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={"7": t.pr(7, base="dev")})
        kind, _, err = t.run("gate_reviewer.py", t.pr_payload(7, action="opened", base="dev"))
        self.assertEqual((kind, self.queued()), ("SILENT", False), err)

    def queued(self) -> bool:
        """The gate asked for a review turn: with no private runtime it is held in the queue."""
        return t.held("reviewer", 7, t.HEAD_A)

    def edited(self, changes, live=None, **payload) -> str:
        t.set_prs({"7": live or t.pr(7)})
        kind, _, err = t.run("gate_reviewer.py",
                             {**t.pr_payload(7, action="edited", **payload), "changes": changes})
        self.assertEqual(kind, "SILENT", err)
        return err

    def test_the_base_corrected_before_any_sweep_starts_the_first_review(self):
        for name, changes, live, payload in (
                ("a title", {"title": {"from": "old"}}, t.pr(7), {}),
                ("moved on again", FROM_DEV, t.pr(7, base="dev"), {}),
                ("a draft", FROM_DEV, t.pr(7, draft=True), {"draft": True}),
                ("a stranger", FROM_DEV, t.pr(7, author="nobody"), {"author": "nobody"})):
            self.edited(changes, live=live, **payload)
            self.assertFalse(self.queued(), f"{name} starts no review")
        self.edited(FROM_DEV)
        self.assertTrue(self.queued())

    def test_a_head_that_has_its_verdict_is_not_reviewed_again(self):
        reviewed = {**t.pr(7), "reviews": [t.review(t.REVIEWER)]}
        self.edited(FROM_DEV, live=reviewed)
        self.assertFalse(self.queued())
        last = json.loads((t.STATE_DIR / "gate-decisions.jsonl").read_text().splitlines()[-1])
        self.assertIn("already has a reviewer's verdict", last["reason"])


if __name__ == "__main__":
    unittest.main()
