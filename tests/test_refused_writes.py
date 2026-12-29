"""A write GitHub refused with a 4xx wrote nothing, and is recorded so (#3629).

``gh.refused``, ``gh.write_outcome`` and ``broker.BrokerNotSent`` state the rule, and the reader's issue filings keep
it. The seats' own writes did not: a refused review was read back for three minutes and then held
its pull request ``uncertain``; a refused answers comment, issue or issue comment was "may be
posted", never sent again. A 5xx or no answer stays unknown, as before.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_filed_issues as filed  # noqa: E402
import test_fixer_answers as answers  # noqa: E402
import test_fixer_gating as gating  # noqa: E402
import test_issue_fix as issue_fix  # noqa: E402
import test_ruled_round_scope as ruled_scope  # noqa: E402
from diaktoros import fixer_answers, gh, run_supervisor  # noqa: E402
from diaktoros.broker import ipc  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turn_prompts  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from review_receipt_fixture import ReceiptFixture  # noqa: E402

FORBIDDEN = (403, "Resource not accessible by personal access token")
LIMITED = (403, "API rate limit exceeded for user ID 1")
INVALID = (422, "Validation Failed")
BROKEN = (502, "Server Error")
TIMED_OUT = (408, "Request Timeout")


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

    def handed_off(self, *refusal, comments=None):
        """A push whose answers comment GitHub refuses, then the next reviewer's PR record.
        ``comments``: how that turn's own read of the PR's comments ends, when it fails."""
        with refusing("/issues/7/comments", *refusal), self.serving() as server:
            self.send(server, {"operation": "push", "manifest": answers.manifest()})
            said = self.send(server, {"operation": "request_review", "body": answers.ANSWERS})
        return said, self.record(comments)

    def record(self, comments=None):
        read = {"return_value": comments} if comments else {"wraps": gh.issue_comments_read}
        with mock.patch.object(run_supervisor, "production_ledger", return_value=self.db), \
                mock.patch.object(gh, "issue_comments_read", **read):
            prompt = turn_prompts.isolated_prompt(
                self.loop, {"seat": "reviewer", "repo": answers.REPO, "pr": 7,
                            "head": answers.NEW_HEAD},
                self.fake.reviews, change=pr_facts.PRChange("## The change", ""))
        return prompt.split("## PR record", 1)[1]

    def test_a_pushed_fix_is_still_reviewed_and_its_refused_answers_reach_the_reviewer(self):
        said, record = self.handed_off(*FORBIDDEN)
        self.assertEqual(said["result"]["answers"], "denied")            # the seat is told
        self.assertEqual([p.rsplit("/", 1)[1] for p, _, _ in self.fake.posts()],
                         ["requested_reviewers"])                        # the push gets its review
        self.assertEqual(self.ledger()[0]["state"], "denied")
        self.assertIn("src/fix.py:3 — fixed", record)
        self.assertIn("which could not be posted as a PR comment", record)

    def test_the_refused_answers_reach_the_reviewer_when_the_comments_cannot_be_read(self):
        _said, record = self.handed_off(*FORBIDDEN, comments=(None, "HTTP 502"))
        self.assertIn("answers could not be read for this turn", record)
        self.assertIn("src/fix.py:3 — fixed", record)
        with mock.patch.object(run_supervisor, "production_ledger", return_value=self.db):
            own = pr_facts.pr_record(self.loop, {"seat": "fixer", "repo": answers.REPO, "pr": 7},
                                     self.fake.reviews)
        self.assertNotIn("src/fix.py:3 — fixed", own)       # the fixer's record shows no answers

    def test_the_fixers_status_of_each_finding_is_shown_with_them(self):
        # #3820: the comment would have carried the host's line; the ledger keeps it beside the text.
        self.handed_off(*FORBIDDEN)
        line = "**Fixer's status of each finding** (host-checked against the open findings): F1 "
        for stored, shown in (('{"F1": "not-fixed"}', line + "not fixed"), ('{"F1": 7}', "")):
            with ledger.connect(self.db) as con:
                con.execute("UPDATE fixer_answers SET statuses=?", (stored,))
            record = self.record()
            self.assertIn("src/fix.py:3 — fixed", record)
            self.assertEqual((shown in record, line in record), (True, bool(shown)), stored)

    def test_a_ledger_that_cannot_be_read_puts_the_review_off(self):
        folder = Path(self.db).parent
        (folder / "garbage").write_text("not a database, though it is a file")
        for ledger_path in (folder, folder / "garbage", folder / "gone"):
            with self.subTest(ledger_path.name), \
                    mock.patch.object(run_supervisor, "production_ledger", return_value=ledger_path), \
                    self.assertRaises(run_supervisor.RetryableError):
                pr_facts.pr_record(self.loop, {"id": "r1", "seat": "reviewer", "repo": answers.REPO,
                                               "pr": 7}, self.fake.reviews, [])

    def test_the_answers_reach_the_reviewer_when_their_refusal_was_not_recorded(self):
        with mock.patch.object(run_supervisor.Supervisor, "answers_status", side_effect=OSError):
            said, record = self.handed_off(*FORBIDDEN)
        self.assertEqual((said["result"]["answers"], self.ledger()[0]["state"]), ("denied", "posting"))
        self.assertIn("src/fix.py:3 — fixed", record)
        self.assertIn("whose PR comment the host could not confirm", record)

    def test_answers_of_unknown_outcome_are_shown_once_and_not_said_to_be_refused(self):
        said, record = self.handed_off(*BROKEN)
        self.assertEqual(said["result"]["answers"], "uncertain")
        self.assertIn("whose PR comment the host could not confirm", record)
        body = fixer_answers.answers_comment_body(answers.ANSWERS, head=answers.NEW_HEAD,
                                                  base=answers.HEAD, run_id="r1")
        landed = {"user": {"login": "fix"}, "body": body, "created_at": "2026-01-02T00:00:00Z"}
        record = self.record(([landed], ""))               # the comment had landed after all
        self.assertEqual(record.count("src/fix.py:3 — fixed"), 1)
        self.assertIn("published through the broker", record)


def fixture(case, kind):
    """Another module's fixture, set up for ``case`` without running that module's tests here."""
    made = kind()
    case.addCleanup(made.doCleanups)
    made.setUp()
    return made


class RefusedIssueComment(unittest.TestCase):
    """The issue fixer's one comment: its question, its plan, or why it could not fix."""

    def comment(self, *refusal):
        fix = fixture(self, issue_fix.BrokerWrite)
        with refusing("/issues/12/comments", *refusal), \
                self.assertRaises(ipc.ProtocolError) as caught:
            fix.server._dispatch(json.dumps({"operation": "issue_comment",
                                             "body": "Needs a decision."}).encode())
        return str(caught.exception), fix.sup.issue_fix_result(fix.run_id)

    def test_a_refused_comment_is_denied_and_says_why(self):
        said, result = self.comment(*FORBIDDEN)
        self.assertIn("nothing was posted", said)
        self.assertEqual(result["state"], "denied")
        self.assertIn(FORBIDDEN[1], result["error"])

    def test_an_unanswered_comment_is_still_unknown(self):
        for refusal in (BROKEN, TIMED_OUT):
            with self.subTest(refusal=refusal):
                said, result = self.comment(*refusal)
                self.assertIn("outcome is unknown", said)
                self.assertEqual(result["state"], "uncertain")


