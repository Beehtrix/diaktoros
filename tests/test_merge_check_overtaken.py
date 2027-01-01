"""#4030: a refresh never posts over a check that was decided after its own reads began.

On 2026-12-31 an approval turned ``diaktoros/review`` green while a watchdog sweep was between
reading the pull request and posting its check; the sweep then set the approved head back to "not
approved", and the required check kept it from merging until the next sweep. The same order with a
change request would leave a green check on it.

Driven through the watchdog's sweep, with the verdict's own refresh run between the sweep's reads
and its writes.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_ready_reads_shared as shared  # noqa: E402
from diaktoros import merge_check  # noqa: E402

HEAD, PUSHED = shared.head(7), shared.head(7, 1)


class Overtaken(shared.Fixture):
    def post_states(self, number=7):
        return [state for n, _sha, state, _text in self.posted if n == number]

    def sweep_with(self, *events):
        """One sweep with each event, in turn, after its reads (of every PR, then of those it
        reads again) and before it writes; what it logged."""
        left, real = list(events), merge_check._blocked_counts

        def after_the_reads(*args):
            event = left.pop(0) if left else None
            if event:
                event()
            return real(*args)
        with mock.patch.object(merge_check, "_blocked_counts", side_effect=after_the_reads), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(err):
            self.sweep()
        self.assertEqual(left, [], "every event came")
        return err.getvalue()

    def its_own_refresh(self):
        merge_check.refresh(self.loop_with(True, True), self.st, {7})

    def first(self, approved=True, verdict="APPROVED"):
        """What a sweep posts before the story begins."""
        self.approved[7], self.verdicts[7] = approved, verdict
        self.sweep()
        self.posted.clear()

    def test_an_approval_that_lands_between_a_sweeps_reads_and_its_write_stays_green(self):
        self.first(approved=False)
        self.red.add(7)         # so the sweep has something of its own to post

        def approved():
            self.approved[7] = True
            self.red.discard(7)
            self.its_own_refresh()
        self.sweep_with(approved)
        self.assertEqual(self.post_states(), ["success"])
        self.assertEqual(merge_check.posted_state(self.st, 7, HEAD), "success")

    def test_nor_does_an_older_success_replace_a_change_request(self):
        self.first(approved=False)
        self.approved[7] = True                 # the sweep reads this approval

        def changes_requested():
            self.verdicts[7] = "CHANGES_REQUESTED"
            self.its_own_refresh()
        self.sweep_with(changes_requested)
        self.assertEqual(self.post_states(), ["failure"])
        self.assertEqual(merge_check.posted_state(self.st, 7, HEAD), "failure")

    def test_nor_when_the_change_requests_own_post_failed(self):
        self.first(approved=False)
        self.approved[7] = True

        def changes_requested_while_github_is_down():
            self.verdicts[7] = "CHANGES_REQUESTED"
            with mock.patch.object(merge_check, "post", return_value=(None, "HTTP 502")):
                self.its_own_refresh()
        self.sweep_with(changes_requested_while_github_is_down)
        self.assertEqual(self.post_states(), ["failure"], "read again, and posted by the sweep")

    def test_nor_when_the_newer_refresh_found_its_check_posted_already(self):
        self.first(verdict="CHANGES_REQUESTED")
        self.verdicts[7] = "APPROVED"           # which only the sweep reads

        def changes_requested_again():
            self.verdicts[7] = "CHANGES_REQUESTED"
            self.its_own_refresh()
        self.sweep_with(changes_requested_again)
        self.assertEqual(self.post_states(), [], "the failure is there and is right")
        self.assertEqual(merge_check.posted_state(self.st, 7, HEAD), "failure")

    def test_a_push_meanwhile_keeps_its_own_record(self):
        self.first()
        self.red.add(7)

        def pushed():
            self.red.discard(7)
            self.prs[7] = self.open_pr(7, version=1)
            merge_check.mark_pending(self.loop_with(True, True), self.st, 7, PUSHED, "review queued")
        self.sweep_with(pushed)
        self.assertEqual({sha for n, sha, *_ in self.posted if n == 7}, {PUSHED},
                         "nothing more is posted at the old head")
        self.assertTrue(merge_check.has_head(self.st, 7, PUSHED))

    def test_the_other_pull_requests_are_posted_and_not_read_again(self):
        self.first()
        self.red.update({5, 7})
        self.sweep_with(self.its_own_refresh)
        self.assertEqual(self.post_states(5), ["failure"])
        self.assertEqual(self.post_states(7), ["failure"])
        self.assertEqual((self.by_pr["reviews", 5], self.by_pr["reviews", 7]), (1, 3),
                         "7: the sweep, the verdict's refresh, and once more")

    def test_a_pull_request_overtaken_every_time_is_left_to_the_newer_one(self):
        self.first()
        self.red.add(7)
        path, count = self.st.dir / merge_check.FILE, [0]

        def another_writer():
            count[0] += 1
            memory = self.st.kv_get(path, {})
            self.st.kv_set(path, {**memory, "7": {**memory["7"], "by": str(count[0])}})
        said = self.sweep_with(*[another_writer] * (1 + merge_check.READ_AGAIN))
        self.assertEqual(self.post_states(), [])
        self.assertIn("reading it again", said)
        self.assertIn("left as it is", said)
        self.sweep()
        self.assertEqual(self.post_states(), ["failure"], "the next sweep posts what is so now")


if __name__ == "__main__":
    unittest.main()
