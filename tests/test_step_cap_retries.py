"""A turn that used up its steps is not replayed as a transient failure, four turns in all."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fix_retry as tfr  # noqa: E402
import test_seat_models as tsm  # noqa: E402
from diaktoros import (config, gh, observer, provider_refusal, run_supervisor,  # noqa: E402
                       trusted_turn)
from diaktoros.run_supervisor import pr_facts, turn_prompts, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

# What the proxy counts for a turn that used every step: nudged on the last requests, each
# answered, no provider error. Hermes exits 1 for it.
OUT = {"tokens_in": 900_000, "tokens_out": 9_000, "nudged": 6, "answered": 60, "provider_error": ""}
DOWN = {**OUT, "provider_error": "HTTP 503: overloaded"}
ENDED = "ran out of steps (turn exited with status 1)"


class Fixer(tfr.Worker):
    """``test_fix_retry.Worker``'s production worker; its own tests are not run again here."""


for _name in [n for n in dir(tfr.Worker) if n.startswith("test_")]:
    setattr(Fixer, _name, None)


class StepCap(Fixer):
    def attempts(self, seen, limit=6):
        """The model turns one fix row spends before the worker stops relaunching it."""
        row, run_id = self.run_fix(lambda: 1, observed=seen)
        spent = 1
        while row[0] == "waiting" and spent < limit:
            row, _ = self.run_fix(lambda: 1, again=run_id, observed=seen)
            spent += 1
        return spent, row[0], run_id

    def test_a_fix_turn_out_of_steps_goes_straight_to_its_one_documented_retry(self):
        spent, state, run_id = self.attempts(OUT)
        self.assertEqual((spent, state), (1, "failed"))
        self.assertEqual(self.owed(), run_id, "the sweep owes it the one retry, told what happened")
        self.assertTrue(any("the sweep queues one retry" in o for o in self.notified),
                        self.notified)

    def test_a_fix_turn_past_its_one_rerun_also_says_it_ran_out_of_steps(self):
        self.assertEqual(self.run_fix(lambda: 1, key=tfr.RETRY, observed=OUT)[0][:2],
                         ("failed", ENDED), "the verdict's retry")
        _, run_id = self.run_fix(lambda: 0, key="")
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET state='waiting', reran=1 WHERE id=?", (run_id,))
        self.assertEqual(self.run_fix(lambda: 1, again=run_id, observed=OUT)[0][:2],
                         ("failed", ENDED), "the gate's row after its re-run")

    def test_only_the_provider_error_keeps_the_four_attempts_near_the_cap(self):
        with mock.patch.object(config, "provider_breaker_failures", return_value=0):
            self.assertEqual(self.attempts(DOWN)[:2], (run_supervisor.MAX_RETRIES, "failed"))
            self.setUp()
            self.assertEqual(self.attempts(OUT)[:2], (1, "failed"))


