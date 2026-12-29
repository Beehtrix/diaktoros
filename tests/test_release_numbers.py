#!/usr/bin/env python3
"""A release "By the numbers", and how its agents challenged each other (#3488)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import copy
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import (release_notes, release_notes_numbers as rn,  # noqa: E402
                       release_notes_public, release_notes_text, stats_public)
from diaktoros.run_supervisor import ledger_schema  # noqa: E402
from diaktoros.util import iso_epoch  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "fixers": ["fix-bot"], "maintainers": ["maint"]}
START, END = "2026-11-24T00:00:00Z", "2026-12-01T00:00:00Z"
T0, T1 = iso_epoch(START), iso_epoch(END)
PRIVATE = "a finding's text that stays in the ledger"


class Ledger:
    """A run ledger to put reviews, shadow reviews and rulings in."""

    def __init__(self, path: pathlib.Path, first: float = T0 - 1000):
        self.path, self.n = path, 0
        with self.open() as con:
            con.executescript(ledger_schema.SCHEMA)
            ledger_schema.migrate(con)
        self.run(1, "0" * 40, "triage", first)

    @contextlib.contextmanager
    def open(self):
        with contextlib.closing(sqlite3.connect(self.path)) as con, con:
            yield con

    def run(self, pr: int, head: str, seat: str, at: float, repo: str = REPO) -> str:
        self.n += 1
        with self.open() as con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,turn_key,state,created,"
                        "updated,error) VALUES(?,?,?,?,?,?,?,'succeeded',?,?,?)",
                        (f"r{self.n}", f"d{self.n}", repo, pr, head, seat, f"k{self.n}", at, at, PRIVATE))
        return f"r{self.n}"

    def review(self, pr: int, head: str, verdict, at: float, state="confirmed", repo=REPO) -> None:
        run = self.run(pr, head, "reviewer", at, repo)
        with self.open() as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,verdict,"
                        "created) VALUES(?,?,'g',1,?,?)", (run, state, verdict, at))

    def shadow(self, pr: int, head: str, verdict: str, at: float) -> str:
        run = self.run(pr, head, "shadow", at)
        with self.open() as con:
            con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                        "authorized,created) VALUES(?,?,?,?,'m',?,?,1,?)",
                        (run, REPO, pr, head, verdict, PRIVATE, at))
        return run

    def ruling(self, pr: int, head: str, verdict: str, at: float, shadow: str = "") -> None:
        run = self.run(pr, head, "adjudicator", at)
        with self.open() as con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,shadow_run) VALUES(?,?,?,?,'k',?,?,?,?,?)",
                        (run, REPO, pr, head, verdict, PRIVATE, at, at, shadow))


class Numbers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = pathlib.Path(tmp.name) / "runs.sqlite"
        self.h = History()

    def facts(self, db="ledger", to=None):
        db = self.db if db == "ledger" else db
        data = release_notes.collect(LOOP, db, TAG, to, self.h.get)
        rn.add(db, data, self.h.query)
        return data

    def full(self) -> Ledger:
        """Four pull requests, four counted issues, and every kind of challenge."""
        self.h.pull(1, "a", author="maint", merge=True)
        self.h.pull(2, "b", author="maint")
        self.h.pull(3, "c", author="fix-bot")
        self.h.pull(4, "d", author="zoe")
        self.h.issue(50, "2026-11-25T00:00:00Z", 1)
        self.h.issue(51, "2026-11-25T00:00:00Z", 2, 1)              # two of ours: one issue
        self.h.issue(52, "2026-11-25T00:00:00Z")                    # closed by hand
        self.h.issue(53, "2026-11-25T00:00:00Z", 1, repo="other/repo")
        self.h.issue(54, "2026-11-25T00:00:00Z", 1, reason="NOT_PLANNED")
        led = Ledger(self.db)
        led.review(1, "a", "CHANGES_REQUESTED", T0)                 # the window's first moment
        led.review(1, "b", "APPROVED", T0 + 10, state="posted")
        led.review(2, "c", "REQUEST_CHANGES", T0 + 20)
        led.review(2, "c", "APPROVE", T0 + 30)                      # its latest at that head
        led.shadow(1, "b", "REQUEST_CHANGES", T0 + 40)              # disagrees
        over = led.shadow(2, "c", "REQUEST_CHANGES", T0 + 41)       # with the latest: disagrees
        led.shadow(2, "c", "APPROVE", T0 + 42)                      # agrees with the latest
        led.shadow(3, "z", "REQUEST_CHANGES", T0 + 43)              # no review at that head
        led.ruling(1, "b", "ACCEPT", T0 + 50, "gone")               # its shadow's row is gone
        led.ruling(2, "c", "REJECT", T0 + 51, over)
        led.ruling(2, "c", "ACCEPT", T0 + 52)                       # the round cap's
        return led

    def test_every_figure_of_a_small_release(self):
        self.full()
        data = self.facts()
        self.assertEqual(data["gaps"], [])
        self.assertEqual(data["numbers"], {
            "window": {"from": START, "to": END},
            "pulls": {"merged": 4, "reverted": 0, "by": {
                "agent": {"fix-bot": 1}, "maintainer": {"maint": 2}, "outside": {"zoe": 1}},
                "signed": {}},
            "code": None,
            "issues": {"completed": 4, "by_pull": 2},
            "reviews": {"total": 4, "pulls": 2, "approved": 2, "changes": 2},
            "shadow": {"total": 4, "disagreed": 2},
            "rulings": {"total": 3, "pulls": 2, "accepted": 2, "rejected": 1, "over_shadow": {
                "total": 2, "pulls": 2, "accepted": 1, "rejected": 1}}})
        self.assertNotIn(PRIVATE, str(data))

    def test_both_formats_print_the_same_section_and_only_when_it_was_counted(self):
        self.full()
        data = self.facts()
        section = """
