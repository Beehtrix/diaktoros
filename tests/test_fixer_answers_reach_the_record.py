"""The PR record holds the fixer's answers written at a head no review was made at."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from diaktoros import fixer_answers, merge_only, run_supervisor  # noqa: E402
from diaktoros.run_supervisor import pr_facts, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO = "acme/w"
H1, MERGED, H2 = "1" * 40, "2" * 40, "3" * 40
LOOP = {"id": "w", "repo": REPO, "base": "main", "cap": 3, "read_token": "read",
        "fixers": ["fix"], "reviewers": ["rev"], "reviewer_seat": "rev",
        "seats": {"reviewer": {"login": "rev"}, "fixer": {"login": "fix"}}}


def verdict(review_id, head, at="2026-12-01T10:00:00Z"):
    return {"id": review_id, "user": {"login": "rev"}, "state": "CHANGES_REQUESTED",
            "commit_id": head, "submitted_at": at, "body": f"F1: fault {review_id}"}


class Record(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sup = run_supervisor.Supervisor(Path(tmp.name) / "runs.sqlite")
        db = mock.patch.object(run_supervisor, "production_ledger", return_value=self.sup.db)
        db.start()
        self.addCleanup(db.stop)

    def answers(self, base, *, key="", verdict_id=None, text="F1: fixed, see tests/test_x.py"):
        """A fixer run at ``base`` as the ledger keeps it, and the comment the host posted for it."""
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.enqueue(f"d-{base}-{key}", REPO, 7, base, "fixer", turn_key=key)
        with ledger.connect(self.sup.db) as con:
            run_id = con.execute("SELECT id FROM runs WHERE head=? AND turn_key=?",
                                 (base, key)).fetchone()[0]
            con.execute("UPDATE runs SET verdict_id=?, state='succeeded' WHERE id=?",
                        (verdict_id, run_id))
        return {"user": {"login": "fix"}, "created_at": "2026-12-01T12:00:00Z",
                "body": fixer_answers.answers_comment_body(text, head=H2, base=base, run_id=run_id)}

    def record(self, seat, reviews, comments):
        return pr_facts.pr_record(LOOP, {"seat": seat, "repo": REPO, "pr": 7, "head": H2},
                                  reviews, comments)

    def test_answers_to_a_verdict_carried_over_a_base_merge(self):
        # The host merged the base into H1; the fixer answers H1's verdict at the merge head.
        with mock.patch.object(merge_only, "source",
                               side_effect=lambda _l, head: H1 if head == MERGED else None):
            carried = merge_only.carried(LOOP, [verdict(11, H1)], MERGED)
        comment = self.answers(MERGED, verdict_id=carried[0]["id"])
        for seat in ("reviewer", "adjudicator"):
            with self.subTest(seat):
                self.assertIn("F1: fixed, see tests/test_x.py",
                              self.record(seat, [verdict(11, H1)], [comment]))
        self.sup.db.unlink()            # a trial, with no ledger: what one would say is unknown
        record = self.record("reviewer", [verdict(11, H1)], [comment])
        self.assertIn("F1: fault 11", record)
        self.assertNotIn("F1: fixed", record)

    def test_answers_of_a_bounce_before_the_first_review(self):
        comment = self.answers(H1, key="bounce:0:1", text="No test: the change only renames a flag")
        self.assertIn("No test: the change only renames a flag", self.record("reviewer", [], [comment]))

    def test_answers_that_could_not_be_posted_go_by_the_same_rule(self):
        # #3629 reads these from the ledger: their only copy, whatever head they were written at.
        for key, verdict_id, reviews in (("", 11, [verdict(11, H1)]), ("bounce:0:1", None, [])):
            with self.subTest(key=key):
                self.answers(MERGED, key=key, verdict_id=verdict_id)
                with ledger.connect(self.sup.db) as con:
                    con.execute("DELETE FROM fixer_answers")
                    con.execute("INSERT INTO fixer_answers(run_id,repo,pr,base,head,body,state,"
                                "created,updated) SELECT id,repo,pr,head,?,'F1: fixed, unposted',"
                                "'denied',?,0 FROM runs WHERE turn_key=?", (H2, 1796126400, key))
                self.assertIn("F1: fixed, unposted", self.record("reviewer", reviews, []))
                self.assertNotIn("F1: fixed", self.record("reviewer", [], []) if verdict_id
                                 else self.record("fixer", [], []))

    def test_a_ledger_lost_between_its_two_reads_puts_the_turn_off(self):
        # Shown without them, the turn would take them for never given: the next attempt reads again.
        comment, real = self.answers(MERGED, verdict_id=11), views.read_only_connect
        for reads in ([sqlite3.OperationalError("database is locked")],
                      [real, sqlite3.OperationalError("database is locked")]):
            def read(*args, reads=reads, **kw):
                step = reads.pop(0) if reads else real
                if isinstance(step, Exception):
                    raise step
                return step(*args, **kw)
            with self.subTest(left=len(reads)), mock.patch.object(views, "read_only_connect", read), \
                    self.assertRaisesRegex(run_supervisor.RetryableError, "ledger is unreadable"):
                self.record("reviewer", [verdict(11, H1)], [comment])
        self.assertIn("F1: fixed", self.record("reviewer", [verdict(11, H1)], [comment]))

    def test_answers_to_a_verdict_that_no_longer_counts_stay_out(self):
        # A same-head retarget: its reviews are dropped, and so are the answers to them.
        old = [self.answers(H1, verdict_id=11), self.answers(MERGED, key="bounce:1:1")]
        self.assertNotIn("F1: fixed", self.record("reviewer", [], old))
        self.assertNotIn("F1: fixed", self.record("reviewer", [], [self.answers(H2, key="cifix:")]))
        fresh = verdict(99, H1, "2026-12-01T13:00:00Z")         # after the bounce's answers
        self.assertNotIn("F1: fixed", self.record("reviewer", [fresh], old[1:]))
        comment = {**verdict(98, H1), "state": "COMMENTED"}     # before them, but no verdict
        self.assertNotIn("F1: fixed", self.record("reviewer", [comment], old[1:]))
        for one, answer in zip([verdict(11, H2), verdict(98, H2)], old, strict=True):
            self.assertIn("F1: fixed", self.record("reviewer", [one], [answer]),
                          "the same answers, with the verdict still counted")

    def test_answers_of_a_bounce_after_a_verdict_go_where_that_verdict_is_shown(self):
        # A shadow is shown the record without the verdict it is measured on, nor the answers to it.
        first, second = verdict(11, H1), verdict(12, MERGED, "2026-12-01T11:00:00Z")
        comment = self.answers(H2, key="bounce:2:1")
        self.assertIn("F1: fixed", self.record("reviewer", [first, second], [comment]))
        self.assertNotIn("F1: fixed", self.record("shadow", [first], [comment]))


if __name__ == "__main__":
    unittest.main()
