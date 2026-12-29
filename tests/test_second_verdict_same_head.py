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
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, gate, run_supervisor  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