## By the numbers

| | |
|---|---|
| Pull requests merged | **4** |
| Issues resolved | **4**, 2 of them by a pull request in this release |

**Who opened the pull requests:** The loop's agents 1 (@fix-bot); Maintainers' accounts 2 \
(@maint); Outside contributors 1 (@zoe).

### How the agents challenged each other

| | |
|---|---|
| Reviews | **4** on 2 pull requests: 2 asked for changes, 2 approved |
| Shadow reviews | **4**, of which 2 disagreed with the reviewer |
| The adjudicator's rulings | **3** on 2 pull requests: 2 accepted, 1 rejected |
| Of those, over a shadow review | 2: 1 accepted, 1 rejected |

Counted from 2026-11-24 00:00 UTC to 2026-12-01 00:00 UTC.
"""
        for draw in (release_notes_text.markdown, release_notes_public.release):
            with self.subTest(draw.__module__):
                self.assertIn(section, draw(data))
                bare = copy.deepcopy(data)
                del bare["numbers"]
                self.assertEqual(draw(data).replace(section, ""), draw(bare))

    def test_what_is_outside_the_window_or_another_repositorys_is_not_counted(self):
        self.h.pull(1, "a", author="maint")
        led = Ledger(self.db)
        for at in (T0 - 1, T1):
            led.review(1, "a", "APPROVED", at)
            led.shadow(1, "a", "APPROVE", at)
            led.ruling(1, "a", "ACCEPT", at, "s")
        led.review(1, "a", "APPROVED", T0 + 5, repo="other/repo")
        data = self.facts()
        self.assertEqual([data["numbers"][k] for k in ("reviews", "shadow", "rulings")], [None] * 3)
        self.assertEqual(data["gaps"], [])                    # nothing was there: not a gap
        text = release_notes_text.markdown(data)
        self.assertNotIn("challenged", text)
        self.assertIn("| Issues resolved | **0** |", text)     # read, and there were none

    def test_a_review_after_the_range_does_not_change_what_was_a_disagreement_in_it(self):
        # #3617: drafted again later, the same range must say the same thing.
        self.h.pull(1, "a", author="maint")
        led = Ledger(self.db)
        led.review(1, "a", "APPROVED", T0 + 5)
        led.shadow(1, "a", "REQUEST_CHANGES", T0 + 6)
        before = self.facts()["numbers"]
        self.assertEqual(before["shadow"], {"total": 1, "disagreed": 1})
        led.review(1, "a", "CHANGES_REQUESTED", T1 + 5)
        self.assertEqual(self.facts()["numbers"], before)

    def test_an_issue_the_last_merge_closed_is_this_releases_and_the_first_ones_is_not(self):
        self.h.pull(1, "a")
        self.h.issue(50, "2026-11-24T00:00:02Z", 9)      # closed by the last release's own merge
        self.h.issue(51, "2026-12-01T00:00:02Z", 1)      # and by this one's
        self.h.issue(52, "2026-12-01T00:01:01Z", 1)      # after it
        self.h.issue(53, "2026-11-24T00:01:01Z")
        self.assertEqual(self.facts(None)["numbers"]["issues"], {"completed": 2, "by_pull": 1})

    def test_a_link_counts_only_for_a_merged_pull_request_of_the_range(self):
        self.h.pull(1, "a")
        self.h.issue(50, "2026-11-25T00:00:00Z", 99)                 # another range's
        self.h.issue(51, "2026-11-25T00:00:00Z", 1, merged=False)
        self.h.issue(52, "2026-11-25T00:00:00Z", 1, repo=REPO.upper())
        self.assertEqual(self.facts(None)["numbers"]["issues"], {"completed": 3, "by_pull": 1})

    def test_a_range_read_in_part_gives_no_total(self):                 # #3803 F3
        """Neither its pull requests nor which issues they closed: the missing ones may be either."""
        for number in (1, 2, 3):
            self.h.pull(number, "a", author="boss")
        self.h.issue(50, "2026-11-25T00:00:00Z", 1)
        whole = self.facts(None)
        self.assertEqual((whole["numbers"]["pulls"]["merged"], whole["numbers"]["issues"]),
                         (3, {"completed": 1, "by_pull": 1}))
        self.assertFalse([gap for gap in whole["gaps"] if "not every commit" in gap])
        self.h.fail = {"/releases/tags/": "HTTP 502"}       # a gap, and not one of the range's
        self.assertEqual(self.facts(None)["numbers"]["pulls"], whole["numbers"]["pulls"])

        def cut():                              # GitHub says three commits and gives the last two
            self.h.order, self.h.total = self.h.commits[2:], 3

        def not_asked():                        # one's pull request could not be asked about
            self.h.order, self.h.total, self.h.unlisted, self.h.unreadable = None, 3, {1}, {1}
        for part, listed in ((cut, 2), (not_asked, 2)):
            with self.subTest(part.__name__):
                part()
                data = self.facts(None)
                self.assertEqual(len(data["pulls"]), listed)
                self.assertEqual((data["numbers"]["pulls"], data["numbers"]["issues"]),
                                 (None, {"completed": 1, "by_pull": None}))
                self.assertIn("not every commit of the range could be read, or asked about: its pull "
                              "requests are not counted, nor which issues they closed", data["gaps"])
                text = "\n".join(rn.lines(data))
                self.assertIn("\n| Issues resolved | **1** |\n", text)
                self.assertNotIn("Pull requests merged", text)
                self.assertNotIn("Who opened", text)

    def test_every_page_of_issues_is_read_and_a_listing_cut_short_is_a_gap(self):
        self.h.pull(1, "a")
        for n in range(201):
            self.h.issue(100 + n, "2026-11-25T00:00:00Z", 1)
        self.assertEqual(self.facts(None)["numbers"]["issues"], {"completed": 201, "by_pull": 201})
        self.assertEqual(self.h.asked.count("/graphql"), 3)
        with mock.patch.object(rn, "ISSUE_PAGES_MAX", 2):
            data = self.facts(None)
        self.assertIsNone(data["numbers"]["issues"])
        self.assertIn("more than 200 issues were closed since the range starts: issues are not "
                      "counted", data["gaps"])
        self.assertNotIn("Issues resolved", release_notes_text.markdown(data))

    def test_a_failed_or_odd_answer_about_issues_is_a_gap_never_a_zero(self):
        self.h.pull(1, "a")
        self.h.issue(50, "2026-11-25T00:00:00Z", 1)
        whole, _error = self.h.query(rn._ISSUES, {"owner": "acme", "name": "widgets", "after": None})
        partial = {**whole, "errors": [{"message": PRIVATE}]}
        undated = copy.deepcopy(whole)
        undated["data"]["repository"]["issues"]["nodes"][0]["closedAt"] = None
        for answer, why in (((None, "HTTP 502"), "HTTP 502"),
                            ((partial, ""), "GitHub answered with an error"),
                            (({"data": {"repository": None}}, ""), "an answer of another shape"),
                            ((undated, ""), "an answer of another shape")):
            with self.subTest(why), mock.patch.object(self.h, "query", lambda *_a, a=answer: a):
                data = self.facts(None)
                self.assertIsNone(data["numbers"]["issues"])
                self.assertIn(f"the closed issues could not be read ({why}): issues are not "
                              "counted", data["gaps"])
                self.assertNotIn(PRIVATE, str(data))

    def test_a_ledger_that_cannot_answer_for_the_whole_range_is_a_gap(self):
        self.h.pull(1, "a")
        missing = "reviews, shadow reviews and rulings are not counted"
        late, empty, older = (self.db.with_name(name) for name in ("late", "empty", "older"))
        Ledger(late, first=T0 + 1).review(1, "a", "APPROVED", T0 + 5)
        with Ledger(empty).open() as con:
            con.execute("DELETE FROM runs")
        led = Ledger(older)
        led.review(1, "a", "APPROVED", T0 + 5)
        with led.open() as con:
            con.execute("DROP TABLE rulings")
        column = self.db.with_name("column")            # a table without a column read (#3618)
        led = Ledger(column)
        led.review(1, "a", "APPROVED", T0 + 5)
        with led.open() as con:
            con.execute("ALTER TABLE shadow_reviews DROP COLUMN verdict")
        torn = self.db.with_name("torn")
        torn.write_bytes(b"not a database" * 100)
        for db, why in ((None, "no run ledger"), (self.db, "no run ledger"),
                        (late, "the run ledger starts at 2026-11-24T00:00:01Z, after the range does"),
                        (empty, "the run ledger has no run of this repository"),
                        (older, "the run ledger could not be read (OperationalError)"),
                        (column, "the run ledger could not be read (OperationalError)"),
                        (torn, "the run ledger could not be read (DatabaseError)")):
            with self.subTest(why):
                data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
                rn.add(db, data, self.h.query)
                self.assertIn(f"{why}: {missing}", data["gaps"])
                self.assertIsNone(data["numbers"]["reviews"])
                self.assertEqual(data["numbers"]["issues"], {"completed": 0, "by_pull": 0})

    def test_a_table_these_figures_do_not_use_may_be_missing(self):
        # Review of #3622, F1: an older ledger without one of them lost all three figures.
        self.full()
        whole = self.facts()
        for table in ("change_proofs", "filed_issues", "shadow_issues"):
            with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                con.execute(f"DROP TABLE {table}")
            self.assertEqual(self.facts(), whole, table)

    def test_a_review_with_no_verdict_on_record_is_a_gap_and_not_in_the_count(self):
        self.h.pull(1, "a")
        led = Ledger(self.db)
        led.review(1, "a", "APPROVED", T0 + 5)
        led.review(1, "b", None, T0 + 6, state="claimed")
        self.assertIn("1 review was being posted and no verdict is on record: not counted",
                      self.facts()["gaps"])
        led.review(1, "c", None, T0 + 7, state="claimed")
        led.review(1, "c", None, T1 + 7, state="claimed")               # after the range
        data = self.facts()
        self.assertIn("2 reviews were being posted and no verdict is on record: not counted",
                      data["gaps"])
        self.assertEqual(data["numbers"]["reviews"]["total"], 1)

    def test_a_range_whose_ends_are_not_known_counts_the_pull_requests_alone(self):
        self.full()
        for lose in (lambda: setattr(self.h, "base_date", None),
                     lambda: self.h.commits[-1]["commit"].pop("committer")):
            lose()
            self.h.asked.clear()
            data = self.facts()
            self.assertEqual(data["numbers"]["pulls"]["merged"], 4)
            self.assertEqual([data["numbers"][k] for k in ("window", "issues", "reviews")], [None] * 3)
            self.assertIn("when the range starts or ends could not be read: issues, reviews and "
                          "rulings are not counted", data["gaps"])
            self.assertNotIn("/graphql", self.h.asked)
            self.assertNotIn("Counted from", release_notes_text.markdown(data))
            self.h.base_date = START

    def test_an_empty_range_has_no_section(self):
        data = self.facts(None)
        self.assertEqual(data["numbers"]["window"], {"from": START, "to": START})
        for draw in (release_notes_text.markdown, release_notes_public.release):
            self.assertNotIn("By the numbers", draw(data))

    def test_a_reverted_pull_request_is_merged_and_said_to_be_reverted(self):
        self.h.pull(1, "a", author="maint")
        self.h.pull(2, 'Revert "a"', body="Reverts #1", author="zoe")
        self.h.pull(3, "c", author="ann")
        data = self.facts(None)
        text = release_notes_public.release(data)
        self.assertIn("| Pull requests merged | **3**, 1 of them reverted in this release |", text)
        self.assertIn("Outside contributors 2 (@ann 1, @zoe 1).", text)

    def test_the_figures_are_the_public_exports(self):
        led = self.full()
        rows = stats_public.read_ledger(led.path, REPO)
        stopped, overruled = stats_public.caught(rows, T0, T1)
        over = self.facts()["numbers"]["rulings"]["over_shadow"]
        self.assertEqual((over["rejected"], over["accepted"]), (stopped["count"], overruled["count"]))


if __name__ == "__main__":
    unittest.main()
