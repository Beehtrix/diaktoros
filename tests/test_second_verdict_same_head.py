"""A change request the reviewer renews at a head the fixer already answered reaches the fixer (#3631).

The fixer answered the first change request at this head without a push (a dispute). An operator
then asks for the fresh review the docs offer, and it requests changes again: a new review id at
the same head. That verdict is a work order nobody has answered, so the fixer's gate must queue a
turn for it. A redelivery of a verdict that was answered, and one whose turn is still out, must not.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fix_rescue as rescue  # noqa: E402
import test_fix_retry as retried  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import (config, explain_next, fix_rescue, fix_retry, gate,  # noqa: E402
                       run_supervisor)
from diaktoros.state import ledger  # noqa: E402
from scripts import gate_fixer  # noqa: E402

NOW_ISO = "2026-01-02T00:00:00Z"


class SecondVerdictAtOneHead(fg.Base):
    def setUp(self):
        super().setUp()
        self.set_push(True)
        runtime = config.host_path("runtime")
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_text("{}")
        runtime.chmod(0o600)
        for target, name in ((run_supervisor.Supervisor, "_spawn"),
                             (gate_fixer.gate, "drain_seat")):
            patch = mock.patch.object(target, name)
            patch.start()
            self.addCleanup(patch.stop)

    def rows(self):
        with ledger.connect(config.host_path("ledger")) as con:
            return [tuple(r) for r in con.execute(
                "SELECT seat, turn_key, state FROM runs ORDER BY created")]

    def set_first(self, **fields):
        with ledger.connect(config.host_path("ledger")) as con:
            for key, value in fields.items():
                con.execute(f"UPDATE runs SET {key}=? WHERE turn_key=''", (value,))

    def verdict(self, rid, *others):
        """Deliver change request ``rid``; ``others`` are the older reviews still listed."""
        newest = {**fg.verdict(rid), "submitted_at": NOW_ISO if others else
                  fg.verdict(rid)["submitted_at"]}
        payload = {"action": "submitted", "repository": {"full_name": fg.REPO},
                   "pull_request": fg.LIVE, "review": {**newest, "state": "changes_requested"}}
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(gate_fixer.gh, "pr", return_value=fg.LIVE), \
             mock.patch.object(gate_fixer.gate, "fetch_reviews",
                               return_value=[*others, newest]), \
             mock.patch.object(gate_fixer.observer, "notify") as notify, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                gate_fixer.main()
        return notify

    def test_a_renewed_change_request_at_a_disputed_head_queues_a_fix_turn(self):
        self.verdict(1)
        for state, answered, rid in (("running", 1, 2),            # still out: it reads GitHub
                                     ("succeeded", None, 2),       # no record of what it answered
                                     ("succeeded", 1, 1)):         # its own late redelivery
            self.set_first(state=state, verdict_id=answered)
            self.verdict(rid, *([fg.verdict(1)] if rid == 2 else []))
            self.assertEqual(len(self.rows()), 1, (state, answered, rid))
        notify = self.verdict(2, fg.verdict(1))                    # a dispute, no push, renewed
        rows = self.rows()
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual((rows[1][0], rows[1][2]), ("fixer", "pending"))
        self.assertEqual(notify.call_args.kwargs["next_turn"], "fixer queued")
        self.verdict(2, fg.verdict(1))                             # a redelivery: the same turn
        self.assertEqual(self.rows(), rows)

    def test_so_does_one_after_the_first_was_dismissed(self):
        self.verdict(1)
        self.set_first(state="succeeded", verdict_id=1)
        self.verdict(2, fg.verdict(1, state="DISMISSED"))
        self.assertEqual([r[2] for r in self.rows()], ["succeeded", "pending"])

    def test_a_third_verdict_joins_the_renewed_turn_still_out_and_has_its_own_after_it(self):
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "cap": 9}))   # not the cap's
        self.loop = config.load_id("one")
        self.verdict(1)
        self.set_first(state="succeeded", verdict_id=1)
        self.verdict(2, fg.verdict(1))
        rows = self.rows()
        self.verdict(3, fg.verdict(1), fg.verdict(2))               # the turn queued will read it
        self.assertEqual(self.rows(), rows)
        with ledger.connect(config.host_path("ledger")) as con:
            con.execute("UPDATE runs SET state='succeeded', verdict_id=3 WHERE turn_key='verdict:2'")
        self.verdict(3, fg.verdict(1), fg.verdict(2))               # answered by it
        self.assertEqual(len(self.rows()), 2)
        self.verdict(4, fg.verdict(1), fg.verdict(2), fg.verdict(3))
        self.assertEqual([r[1] for r in self.rows()], ["", "verdict:2", "verdict:4"])

    def test_the_claim_keeps_the_turn_only_while_its_verdict_is_the_latest(self):
        self.verdict(1)
        self.set_first(state="succeeded", verdict_id=1)
        self.verdict(2, fg.verdict(1))
        sup = gate.isolated_supervisor(self.loop)
        latest = {**fg.verdict(2), "submitted_at": NOW_ISO}
        with mock.patch.object(gate.gh, "api", return_value=fg.LIVE), \
             mock.patch.object(gate.gh, "reviews", return_value=[fg.verdict(1), latest]):
            claimed = sup._claim()
        self.assertIsNotNone(claimed)

    def test_a_ledger_that_cannot_be_read_leaves_the_verdict_for_later(self):
        self.verdict(1)
        self.set_first(state="succeeded", verdict_id=1)
        for unread in ({"side_effect": OSError("locked")}, {"return_value": None}):
            with mock.patch.object(fix_rescue.views, "read_only_connect", **unread), \
                    mock.patch.object(gate, "block_pr_agent") as queued:
                self.verdict(2, fg.verdict(1))
            queued.assert_not_called()
        self.verdict(2, fg.verdict(1))
        self.assertEqual([r[1] for r in self.rows()], ["", "verdict:2"])


class TheRenewedTurnIsAVerdictsTurn(retried.Ledger):
    """The sweep, the one retry, the notice, ``unstick`` and ``explain`` know it as such."""

    sweep = rescue.SweepQueuesIt.sweep
    arm = rescue.SweepQueuesIt.arm
    unstick = rescue.Unstick.unstick
    notice = retried.Notice.notice
    RENEWED = {**fg.verdict(6), "submitted_at": NOW_ISO}
    BOTH = [fg.verdict(5), RENEWED]

    def setUp(self):
        super().setUp()
        self.kicks, self.moved, self.queued, self.keys = [], None, [], []
        self.set(self.turn("succeeded", head=fg.HEAD), verdict_id=5)       # a dispute of 5

    def swept(self):
        def enqueue(_loop, _seat, _number, head, *, turn_key=""):
            self.keys.append(turn_key)
            self.last = self.turn("pending", head=head, key=turn_key)
            return "enqueued"
        with mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            self.sweep(self.BOTH)
        return self.keys

    def test_the_sweep_queues_one_whose_webhook_queued_none(self):
        self.arm()
        self.assertEqual(self.swept(), ["verdict:6"])
        self.assertEqual(self.swept(), ["verdict:6"], "it is out")
        self.set(self.last, state="succeeded", verdict_id=6)
        self.assertEqual(self.swept(), ["verdict:6"], "it answered")

    def test_one_that_ran_out_of_steps_gets_its_one_retry_and_then_unstick(self):
        self.turn("succeeded", head=fg.HEAD, key="nudged:5")               # 5's own retry
        renewed = self.ran_out(verdict=6, key="verdict:6")
        self.assertIn("the sweep queues one retry at this head", self.notice(renewed))
        self.arm()
        self.assertEqual(self.swept(), ["nudged:6"])
        self.set(self.last, state="failed", error=retried.WRITELESS, nudged=2, verdict_id=6)
        self.assertEqual(self.swept(), ["nudged:6"], "once")
        self.assertIn(retried.Notice.UNSTICK, self.notice(self.last))
        out = self.unstick(self.BOTH)
        self.assertEqual((out["code"], self.state(renewed)), (0, "pending"), out["lines"])

    def test_unstick_queues_one_whose_webhook_queued_none(self):
        with mock.patch.object(rescue.unstick, "_take", wraps=rescue.unstick._take) as take:
            out = self.unstick(self.BOTH)
        self.assertEqual((out["code"], take.call_args.args[-2:]),
                         (0, (rescue.unstick.FIX, "verdict:6")))

    def test_its_re_run_is_its_last_and_explain_reads_it_for_a_redelivery(self):
        row = {"seat": "fixer", "turn_key": "verdict:6", "reran": 1}
        turn = types.SimpleNamespace(row=row, observed={"answered": 1}, retry=True, paced_until=9)
        fix_retry.settle(turn)
        self.assertEqual((turn.retry, turn.paced_until), (False, None))
        self.ran_out(verdict=6, key="verdict:6")
        seen = types.SimpleNamespace(loop=self.loop, repo=fg.REPO, number=7, head=fg.HEAD,
                                     latest=self.RENEWED)
        self.assertEqual(explain_next.redelivery_outcome(seen), ("rearmed", "failed", ""))

    def test_explain_never_says_retry_re_arms_a_renewed_turn_and_does_not(self):
        # #3816: verdict 7 is the latest, and the turn shown is the failed one that answered 6.
        self.ran_out(verdict=6, key="verdict:6")
        self.assertEqual(self.retry_said(latest=7), ("verdict:6", "re-arms it"))
        self.assertEqual(self.retry_said(latest=6), ("", "re-arms it"))

    def test_explain_tells_two_verdicts_turns_at_a_head_apart(self):
        # The one shown (7's) may have written, so retry re-arms the older one alone.
        self.ran_out(verdict=6, key="verdict:6")
        self.set(self.turn("uncertain", head=fg.HEAD, key="verdict:7"), verdict_id=7)
        for latest, shown, named in ((8, "verdict:7", "the verdict turn for review 7"),
                                     (7, "", "the verdict turn")):
            self.assertEqual(self.retry_said(latest), (
                shown, f"re-arms the verdict turn for review 6 (failed), not {named}"))

    def retry_said(self, latest):
        seen = types.SimpleNamespace(loop=self.loop, repo=fg.REPO, number=7, head=fg.HEAD,
                                     latest={**self.RENEWED, "id": latest})
        seen.fixer_key = explain_next.redelivery_outcome(seen)[2]
        seen.fixer_rearm = explain_next.fixer_retry(seen)
        return seen.fixer_key, explain_next.retry_effect(seen)


if __name__ == "__main__":
    unittest.main()