class RefusedFilingInARuledRound(unittest.TestCase):
    """#2959: a ruled round's finding may be ``deferred`` with no number when this review's own
    filing could give none, which a refusal is."""
    def setUp(self):
        self.round = fixture(self, ruled_scope.Deferred)
        self.db = self.round.db
        self.round.grant(key=self.round.key(self.round.rejected()))

    def bare(self):
        """The broker's answer to a ``deferred`` that names no issue."""
        return self.round.check("F1: fixed\nF2: deferred")

    def filing(self, run, state, head=ruled_scope.NEXT, seat="reviewer"):
        """``run``, the only running turn, whose one filing at ``head`` ended ``state``."""
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='succeeded' WHERE state='running'")
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated,launch_intent) VALUES(?,?,?,7,?,?,'running',0,?,0,0,1)",
                        (run, run, gating.REPO, ruled_scope.NEXT, seat, run))
            if state:
                con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,"
                            "depth,state,created,updated) VALUES(?,1,?,7,?,?,?,1,'recorded',0,0)",
                            (run, gating.REPO, head, run, run))
        if state == "denied":
            run_supervisor.Supervisor(self.db).filed_issue_refused(run, 1, "HTTP 403")

    def test_only_this_reviews_own_refused_filing_gives_leave(self):
        self.filing("own", "denied")
        self.assertEqual(self.bare(), "")
        self.filing("later", None)                       # an earlier review's refusal
        self.assertIn("needs the number", self.bare())
        self.filing("under-way", "recorded")             # its POST has not ended
        self.assertIn("needs the number", self.bare())
        self.filing("old-head", "denied", head=gating.HEAD)
        self.assertIn("needs the number", self.bare())
        self.filing("ruling", "denied", seat="adjudicator")
        self.assertIn("needs the number", self.bare())


class Rule(unittest.TestCase):
    def test_a_408_is_an_unknown_outcome_and_every_other_4xx_a_refusal(self):
        for status in (400, 401, 403, 404, 410, 422, 429, 499):
            self.assertTrue(gh.refused(status), status)
            self.assertIn("did not take effect", gh.write_outcome("POST", "/x", status))
        for status in (None, 200, 408, 500, 502):
            self.assertFalse(gh.refused(status), status)
            self.assertIn("outcome is unknown", gh.write_outcome("POST", "/x", status))


if __name__ == "__main__":
    unittest.main()