class Reviewer(tsm.Base):
    def attempts(self, *seen, failed_reads=0, failed_read_after=0):
        """The model turns one review row spends before the worker stops relaunching it, each
        attempt observed as the next of ``seen`` (the last one repeats; an exception is raised),
        and how it ended. After turn ``failed_read_after`` the next claim's GitHub read fails."""
        runtime = self.root / "runtime.json"
        runtime.write_text(json.dumps(self.settings))
        runtime.chmod(0o600)
        sup = run_supervisor.Supervisor(self.root / "ledger.sqlite", production_config=runtime,
                                        hermes_home=self.home)
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("d", "acme/widgets", 7, tsm.HEAD, "reviewer")
        with ledger.connect(sup.db) as con:
            con.execute("UPDATE runs SET retries=?", (failed_reads,))
        turns, self.notified, self.steps = [], [], []
        self.prompts = turns

        def run_turn(_loop, _scope, **kw):
            turns.append(kw["prompt"])
            now = seen[min(len(turns), len(seen)) - 1]
            if isinstance(now, Exception):
                raise now
            kw["observed"].update(now)
            return 1
        while len(turns) < 6:
            with ledger.connect(sup.db) as con:
                run_id = con.execute("SELECT id FROM runs WHERE delivery='d'").fetchone()[0]
                con.execute("UPDATE runs SET state='launching', owner='w', generation='g'")
            with mock.patch.object(config, "by_repo", return_value=self.loop), \
                    mock.patch.object(config, "provider_breaker_failures", return_value=0), \
                    mock.patch.object(gh, "api", return_value={"number": 7, "head": {
                        "sha": tsm.HEAD, "ref": "x"}}), \
                    mock.patch.object(gh, "reviews", return_value=[]), \
                    mock.patch.object(run_supervisor.Supervisor, "_ci_hold"), \
                    mock.patch.object(turn_prompts, "isolated_prompt", return_value="PROMPT"), \
                    mock.patch.object(pr_facts, "pr_change",
                                      return_value=pr_facts.PRChange("CHANGE", "DIFF")), \
                    mock.patch.object(trusted_turn, "run_turn", side_effect=run_turn), \
                    mock.patch.object(sup, "recover"), mock.patch.object(
                        observer, "notify",
                        side_effect=lambda *a, **kw: self.notified.append(kw["outcome"])):
                sup._run_production(run_id, "w")
            with ledger.connect(sup.db) as con:
                state, error, retries = con.execute("SELECT state, error, retries FROM runs"
                                                    ).fetchone()
            if state != "waiting":
                break
            self.steps.append(views._retry_step({"error": error, "retries": retries}, 60))
            if len(turns) == failed_read_after:
                with sup._connect() as con:
                    row = con.execute("SELECT * FROM runs").fetchone()
                    con.execute("BEGIN IMMEDIATE")
                    sup._claim_read_failed(con, row, row, "TimeoutError: GitHub", time.time())
                    self.assertIn("TimeoutError: GitHub",
                                  con.execute("SELECT error FROM runs").fetchone()[0])
        return len(turns), state, error

    def test_a_review_out_of_steps_is_run_once_more_not_three_times(self):
        self.assertEqual(self.attempts(OUT), (2, "failed", ENDED))
        self.assertIn(f"attempt 1 failed: {ENDED}", self.notified[0])
        self.assertIn("up to 2 attempts", self.notified[0])
        self.assertIn("attempt 2 of 2 due", self.steps[0])

    def test_a_failed_github_read_before_it_is_not_an_attempt_out_of_steps(self):
        self.assertEqual(self.attempts(OUT, failed_reads=1), (2, "failed", ENDED))
        self.assertIn("attempt 3 of 3 due", self.steps[0])

    def test_a_failed_github_read_between_two_does_not_buy_a_third(self):
        self.assertEqual(self.attempts(OUT, failed_read_after=1), (2, "failed", ENDED))
        self.assertNotIn(run_supervisor.PUBLISH_NUDGE.strip(), self.prompts[1],
                         "it did not exit without publishing: it ran out of steps")
        # Nor does running out of steps give #144's one re-run back, or that one take this one.
        self.setUp()
        silent = trusted_turn.TurnUnpublished(run_supervisor.UNPUBLISHED)
        self.assertEqual(self.attempts(silent, OUT, silent)[:2], (3, "failed"))
        self.setUp()
        self.assertEqual(self.attempts(OUT, silent, OUT), (3, "failed", ENDED))

    def test_a_provider_failure_before_it_is_not_an_attempt_out_of_steps(self):
        self.assertEqual(self.attempts(DOWN, OUT), (3, "failed", ENDED))
        self.assertIn("up to 4 attempts", self.notified[0])

    def test_a_refusal_near_the_cap_is_still_named_a_refusal_not_steps_run_out(self):
        refused = {**OUT, "stdout": "⚠️ Acme's safety filter refused this request, so the model "
                                    "didn't answer. Rephrase.\n\nProvider said: no\n"}
        spent, state, error = self.attempts(refused)
        self.assertEqual((spent, state), (2, "failed"))
        self.assertTrue(provider_refusal.refused(error), error)
        self.setUp()
        self.assertEqual(self.attempts(OUT)[2], ENDED, "the same turn without the refusal")


if __name__ == "__main__":
    unittest.main()
