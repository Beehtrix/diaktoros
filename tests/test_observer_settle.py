"""`hermes dk observer --settle` (#724): an uncertain notice can be settled by a person."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import tempfile
import time
import unittest
from argparse import Namespace
from unittest.mock import patch

from diaktoros import observer
from diaktoros.cli import operations
from diaktoros.state import LoopState

import _ledger_guard  # noqa: E402

setUpModule, tearDownModule = _ledger_guard.module_home()

KEY = "private:157:abc:fixed:-"


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop = {"id": "private", "repo": "owner/private", "state_dir": self.temp.name,
                     "host": "", "observer": {"route": "private-observe", "profile": "default",
                                               "deliver": "telegram"}}
        self.state = LoopState(self.loop)
        old = time.time() - 10 * 86400
        self.write({KEY: {"status": "uncertain", "event": "fixed", "number": 157, "at": old,
                          "delivery": "delivery-1", "message": "fixed #157", "attempts": 1,
                          "error": "POST result unverified"},
                    "k:delivered": {"status": "delivered", "event": "opened", "number": 1,
                                    "at": old},
                    "k:pending": {"status": "pending", "event": "opened", "number": 2,
                                  "at": time.time()}})

    def write(self, entries):
        pathlib.Path(self.state.observations).write_text(json.dumps({"entries": entries}))

    def entry(self, key=KEY):
        return json.loads(pathlib.Path(self.state.observations).read_text())["entries"][key]

    def run_cmd(self, **kw):
        args = Namespace(**{"loop": "private", "list": False, "settle": None,
                            "delivered": False, "not_delivered": False, **kw})
        out = io.StringIO()
        with patch.object(operations.config, "load_id", return_value=self.loop), \
                patch.object(operations.state_mod, "state_for", return_value=self.state), \
                contextlib.redirect_stdout(out):
            rc = operations.cmd_observer(args)
        return rc, out.getvalue()

    def test_delivered_records_receipt_and_no_longer_owed(self):
        self.assertEqual(observer.unsettled(self.state), 2)
        rc, out = self.run_cmd(settle=KEY, delivered=True)
        self.assertEqual(rc, 0, out)
        entry = self.entry()
        self.assertEqual((entry["status"], entry["settled_by"]), ("delivered", "operator"))
        self.assertIn("settled_at", entry)
        self.assertEqual(observer.unsettled(self.state), 1)  # only the pending one remains
        self.assertNotIn(KEY, dict(observer.owed_entries(self.state)))

    def test_not_delivered_is_sent_once_by_the_sweep_with_original_id(self):
        rc, out = self.run_cmd(settle=KEY, not_delivered=True)
        self.assertEqual(rc, 0, out)
        sent = []

        def post(loop, block, tag, delivery, urgent=False):
            sent.append((block["message"], delivery))
            return True, "", False

        with patch.object(observer, "configured", return_value=""), \
                patch.object(observer, "_post", side_effect=post):
            self.assertEqual(observer.retry(self.loop, self.state), 1)
            self.assertEqual(observer.retry(self.loop, self.state), 0)
        self.assertEqual(sent, [("fixed #157", "delivery-1")])
        self.assertEqual(self.entry()["status"], "delivered")

    def test_not_delivered_gets_only_one_retry(self):
        self.run_cmd(settle=KEY, not_delivered=True)
        calls = []
        with patch.object(observer, "configured", return_value=""), \
                patch.object(observer, "_post",
                             side_effect=lambda *a, **k: calls.append(1) or (False, "down", False)):
            observer.retry(self.loop, self.state)
            observer.retry(self.loop, self.state)
        self.assertEqual(len(calls), 1)

    def test_refuses_delivered_pending_and_unknown(self):
        for key in ("k:delivered", "k:pending"):
            rc, out = self.run_cmd(settle=key, delivered=True)
            self.assertEqual(rc, 2)
            self.assertIn(key, out)
        self.assertEqual(self.entry("k:pending")["status"], "pending")
        rc, out = self.run_cmd(settle="nope", delivered=True)
        self.assertEqual(rc, 2)
        self.assertIn(KEY, out)  # names the owed keys

    def test_needs_exactly_one_verdict(self):
        self.assertEqual(self.run_cmd(settle=KEY)[0], 2)
        self.assertEqual(self.run_cmd(settle=KEY, delivered=True, not_delivered=True)[0], 2)
        self.assertEqual(self.entry()["status"], "uncertain")

    def test_status_check_is_enforced_by_settle(self):
        # Without the 'uncertain' check a delivered entry would be rewritten and re-sent.
        with self.assertRaises(observer.SettleError):
            observer.settle(self.state, "k:delivered", delivered=False)
        self.assertEqual(self.entry("k:delivered")["status"], "delivered")

    def test_status_lists_uncertain_entry_and_the_settle_command(self):
        # Drives cmd_status itself, so dropping the _print_uncertain call turns this red.
        from diaktoros import config
        full = config.normalize({
            "id": "private", "repo": "owner/private", "host": "https://gw.example",
            "state_dir": self.temp.name, "fixers": ["fix"], "reviewers": ["review"],
            "tokens": {}, "read_token": "read",
            "seats": {"reviewer": {"route": "r", "profile": "critic", "login": "review"},
                      "fixer": {"route": "f", "profile": "coder", "login": "fix"}},
            "observer": {"route": "private-observe", "profile": "default",
                         "deliver": "telegram"}})
        out = io.StringIO()
        with patch.object(operations.config, "load_id", return_value=full), \
                patch.object(operations.state_mod, "state_for", return_value=self.state), \
                patch.object(operations, "_print_ledger_runs"), \
                contextlib.redirect_stdout(out):
            operations.cmd_status(Namespace(loop="private", seat=None, json=False))
        text = out.getvalue()
        for want in (KEY, "fixed #157", "10d 0h old", "POST result unverified",
                     "hermes dk observer --loop private --settle KEY"):
            self.assertIn(want, text)

    def test_list_shows_uncertain(self):
        rc, out = self.run_cmd(list=True)
        self.assertEqual(rc, 0)
        self.assertIn(KEY, out)
        self.assertIn("fixed #157", out)


DIGEST = "private:-:nohead:digest:m1"


class DigestRetentionTests(unittest.TestCase):
    """#3549: a digest that still owes its members a retry outlives the receipt retention."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.loop = {"id": "private", "repo": "owner/private", "state_dir": temp.name,
                     "host": "https://owner.example",
                     "observer": {"route": "private-observe", "profile": "default",
                                  "deliver": "telegram"}}
        self.state = LoopState(self.loop)
        self.start = 1_800_000_000.0
        self.posts = []

    def write(self, entries):
        pathlib.Path(self.state.observations).write_text(json.dumps({"entries": entries}))

    def at(self, now, call, answer=(True, "", False)):
        """``call`` with the clock at ``now`` and every POST recorded and given ``answer``."""
        def post(loop, block, tag, delivery="", urgent=False):
            self.posts.append(delivery)
            return answer

        with patch.object(observer, "configured", return_value=""), \
                patch.object(observer.time, "time", return_value=now), \
                patch.object(observer, "_post", side_effect=post):
            return call()

    def retry(self, now, **kw):
        return self.at(now, lambda: observer.retry(self.loop, self.state), **kw)

    def flush(self, now, **kw):
        return self.at(now, lambda: observer.flush(self.loop, self.state), **kw)

    def statuses(self):
        entries = json.loads(pathlib.Path(self.state.observations).read_text())["entries"]
        return {key: entry["status"] for key, entry in entries.items()}

    def ambiguous_digest(self):
        """One member flushed into a digest whose POST may or may not have landed."""
        self.write({"m1": {"status": "queued", "event": "opened", "number": 7, "head": "a" * 40,
                           "summary": "opened #7", "message": "opened #7", "attempts": 0,
                           "at": self.start, "queued_at": self.start}})
        self.posts.clear()
        self.assertFalse(self.flush(self.start, answer=(False, "HTTP 500", True)))
        self.assertEqual(self.statuses(), {"m1": "uncertain", DIGEST: "uncertain"})

    def test_an_owed_digest_retry_survives_the_retention(self):
        for age in (observer.RETENTION_S - 1, observer.RETENTION_S, observer.RETENTION_S + 500):
            with self.subTest(age=age):
                self.ambiguous_digest()
                observer.settle(self.state, DIGEST, delivered=False, now=self.start)
                self.assertEqual(self.retry(self.start + age), 1)
                self.assertEqual(self.retry(self.start + age + 1), 0)
                self.assertFalse(self.flush(self.start + age + 1))
                self.assertEqual(self.statuses(), {"m1": "delivered", DIGEST: "delivered"})
                self.assertEqual(len(self.posts), 2)      # the ambiguous one, and one retry
                self.assertEqual(self.posts[0], self.posts[1])
                self.assertEqual(observer.unsettled(self.state), 0)

    def test_another_write_past_the_retention_keeps_the_owed_digest(self):
        # notify prunes too, and may run before the sweep's retry.
        late = self.start + observer.RETENTION_S + 500
        self.ambiguous_digest()
        observer.settle(self.state, DIGEST, delivered=False, now=self.start)
        self.at(late, lambda: observer.notify(self.loop, self.state, "opened", 8, "b" * 40))
        self.assertEqual(self.statuses()[DIGEST], "failed")
        self.assertEqual(self.retry(late), 1)
        self.assertEqual(self.statuses()["m1"], "delivered")

    def test_a_muted_feed_keeps_the_owed_digest_until_it_is_unmuted(self):
        late = self.start + observer.RETENTION_S + 500
        self.ambiguous_digest()
        observer.settle(self.state, DIGEST, delivered=False, now=self.start)
        with patch.object(observer, "configured", return_value="muted"), \
                patch.object(observer.time, "time", return_value=late):
            self.assertEqual(observer.retry(self.loop, self.state), 0)
        self.assertEqual(self.statuses(), {"m1": "digesting", DIGEST: "failed"})
        self.assertEqual(self.retry(late + 1), 1)

    def test_a_spent_digest_past_the_retention_is_left_settleable(self):
        late = self.start + observer.RETENTION_S + 500
        self.ambiguous_digest()
        observer.settle(self.state, DIGEST, delivered=False, now=self.start)
        self.assertEqual(self.retry(self.start + 1, answer=(False, "no route", False)), 0)
        self.assertEqual(self.retry(late), 0)
        self.assertEqual(self.statuses(), {"m1": "uncertain", DIGEST: "uncertain"})
        self.assertEqual(len(self.posts), 2)

    def test_an_unknown_first_attempt_is_kept_and_never_resent(self):
        self.ambiguous_digest()
        self.assertEqual(self.retry(self.start + observer.RETENTION_S + 500), 0)
        self.assertEqual(self.statuses(), {"m1": "uncertain", DIGEST: "uncertain"})
        self.assertEqual(len(self.posts), 1)

    def test_a_delivered_digest_is_still_forgotten(self):
        self.ambiguous_digest()
        observer.settle(self.state, DIGEST, delivered=True, now=self.start)
        self.retry(self.start + observer.RETENTION_S)
        self.assertEqual(self.statuses(), {"m1": "delivered", DIGEST: "delivered"})
        self.retry(self.start + observer.RETENTION_S + 1)
        self.assertEqual(self.statuses(), {})

    def test_an_already_orphaned_member_is_settled_by_a_person_not_resent(self):
        # What an older version left: the member `digesting`, its digest pruned.
        self.write({"m1": {"status": "digesting", "event": "opened", "number": 7,
                           "message": "opened #7", "attempts": 0, "at": self.start}})
        self.assertEqual(self.retry(self.start + 1), 0)
        self.assertEqual(self.posts, [])
        self.assertEqual([key for key, _ in observer.owed_entries(self.state)], ["m1"])
        observer.settle(self.state, "m1", delivered=False, now=self.start + 2)
        self.assertEqual(self.retry(self.start + 3), 1)
        self.assertEqual(self.statuses(), {"m1": "delivered"})
        self.assertEqual(len(self.posts), 1)

    def queue(self, key, number, now):
        """Add one member waiting for a digest to the ledger."""
        path = pathlib.Path(self.state.observations)
        entries = json.loads(path.read_text())["entries"] if path.exists() else {}
        self.write({**entries, key: {"status": "queued", "event": "opened", "number": number,
                                     "head": "a" * 40, "summary": f"opened #{number}",
                                     "message": f"opened #{number}", "attempts": 0,
                                     "at": now, "queued_at": now}})

    def test_a_retry_that_may_have_landed_does_not_block_later_events(self):
        # #3548: the pre-POST failure put the member back in `queued`, and the retry left it there.
        later = "private:-:nohead:digest:m2"
        for age in (1, observer.RETENTION_S + 500):
            with self.subTest(age=age):
                self.write({})
                self.posts.clear()
                self.queue("m1", 7, self.start)
                self.assertFalse(self.flush(self.start, answer=(False, "no route", False)))
                self.assertEqual(self.statuses(), {"m1": "queued", DIGEST: "failed"})
                self.assertEqual(self.retry(self.start + age, answer=(False, "HTTP 500", True)), 0)
                self.assertEqual(self.statuses(), {"m1": "uncertain", DIGEST: "uncertain"})
                self.queue("m2", 8, self.start + age)
                self.assertTrue(self.flush(self.start + age + 1))
                self.assertEqual(self.statuses(), {"m1": "uncertain", DIGEST: "uncertain",
                                                   "m2": "delivered", later: "delivered"})
                self.assertEqual(self.batch(later), ["m2"])        # the old one is not sent again
                self.assertEqual(len(self.posts), 3)
                self.assertEqual(self.posts[0], self.posts[1])
                self.assertNotEqual(self.posts[1], self.posts[2])
                observer.settle(self.state, DIGEST, delivered=True, now=self.start + age + 2)
                self.assertEqual(self.statuses()["m1"], "delivered")

    def batch(self, key):
        return json.loads(pathlib.Path(self.state.observations).read_text())["entries"][key]["batch"]

    def test_an_unreadable_batch_neither_stops_a_retry_nor_orphans_a_member(self):
        good = {"status": "failed", "retryable": True, "event": "fixed", "number": 9,
                "message": "fixed #9", "attempts": 1, "at": self.start, "delivery": "delivery-9"}
        member = {"status": "digesting", "event": "opened", "number": 7, "message": "opened #7",
                  "attempts": 0, "at": self.start}
        digest = {"status": "uncertain", "event": observer.DIGEST_EVENT, "at": self.start}
        for bad in ({"batch": [{"bad": "member"}]}, {"batch": 5}, {"batch": "m1"},
                    {"batch": None}, {"batch": ["m2", 3]}, {}):
            with self.subTest(bad=bad), patch.object(observer, "log") as said:
                self.posts.clear()
                self.write({"m1": member, DIGEST: {**digest, **bad}, "good": good})
                self.assertEqual(self.retry(self.start + 1), 1)
                self.assertEqual(self.posts, ["delivery-9"])
                self.assertEqual(self.statuses(), {"m1": "digesting", DIGEST: "uncertain",
                                                   "good": "delivered"})
                self.assertTrue(any("batch is unreadable" in call.args[0]
                                    for call in said.call_args_list), said.call_args_list)

    BAD_BATCHES = ({"batch": None}, {}, {"batch": []}, {"batch": 5}, {"batch": "m1"},
                   {"batch": [{"bad": "member"}]}, {"batch": ["m2", 3]})

    def damaged(self, digest):
        """A ledger with one waiting member and ``digest``, whose batch may have named it."""
        self.posts.clear()
        self.write({"m1": {"status": "digesting", "event": "opened", "number": 7,
                           "message": "opened #7", "attempts": 0, "at": self.start},
                    DIGEST: digest})

    def test_an_expired_digest_with_an_unreadable_batch_does_not_orphan_its_member(self):
        # Pruned first, the digest would take with it the only sign that its batch was unreadable.
        late = self.start + observer.RETENTION_S + 500
        spent = {"event": observer.DIGEST_EVENT, "message": "1 transition", "retryable": True,
                 "attempts": observer.MAX_ATTEMPTS, "at": self.start}
        cases = [({**spent, "status": status, **bad}, after)
                 for status, after in (("failed", "uncertain"), ("delivered", "delivered"))
                 for bad in self.BAD_BATCHES]
        cases += [({"status": "delivered", "at": self.start}, "delivered"), (None, None)]
        for digest, after in cases:
            with self.subTest(digest=digest), patch.object(observer, "log") as said:
                self.damaged(digest)
                # notify prunes too, and may run before the sweep.
                self.at(late, lambda: observer.notify(self.loop, self.state, "opened", 8, "b" * 40))
                self.posts.clear()
                for sweep in (1, 2):
                    self.assertEqual(self.retry(late + sweep), 0)
                entries = json.loads(pathlib.Path(self.state.observations).read_text())["entries"]
                self.assertEqual(entries["m1"]["status"], "digesting")
                self.assertIn(DIGEST, entries)
                self.assertEqual((entries[DIGEST] or {}).get("status"), after)
                self.assertEqual(self.posts, [])
                self.assertTrue(any("batch is unreadable" in call.args[0]
                                    for call in said.call_args_list), said.call_args_list)

    def test_an_owed_digest_with_an_unreadable_batch_is_settled_and_sent_once(self):
        late = self.start + observer.RETENTION_S + 500
        for bad in self.BAD_BATCHES:
            with self.subTest(bad=bad):
                self.damaged({"event": observer.DIGEST_EVENT, "message": "1 transition",
                              "status": "uncertain", "attempts": 1, "at": self.start,
                              "delivery": "d-1", **bad})
                observer.settle(self.state, DIGEST, delivered=False, now=self.start)
                self.assertEqual(self.retry(late), 1)
                self.assertEqual(self.retry(late + 1), 0)
                self.assertEqual(self.posts, ["d-1"])
                self.assertEqual(self.statuses(), {"m1": "digesting", DIGEST: "delivered"})

    def test_a_single_notice_whose_key_mentions_a_digest_is_not_one(self):
        key = "private:7:head:ci_failed:build:digest:x"
        self.write({key: {"event": "ci_failed", "status": "failed", "retryable": True,
                          "attempts": observer.MAX_ATTEMPTS, "at": self.start},
                    "m1": {"status": "digesting", "event": "opened", "number": 7,
                           "message": "opened #7", "attempts": 0, "at": self.start}})
        self.retry(self.start + observer.RETENTION_S + 1)
        self.assertEqual(self.statuses(), {"m1": "uncertain"})

    def test_an_unreadable_delivered_digest_expires_once_no_member_is_digesting(self):
        self.write({DIGEST: {"event": observer.DIGEST_EVENT, "status": "delivered",
                             "batch": None, "at": self.start}})
        self.retry(self.start + observer.RETENTION_S + 1)
        self.assertEqual(self.statuses(), {})


if __name__ == "__main__":
    unittest.main()
