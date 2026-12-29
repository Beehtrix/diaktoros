"""A failed issue event is not a reason to hold a pull request (#3628).

The triage gate runs on ``issues`` and ``issue_comment`` events. When one of them ends in a failed
GitHub read, the failure is recorded with no PR. ``ready`` and the merge check must not read it as
a failure of every open PR of the loop: nothing re-drives it, so the PRs would stay red.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros import (ci, config, explain, merge_check, ready, redrive_action,  # noqa: E402
                       state as state_mod)
from diaktoros.cli import operations  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402

SHA = t.HEAD_A
APPROVAL = [{**t.review(t.REVIEWER, state="APPROVED"), "submitted_at": "2026-01-01T00:00:00Z"}]
CLEAN = {**t.pr(7), "mergeable": True, "mergeable_state": "clean"}
FIX_LABEL = {"action": "labeled", "label": {"name": "fix-it"}, "sender": {"login": "boss"},
             "repository": {"full_name": t.REPO},
             "issue": {"number": 55, "state": "open", "user": {"login": "boss"}}}


class IssueGateFailure(unittest.TestCase):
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
        t.reset(prs={"7": t.pr(7)})
        path = t.LOOPS_DIR / "widgets.json"
        cfg = json.loads(path.read_text())
        cfg["maintainers"] = ["boss"]
        cfg["triage"] = {"route": "widgets-triage", "profile": "triage-profile",
                         "authors": ["boss"], "labels": ["bug"], "fix_label": "fix-it",
                         "login": t.REVIEWER}
        path.write_text(json.dumps(cfg))
        self.loop = config.load_id("widgets")
        self.failing = t.TMP / "github_down.py"
        self.failing.write_text(f"#!{sys.executable}\nimport sys\n"
                                "sys.stderr.write('HTTP 502')\nsys.exit(1)\n")
        self.failing.chmod(0o755)

    def failed_read(self, script, payload):
        kind, _out, err = t.run(script, payload,
                                extra_env={"DIAKTOROS_GH_STUB": str(self.failing)})
        self.assertEqual(kind, "SILENT", err)
        (key, entry), = [(k, e) for k, e in gate_failures.Ledger(t.STATE_DIR).entries().items()
                         if e["gate"] == script.removesuffix(".py")]
        self.assertEqual((entry["kind"], entry["resolved"]), ("incomplete", False))
        return key

    def kinds(self):
        return ready.assess_kinds(self.loop, state_mod.state_for(self.loop), t.pr(7), APPROVAL,
                                  ci.CIState(passed=["tests"]), CLEAN)

    def state(self):
        return merge_check.decide(self.kinds())

    def explained(self):
        """The report `explain` builds for PR 7, and what the command prints from it."""
        facts = {"pr": t.pr(7), "reviews": APPROVAL, "armed": True, "read_at": 0}
        report = explain.explain(self.loop, state_mod.state_for(self.loop), 7, facts)
        with mock.patch.object(explain, "explain_facts", return_value=facts):
            code, text = t.run_cli(argparse.Namespace(func=operations.cmd_explain,
                                                      loop="widgets", pr=7))
        self.assertEqual(code, 0, text)
        return report, text

    def test_a_failed_label_event_on_an_issue_leaves_an_approved_pr_mergeable(self):
        self.assertEqual(self.state()[0], merge_check.SUCCESS, self.state())
        key = self.failed_read("gate_triage.py", FIX_LABEL)
        self.assertEqual(self.state()[0], merge_check.SUCCESS, self.state())
        # The failure is kept, for the watchdog's alert and `explain`. Nothing re-drives it,
        # the operator's own command included, so it must not hold what it cannot release.
        self.assertFalse(gate_failures.Ledger(t.STATE_DIR).entries()[key]["resolved"])
        code, _line = redrive_action.perform(key)
        self.assertEqual(code, 2)

    def test_explain_shows_the_failure_and_does_not_call_it_a_blocker(self):
        self.failed_read("gate_triage.py", FIX_LABEL)
        report, text = self.explained()
        (line,) = report["gate_failures"]
        self.assertIn("gate_triage", line)
        self.assertNotIn(line, report["blockers"])
        self.assertIn(f"  gates:      {line}\n", text)
        self.assertNotIn(f"blocked:    {line}", text)

    def test_beside_it_a_failed_pr_event_is_the_only_one_that_holds_the_pr(self):
        self.failed_read("gate_triage.py", FIX_LABEL)
        self.failed_read("gate_reviewer.py", t.pr_payload(7))
        kinds = self.kinds()
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.FAILURE)
        (held,) = [text for _kind, text in kinds if "open gate failure" in text]
        self.assertIn("gate_reviewer", held)
        report, text = self.explained()
        self.assertEqual(len(report["gate_failures"]), 2)
        (line,) = [x for x in report["blockers"] if x in report["gate_failures"]]
        self.assertIn("gate_reviewer", line)
        self.assertIn(f"  blocked:    {line}\n", text)


if __name__ == "__main__":
    unittest.main()
