"""A loop on a repository whose GitHub name has capitals (#3626). ``config.normalize`` lowercases the loop's
``repo``; GitHub's ``full_name`` keeps the owner's casing, whatever casing the request used."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import tempfile
import unittest
from unittest import mock

from diaktoros import (base_merge, broker, ci_tests, config, fix_restart, gh, observer, review_only_conflict,
                       review_receipt, safe_push, situation, trusted_fetch)

NAME = "Acme/Widgets"
HEAD, BASE = "a" * 40, "b" * 40


def pull(base=NAME, head=NAME, **extra):
    return {"number": 7, "state": "open", "draft": False, "user": {"login": "fix"},
            "base": {"ref": "main", "sha": BASE, "repo": {"full_name": base}},
            "head": {"ref": "fix-7", "sha": HEAD, "repo": {"full_name": head}}, **extra}


class MixedCaseRepo(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.loop = config.normalize({
            "repo": NAME, "fixers": ["fix"], "reviewers": ["rev"], "read_token": "reader",
            "review_only": ["guest"], "tokens": {}, "state_dir": state.name,
            "seats": {"reviewer": {"profile": "r", "login": "rev", "route": "w-review"},
                      "fixer": {"profile": "f", "login": "fix", "route": "w-fix"}}})
        self.repo = self.loop["repo"]
        self.pr = pull()

    def api(self, loop, path, *args, **kwargs):
        """GitHub answers the lowercase path, and names the repository in the owner's casing."""
        if path == f"/repos/{self.repo}/pulls/7":
            return self.pr
        if path == f"/repos/{self.repo}/actions/jobs/5":
            return {"id": 5, "head_sha": HEAD, "run_id": 6}
        if path == f"/repos/{self.repo}/actions/runs/6":
            return {"id": 6, "head_sha": HEAD, "head_repository": self.pr["head"]["repo"]}
        raise AssertionError(path)

    def live_pr(self):
        return broker._live_pr(self.loop, self.repo, 7, HEAD, "fix-7")

    def fetch(self):
        with mock.patch.object(trusted_fetch, "_json", return_value=self.pr):
            trusted_fetch._live_head(self.loop, self.repo, 7, HEAD, "fix-7", "reader")

    def test_a_turn_can_be_claimed_fetched_and_written_back(self):
        # In a turn's order: the claim's generation, the source fetch, the broker's live check.
        self.assertIn(HEAD, review_receipt.generation_for(self.pr, self.loop, 7, HEAD))
        self.fetch()
        with mock.patch.object(gh, "api", self.api):
            self.assertEqual(self.live_pr(), self.pr)

    def test_the_host_reads_the_pr_as_its_own_branch(self):
        self.assertEqual(observer.base_identity(self.loop, self.pr), BASE)
        self.assertIsNotNone(situation._fields(self.pr, self.repo))
        with mock.patch.object(safe_push, "dry_merge", side_effect=safe_push.broker.BrokerDenied("no")):
            facts = review_only_conflict.assess(self.loop, 7, HEAD, self.pr)
        self.assertFalse(facts["fork"])
        with mock.patch.object(config, "unattended_fixer_push_enabled", return_value=True), \
                mock.patch.object(base_merge, "in_flight", return_value="a turn is running"):
            self.assertEqual(base_merge._waits(self.loop, None, 7, HEAD, self.pr, []),
                             "a turn is running")
        with mock.patch.object(gh, "api", self.api):
            self.assertIsNotNone(ci_tests._job_at_head(self.loop, 5, HEAD))
            self.pr = pull(user={"login": "guest"})
            safe_push._authorize_update(self.loop, self.repo, 7, HEAD, "fix-7", "reader", False)

    def test_a_closed_issue_fix_can_be_restarted_from(self):
        closed = pull(state="closed", merged=False, merged_at=None)
        closed["head"]["ref"] = config.ISSUE_FIX_BRANCH.format(number=3)
        self.assertEqual(fix_restart._closed_head(self.loop, 3, 7, closed), HEAD)

    def test_another_repository_is_still_refused(self):
        for pr in (pull(base="Other/Widgets"), pull(head="Other/Widgets"), pull(head=None)):
            with self.subTest(base=pr["base"]["repo"], head=pr["head"]["repo"]):
                self.pr = pr
                with self.assertRaises(review_receipt.ReceiptDenied):
                    review_receipt.generation_for(pr, self.loop, 7, HEAD)
                with self.assertRaises(trusted_fetch.FetchDenied):
                    self.fetch()
                with mock.patch.object(gh, "api", self.api), self.assertRaises(broker.BrokerDenied):
                    self.live_pr()
                self.assertIsNone(situation._fields(pr, self.repo))


if __name__ == "__main__":
    unittest.main()
