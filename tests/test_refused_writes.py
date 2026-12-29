"""A write GitHub refused with a 4xx wrote nothing, and is recorded so (#3629).

``gh.refused``, ``gh.write_outcome`` and ``broker.BrokerNotSent`` state the rule, and the reader's issue filings keep
it. The seats' own writes did not: a refused review was read back for three minutes and then held
its pull request ``uncertain``; a refused answers comment, issue or issue comment was "may be
posted", never sent again. A 5xx or no answer stays unknown, as before.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_filed_issues as filed  # noqa: E402
import test_fixer_answers as answers  # noqa: E402
from diaktoros import gh, run_supervisor  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from review_receipt_fixture import ReceiptFixture  # noqa: E402

FORBIDDEN = (403, "Resource not accessible by personal access token")
LIMITED = (403, "API rate limit exceeded for user ID 1")
INVALID = (422, "Validation Failed")
BROKEN = (502, "Server Error")


def answer(status, message):
    """``gh.api``'s answer to a request that GitHub answered with ``status``."""
    gh._LAST.status, gh._LAST.unsent = status, False
    gh._LAST.error = f'HTTP {status} {{"message": "{message}"}}'


def refusing(ending, *refusal):
    """The fixture's GitHub, which answers a POST to a path with ``ending`` by ``refusal``."""
    real = gh.api

    def api(loop, path, method="GET", body=None, login=None):
        if method == "POST" and path.endswith(ending):
            return answer(*refusal)
        return real(loop, path, method, body, login)
    return mock.patch.object(gh, "api", side_effect=api)


class RefusedReview(ReceiptFixture):
    def last_status(self):
        return getattr(gh._LAST, "status", None)

    def end(self, status, message):
        """The run's end when GitHub answers the review POST so: ``(state, error, receipt)``."""
        real = self.api

        def api(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/pulls/7/reviews"):
                self.posts += 1
                return answer(status, message)
            return real(loop, path, method, body, login)
        self.listed = []
        with mock.patch.object(self, "api", api):
            state = self.turn()
        return state, self.run_row()["error"], self.receipt()

    def test_a_refused_review_fails_with_githubs_reason_and_holds_nothing(self):
        for refusal in (FORBIDDEN, INVALID):
            with self.subTest(refusal=refusal):
                self.setUp()
                state, error, receipt = self.end(*refusal)
                self.assertEqual((state, receipt), ("failed", None))
                self.assertIn(refusal[1], error)
                self.assertEqual((self.posts, self.list_reads), (1, 0))   # nothing to read back
                with self.sup._connect() as con:                   # no write: it may be retried
                    self.assertIsNone(run_supervisor.write_records(con, self.run_id))

    def test_a_rate_limited_review_is_tried_again_later(self):
        state, error, receipt = self.end(*LIMITED)
        self.assertEqual((state, receipt), ("waiting", None))
        self.assertIn("rate limit", error)

    def test_an_unanswered_review_is_still_unknown(self):
        state, _, receipt = self.end(*BROKEN)
        self.assertEqual((state, receipt), ("uncertain", ("claimed", None)))


class RefusedFiling(filed.Base):
    def file(self, *refusal):
        """The reviewer files one issue; GitHub answers ``refusal``. The seat's answer."""
        self.sup, self.run_id = self.run_row()
        self.server = self.broker(self.run_id)
        with refusing("/issues", *refusal):
            return self.again()

    def again(self):
        return self.send(self.server, title="Docs drift in observer.md", body="see x/y.py:1",
                         labels=["bug"])

    def writes(self):
        with self.sup._connect() as con:
            return run_supervisor.write_records(con, self.run_id)

    def test_a_refused_filing_is_not_filed_and_can_be_filed_later(self):
        said = self.file(*FORBIDDEN)
        self.assertIn("nothing was filed", said["error"])
        self.assertNotIn("not accessible", said["error"])           # GitHub's words stay here
        self.assertIsNone(self.writes())
        self.assertEqual(self.again(), {"ok": True, "result": {"accepted": True, "issue": 301}})
        with self.sup._connect() as con:
            self.assertEqual([tuple(r) for r in con.execute(
                "SELECT state,error,issue_number FROM filed_issues ORDER BY seq")],
                [("denied", f"HTTP 403: {FORBIDDEN[1]}", None), ("posted", None, 301)])

    def test_an_unanswered_filing_is_still_unknown_and_never_filed_again(self):
        self.assertIn("outcome is unknown", self.file(*BROKEN)["error"])
        self.assertIsNotNone(self.writes())
        self.assertIn("already filed", self.again()["error"])


class RefusedAnswers(answers.Base):
    def dispute(self, *refusal):
        with refusing("/issues/7/comments", *refusal), self.serving() as server:
            said = self.send(server, {"operation": "request_review", "body": "Not a defect.\n",
                                      "verdict": "DISPUTE"})
            return said, server.completed

    def test_a_refused_dispute_is_not_one_the_pr_carries(self):
        said, completed = self.dispute(*FORBIDDEN)
        self.assertEqual((said["ok"], completed), (False, False))
        self.assertIn("answers comment denied", said["error"])
        [row] = self.ledger()
        self.assertEqual(row["state"], "denied")
        self.assertIn(FORBIDDEN[1], row["error"])
        with ledger.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT comment FROM disputes").fetchone(), ("denied",))

    def test_an_unanswered_dispute_may_be_posted(self):
        said, completed = self.dispute(*BROKEN)
        self.assertEqual((said["result"]["answers"], completed), ("uncertain", True))


if __name__ == "__main__":
    unittest.main()
