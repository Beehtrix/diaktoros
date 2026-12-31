"""A change request the sweep handed the fixer's gate, and the watchdog's quiet pass (#3719).

The delivery stays owed until the gate decides it (``verdict_delivery``), so the very next run
hands it over again: no run is quiet meanwhile. A record that outlives its verdict is delivered
by no sweep, and keeps no run full. Real sweeps, with ``test_watch_quiet``'s fixture.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_wakes_fixer as wakes  # noqa: E402
import test_watch_quiet as twq  # noqa: E402
from diaktoros import gh, verdict_delivery, watch_quiet  # noqa: E402
from scripts import watchdog  # noqa: E402

pr = twq.pr
LATER = "2026-12-10T10:05:00Z"


class OwedVerdict(twq.Quiet):
    def setUp(self):
        super().setUp()
        self.reviews, self.sent, self.taken = [wakes.verdict()], [], True

    def fire(self, _route, _event, payload, _tag, _host=None, **_):
        """The gateway takes the event, or refuses it; the gate does not decide it."""
        self.sent.append(payload["review"]["id"])
        self.token = payload[verdict_delivery.FIELD]
        return self.taken

    def run_once(self, prs, probe=twq.READS):
        """``Quiet.run_once``, with ``self.reviews`` on the pull request and ``fire`` as the
        gateway."""
        with mock.patch.object(gh, "auth_probe", return_value=probe), \
                mock.patch.object(gh, "_RECORD_FAILURES", False), \
                mock.patch.object(watchdog, "_recover", wraps=watchdog._recover) as full:
            self.out = self.sweep(prs, self.reviews, armed=self.ARMED, fire=self.fire)
        return bool(full.call_count)

    def owed(self) -> bool:
        return verdict_delivery.owed(self.loop, 7, 5, fg.HEAD)

    def test_a_verdict_the_gate_did_not_decide_is_delivered_by_the_very_next_run(self):
        self.assertTrue(self.run_once([pr(7)]))
        self.assertTrue(self.run_once([pr(7)]), "a delivery is owed: not a quiet run")
        self.assertEqual(self.sent, [5, 5])
        verdict_delivery.concluded(self.loop, 7, self.token)
        self.assertFalse(self.run_once([pr(7)]), "decided: quiet again")
        self.assertEqual(self.sent, [5, 5])

    def test_a_verdict_the_gateway_refused_is_delivered_by_the_very_next_run(self):
        self.taken = False
        self.assertTrue(self.run_once([pr(7)]))
        self.assertTrue(self.run_once([pr(7)]))
        self.assertEqual(self.sent, [5, 5])

    def test_a_record_no_sweep_delivers_any_more_keeps_no_run_full(self):
        approved = {**wakes.verdict(rid=6), "state": "APPROVED"}
        dismissed = {**wakes.verdict(), "state": "DISMISSED"}
        for what, reviews, now in (
                ("the head moved on", [], pr(7, at=LATER, head=twq.NEW_HEAD)),
                ("dismissed", [dismissed], pr(7, at=LATER)),
                ("approved since", [wakes.verdict(), approved], pr(7, at=LATER)),
                ("a draft again", [wakes.verdict()], pr(7, at=LATER, draft=True))):
            with self.subTest(what=what):
                self.reviews, self.sent = [wakes.verdict()], []
                self.assertTrue(self.run_once([pr(7)]))
                self.assertEqual(self.sent, [5])
                self.reviews = reviews
                self.assertTrue(self.run_once([now]), "the listing changed")
                self.assertTrue(self.owed(), "the record is still there")
                self.assertFalse(self.run_once([now]))
                self.assertEqual(self.sent, [5])

    def test_a_loop_moved_to_repo_hooks_is_not_kept_full_by_it(self):
        self.assertTrue(self.run_once([pr(7)]))
        self.ingress("repo-hooks")
        self.ARMED = True
        self.run_once([pr(7)])
        self.assertTrue(self.owed())
        self.assertFalse(self.run_once([pr(7)]))
        self.assertEqual(self.sent, [5])

    def test_a_list_that_cannot_be_read_is_not_called_decided(self):
        self.reviews = []
        for junk in (None, "junk", [7], [[7, 5]], [["x", 5, fg.HEAD]]):
            with self.subTest(junk=junk):
                self.run_once([pr(7)])
                self.assertFalse(self.run_once([pr(7)]))
                watch = self.st.watch()
                watch[watch_quiet.KEY]["verdicts"] = junk
                self.st.watch_save(watch)
                self.assertTrue(self.run_once([pr(7)]))
        watch = self.st.watch()
        del watch[watch_quiet.KEY]["verdicts"]           # an older version's entry
        self.st.watch_save(watch)
        self.assertTrue(self.run_once([pr(7)]))

    def test_a_malformed_row_does_not_hide_a_delivery_that_is_owed(self):
        for row in ([7, None, None], [7, None, fg.HEAD], [7, "5", fg.HEAD], [7, True, fg.HEAD],
                    [7, 5, None], [7, 5, ""], [7, 5, fg.HEAD[:7]], [7, 5, [fg.HEAD]],
                    [None, 5, fg.HEAD], [[7], 5, fg.HEAD], [8, 5, fg.HEAD]):
            with self.subTest(row=row):
                watch = self.st.watch()
                watch.pop(watch_quiet.KEY, None)         # each row starts from a full sweep
                self.st.watch_save(watch)
                self.sent = []
                self.assertTrue(self.run_once([pr(7)]))
                self.assertTrue(self.owed())
                watch = self.st.watch()
                self.assertEqual(watch[watch_quiet.KEY]["verdicts"], [[7, 5, fg.HEAD]])
                watch[watch_quiet.KEY]["verdicts"] = [row]
                self.st.watch_save(watch)
                self.assertTrue(self.run_once([pr(7)]), "owed: not a quiet run")
                self.assertEqual(self.sent, [5, 5])


for _name in dir(twq.Quiet):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(OwedVerdict):
        setattr(OwedVerdict, _name, None)

if __name__ == "__main__":
    unittest.main()
