"""A bounce turn and a CI-fix turn are shown what their pull request changes."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_bounce as tb  # noqa: E402
from diaktoros import ci, ci_fix, ci_infra, gh  # noqa: E402
from diaktoros.run_supervisor import Supervisor, pr_facts, turns  # noqa: E402

FILES = [{"filename": "src/pager.py", "status": "modified", "additions": 1, "deletions": 1,
          "patch": "@@ -1 +1 @@\n-last = None\n+last = cursor.last_page"},
         {"filename": "src/cursor.py", "status": "added", "additions": 1, "deletions": 0,
          "patch": "@@ -0,0 +1 @@\n+last_page = 1"}]
PR = {"number": 8, "state": "open", "title": "Keep the last page", "body": "Keeps the last page.",
      "user": {"login": "fixer"}, "changed_files": 2, "head": {"sha": tb.HEAD, "ref": "fix-8"},
      "base": {"sha": "b" * 40, "ref": "main"}}


class SeesTheChange(tb.Home):
    def launched(self, key, files=FILES, error="", pr=PR):
        row = self.add(tb.HEAD, key)
        turn = turns._Turn(row["id"], "w", 60, row=row, loop={**self.loop, "fix_ci": True})
        sup = Supervisor(self.db)
        listing = (files, "") if files is not None else (None, error)
        with mock.patch.object(gh, "pr_files_read", return_value=listing), \
                mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(sup, "_policy_hold", return_value=False), \
                mock.patch.object(ci, "read", return_value=ci.CIState(failed=["unit"])), \
                mock.patch.object(ci_infra, "classify", return_value={}), \
                mock.patch.object(ci_fix, "base_red", return_value=""), \
                mock.patch("diaktoros.issue_facts.section", return_value=""):
            step = (sup._prepare_bounce_launch if key.startswith("bounce")
                    else sup._prepare_ci_fix_launch)
            return step(turn, {"ref": "fix-8"})

    def test_the_prompt_and_the_staged_diff_hold_the_change(self):
        for key in ("bounce:0:1", "cifix:"):
            with self.subTest(key):
                self.setUp()
                launch = self.launched(key)
                self.assertIsNotNone(launch.change, "no diff is staged at /opt/review/pr.diff")
                self.assertIn("+last_page = 1", launch.change.diff)
                for fact in ("src/cursor.py", "+last = cursor.last_page", "Keeps the last page.",
                             "/opt/review/pr.diff"):
                    self.assertTrue(fact in launch.prompt, f"{fact!r} is not in the prompt")

    def test_a_change_that_cannot_be_read_is_said_and_holds_neither_the_turn_nor_its_push(self):
        # A bounce with no file list has no reason left (``bounce.reason``): it ends before this.
        for key, why, kw in (("cifix:", r"file list \(HTTP 502\).*could not read all of it", {"files": None, "error": "HTTP 502"}),
                             ("cifix:", "read this pull request", {"pr": None}),
                             ("bounce:0:1", "read this pull request", {"pr": None})):
            with self.subTest(key=key, why=why):
                self.setUp()
                launch = self.launched(key, **kw)
                self.assertRegex(launch.prompt, f"could not read .*{why}|could not {why}")
                self.assertEqual("Keeps the last page." in launch.prompt, "pr" not in kw)
                self.assertNotIn("the broker refuses a push from this turn", launch.prompt)
                self.assertFalse(launch.scope.partial_view)

    def test_a_change_too_large_for_the_diff_still_names_its_files_and_patches(self):
        for key in ("bounce:0:1", "cifix:"):
            with self.subTest(key), mock.patch.object(pr_facts, "DIFF_BYTES", 150):
                self.setUp()
                launch = self.launched(key)
                self.assertIsNotNone(launch.change, "no diff is staged at /opt/review/pr.diff")
                self.assertNotIn("src/pager.py", launch.change.diff)
                for fact in ("src/pager.py", "src/cursor.py", "+last = cursor.last_page",
                             "left out: 1 changed file(s)", "say what you could not see, and check it"):
                    self.assertTrue(fact in launch.prompt, f"{fact!r} is not in the prompt")
                self.assertNotIn("the broker refuses a push from this turn", launch.prompt)
                self.assertFalse(launch.scope.partial_view)

    def test_a_head_that_moved_still_ends_the_turn(self):
        for key in ("bounce:0:1", "cifix:"):
            with self.subTest(key), self.assertRaisesRegex(ValueError, "PR head moved"):
                self.setUp()
                self.launched(key, pr={**PR, "head": {"sha": "e" * 40, "ref": "fix-8"}})


if __name__ == "__main__":
    unittest.main()
