"""One loop file the host refuses stops that repository only: the turns and broker writes of the
other loops go on, as their gates already do (#3627)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import unittest
from unittest import mock

import test_desktop_retry as fixture
from diaktoros import config, gate, gh

REFUSED = {"id": "other", "repo": "acme/other", "base": "main"}     # no reviewers: refused


class RefusedSibling(fixture.Fixture):
    def sibling(self, text):
        path = self.home / "review-loops.d" / "other.json"
        path.write_text(text)
        with self.assertRaises(config.ConfigError):
            config.load_id("other")

    def admitted(self):
        """The loop the wake path finds for an event of the healthy repository."""
        return gate.payload_loop({"repository": {"full_name": fixture.REPO}})

    def claim(self):
        """One pass of the worker over a queued review, GitHub answering."""
        row = self.row("pending")
        self.sup.production_config, self.sup.fixture_mode = self.home, False
        pull = {"number": 356, "state": "closed", "head": {"sha": fixture.HEAD}}
        with mock.patch.object(gh, "api", return_value=pull) as read:
            self.sup._run_one()
        return self.state_of(row["id"]), read.call_count

    def test_the_healthy_loops_turns_are_claimed(self):
        self.sibling(json.dumps(REFUSED))
        self.assertEqual(self.admitted()["id"], "widgets")
        row, reads = self.claim()
        self.assertGreater(reads, 0)
        self.assertEqual(row["error"], "PR closed before the review started")

    def test_the_healthy_loops_broker_finds_its_config(self):
        self.sibling(json.dumps(REFUSED))
        self.assertEqual(config.by_repo(fixture.REPO), self.admitted())

    def test_a_file_that_may_own_the_repository_still_denies(self):
        for text in ("{oops", json.dumps({**REFUSED, "repo": fixture.REPO}),
                     json.dumps({**self.loop, "id": "other"})):
            with self.subTest(text=text[:40]):
                (self.home / "review-loops.d" / "other.json").write_text(text)
                with self.assertRaises(config.ConfigError):
                    config.by_repo(fixture.REPO)
        self.sibling(json.dumps(REFUSED))
        with self.assertRaises(config.ConfigError):
            config.by_repo("acme/other")


if __name__ == "__main__":
    unittest.main()
