"""#3956: a finding open when the adjudicator accepted the PR is closed for the reviews after it.

Through the live broker (the enforcing entry point) and the prompt builder, with a real run ledger
and findings record; GitHub is mocked. The ruling is made at ``OLD``; the review is at ``HEAD``."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_broker_ipc as tb  # noqa: E402
from diaktoros import findings, history, stats, state as state_mod, util  # noqa: E402
from diaktoros.run_supervisor import Supervisor, production_ledger, turn_prompts  # noqa: E402

OLD, HEAD, REPO = "b" * 40, tb.HEAD, tb.REPO
CLAIM = ("[unchecked]: src/a.py:3: whether the CI fix weakened a test. Missing: its patch. "
         "Looked: /opt/review/pr.diff")
DEFECT = "[correctness]: src/a.py:9: the last page is skipped"
CLEAN = "No defect found.\nNot verified: nothing"


class Base(tb.BrokerIPCBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)
        (self.root / "home" / "state").mkdir(parents=True)
        self.db = production_ledger()
        Supervisor(self.db)
        self.st, self.runs = state_mod.state_for(self.loop), 0
        for name, value in (("changed_files", {"src/a.py"}), ("check_citations", "")):
            patch = mock.patch.object(findings, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def raised(self, *lines, ago=600):
        """The review at ``OLD`` that raised F1, F2, … this many seconds ago."""
        body = "\n".join(f"F{n} {line}" for n, line in enumerate(lines, 1))
        self.st.findings_put(7, findings.apply({}, OLD, body, at=time.time() - ago, review=41))

    def ruled(self, verdict="ACCEPT", launched=300, landed=200):
        """A ruling at ``OLD``: its turn launched, and its verdict recorded, that long ago."""
        self.runs += 1
        run, now = f"r{self.runs}", time.time()
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "launch_intent,created,updated) VALUES(?,?,?,7,?,'adjudicator','succeeded',1,"
                        "?,?,?,?)", (run, run, REPO, OLD, f"breach:{self.runs}", now - launched,
                                     now - launched, now))
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated) VALUES(?,?,7,?,?,?,'ruled',?,?)",
                        (run, REPO, OLD, f"breach:{self.runs}", verdict, now - landed, now))

    def post(self, body, verdict="APPROVE"):
        return self.send(self.start(), {"operation": "review", "verdict": verdict, "body": body})

    def item(self, fid="F1"):
        return self.st.findings_get(7)["findings"][fid]


class Review(Base):
    def test_an_accepted_finding_neither_needs_a_state_nor_stops_an_approve(self):
        self.raised(CLAIM, DEFECT)
        self.ruled()
        self.assertEqual(self.item()["state"], "open", "the record at the ruled head is as it was")
        self.assertEqual(self.post(CLEAN), {"ok": True, "result": {"accepted": True}})
        for fid in ("F1", "F2"):
            self.assertEqual((self.item(fid)["state"], self.item(fid)["accepted_at"]),
                             ("accepted", OLD))
        self.assertEqual(findings.open_ids(self.st.findings_get(7)), [])

    def test_it_stays_open_unless_the_newest_ruling_accepted_it_and_can_have_seen_it(self):
        def rejected_since():
            self.ruled()
            self.ruled("REJECT", launched=100, landed=50)

        def unreadable():
            self.ruled()
            self.db.write_bytes(b"not a ledger")
        for name, make in (("no ruling", lambda: None), ("a REJECT", lambda: self.ruled("REJECT")),
                           ("a REJECT since", rejected_since),
                           ("stated after its launch", lambda: self.ruled(launched=700)),
                           ("an unreadable ledger", unreadable)):
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                Supervisor(self.db)
                self.raised(CLAIM)
                make()
                answer = self.post(CLEAN)
                self.assertFalse(answer["ok"], answer)
                self.assertIn("cannot APPROVE with open finding(s) F1", answer["error"])
                self.assertEqual(self.item()["state"], "open")

    def test_a_claim_comes_back_only_as_a_defect_and_a_defect_only_with_something_new(self):
        self.raised(CLAIM, DEFECT)
        self.ruled()
        for line, said in (("F1: open", "tag it as one"),
                           ("F1: open — I still have no patch to read here", "tag it as one"),
                           ("F1 [unchecked]: open — Missing: its patch. Looked: /work", "tag it as one"),
                           ("F1 [correctness]: open", "tag it as one"),
                           ("F2: open", "what this head shows"),
                           ("F2: open — the last page is skipped", "what this head shows")):
            with self.subTest(line):
                answer = self.post(f"{line}\nNot verified: nothing", "REQUEST_CHANGES")
                self.assertFalse(answer["ok"], answer)
                self.assertIn(f"finding {line[:2]} was accepted by the adjudicator at head bbbbbbb",
                              answer["error"])
                self.assertIn(said, answer["error"])
        body = ("F1 [correctness]: open — the merge dropped the assertion on src/a.py:3\n"
                "F2: open — the merge now skips the first page as well\nNot verified: nothing")
        self.assertTrue(self.post(body, "REQUEST_CHANGES")["ok"])
        self.assertEqual((self.item()["state"], self.item()["category"]), ("open", "correctness"))
        self.assertEqual([r["head"] for r in self.item("F2")["rounds"]], [HEAD], "a new count")

    def test_an_approve_cannot_raise_a_closed_finding_again(self):
        """Neither one a ruling accepted nor one an earlier review closed."""
        reopened = "F1 [correctness]: open — the merge dropped the assertion\nNot verified: nothing"
        self.raised(CLAIM)
        self.ruled()
        self.assertIn("open finding(s) F1", self.post(reopened)["error"])
        fixed = findings.apply(self.st.findings_get(7), OLD, "F1: fixed", review=42)
        self.st.findings_put(7, fixed)
        self.assertIn("open finding(s) F1", self.post(reopened)["error"])

    def test_a_finding_raised_after_the_ruling_is_still_the_reviews(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(self.post(f"F2 {DEFECT}\nNot verified: nothing", "REQUEST_CHANGES")["ok"])
        self.assertEqual((self.item("F1")["state"], self.item("F2")["state"]), ("accepted", "open"))
        self.assertIn("cannot APPROVE with open finding(s) F2", self.post(CLEAN)["error"])

    def test_a_review_the_sweep_settles_is_recorded_the_same_way(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(findings.record_once(self.loop, 7, HEAD, CLEAN, 43))
        self.assertEqual(self.item()["state"], "accepted")


class Shown(Base):
    comments = ()

    def prompt(self):
        with mock.patch("diaktoros.gh.issue_comments_read", return_value=(self.comments, "")):
            return turn_prompts.answered_findings_section(self.loop, {"pr": 7, "repo": REPO})

    def test_the_prompt_lists_it_with_its_text(self):
        """The review that raised it was dismissed on the ruling: nothing else shows it."""
        self.raised(CLAIM)
        self.assertEqual(self.prompt(), "")
        self.ruled()
        text = self.prompt()
        self.assertIn("## Findings the adjudicator accepted", text)
        self.assertIn(f"> F1 (accepted at bbbbbbb): {CLAIM}", text)
        self.assertTrue(self.post(CLEAN)["ok"])
        self.assertEqual(self.prompt(), text, "in every later round too")

    def test_an_answered_finding_is_shown_with_its_text(self):
        self.raised(DEFECT)
        self.comments = [{"user": {"login": "boss"}, "body": "The page is empty by design.",
                          "created_at": util.iso_at(time.time())}]
        self.loop["triage"] = {"maintainers": ["boss"]}
        text = self.prompt()
        self.assertIn(f'### F1\nYour finding: "{DEFECT}"\n> maintainer boss on the PR', text)

    def test_the_report_and_history_count_it_as_overruled(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(self.post(CLEAN)["ok"])
        tracked = {"7": self.st.findings_get(7)}
        counts = stats.finding_outcomes(self.db, REPO, 0, time.time() + 1, tracked)
        self.assertEqual((counts["raised"], counts["overruled"], counts["open"]), (1, 1, 0))
        ruling = {"pr": 7, "head": OLD, "verdict": "ACCEPT", "turn_key": "breach:1",
                  "created": time.time() - 200}
        life = history._findings(tracked["7"]["findings"], 7, [{"round": 1, "head": OLD}], [],
                                 [ruling], [])
        self.assertEqual((life[0]["outcome"], life[0]["ruling"]), ("overruled", "ACCEPT (breach:1)"))


if __name__ == "__main__":
    unittest.main()
