"""A pull request that comes onto the loop's base before a sweep saw it elsewhere is reviewed (#3630).

``opened`` against another branch is declined, and rightly. When its base is then changed to the
loop's (the author picked the wrong one, or its parent branch merged), GitHub sends ``edited``
with ``changes.base``: the last event it will send. If the watchdog happened to sweep in between,
the gate started one fresh review; if not, nothing ever did. The event names the base the PR left,
so both now start the same retarget: old reviews set aside, one review, retried by the sweep.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fresh_review_after_retarget as retarget  # noqa: E402
from diaktoros import transition  # noqa: E402

C, PUSHED = retarget.C, "d" * 40
FROM_PARENT = {"base": {"ref": {"from": "parent"}, "sha": {"from": retarget.B}}}


class UnobservedBaseChange(unittest.TestCase):
    def setUp(self):
        self.fix = retarget.FreshReviewTest()       # its real gate, sweep and ledger; not its tests
        self.addCleanup(self.fix.doCleanups)
        self.fix.setUp()
        self.fix.child["base"].update(ref="main", sha=retarget.A)      # moved; no sweep ever ran

    def edited(self, changes=FROM_PARENT, head=C) -> str:
        child = {**self.fix.child, "head": {**self.fix.child["head"], "sha": head}}
        said, _ = self.fix.run_gate(retarget.reviewer, {
            "action": "edited", "number": 184, "repository": {"full_name": retarget.REPO},
            "pull_request": child, "changes": changes})
        return said

    def hold(self, head=C):
        return transition.hold(self.fix.st, 184, head)

    def test_a_base_corrected_before_any_sweep_starts_one_fresh_review(self):
        for name, args in (("a title", {"changes": {"title": {"from": "old"}}}),
                           ("a redelivery from before a push", {"head": PUSHED})):
            self.edited(**args)
            self.assertEqual((self.fix.enqueued, self.hold()), ([], None), name)
        self.assertIn("fresh review enqueued", self.edited())
        self.edited()                                                   # a redelivery
        self.fix.sweep([self.fix.child])
        key = transition.turn_key(self.hold())
        self.assertTrue(key.startswith("retarget:parent:"), key)
        self.assertEqual(self.fix.enqueued, [("reviewer", 184, C, key)])

    def test_an_approval_given_on_the_old_base_does_not_count_and_a_review_on_this_one_does(self):
        self.assertEqual(self.fix.reviews[-1]["state"], "APPROVED")
        self.edited()
        self.assertEqual(transition.effective_reviews(self.fix.loop, self.fix.st, 184, C,
                                                      self.fix.reviews), [])
        # At another head the reviewer already has the host's receipt for a review on ``main``.
        self.fix.child["head"]["sha"] = PUSHED
        self.fix.reviews.append({**retarget.review(30, "APPROVED", minute=9), "commit_id": PUSHED})
        self.fix.receipt(30, "APPROVED", head=PUSHED)
        self.edited(head=PUSHED)
        self.assertIsNone(self.hold(PUSHED))
        self.assertEqual(len(self.fix.enqueued), 1)

    def test_a_review_that_could_not_be_queued_is_queued_by_the_next_sweep(self):
        self.fix.enqueue_error = OSError("the run ledger is locked")
        self.assertIn("fresh review retry", self.edited())
        self.fix.enqueue_error = None
        self.fix.sweep([self.fix.child])
        self.assertEqual(self.hold()["fresh_review"]["state"], "enqueued")
        self.assertEqual(len(self.fix.ledger_rows()), 1)

    def test_a_draft_is_reviewed_once_it_is_ready(self):
        self.fix.child["draft"] = True
        self.edited()
        self.assertEqual(self.fix.enqueued, [])
        self.fix.child["draft"] = False
        self.fix.sweep([self.fix.child])
        self.assertEqual(len(self.fix.enqueued), 1)


if __name__ == "__main__":
    unittest.main()
