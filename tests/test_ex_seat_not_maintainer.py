"""An account taken out of a seat is not the operator (#3645).

``config.operator_logins`` reads every mapped PAT login that is no seat's as the operator's own,
so a seat's account that a command takes out of its seat, its mapping left behind, turned into a
maintainer: its old comments reached both seats as the operator's directions.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import unittest
from unittest import mock

import test_token_file_settings as fixtures
from test_token_file_settings import ADJ, READER

from diaktoros import config, gh

TRI, TRI2 = "tri-acct", "tri2-acct"


class ExSeatIsNoMaintainer(unittest.TestCase):
    for _name in ("setUp", "pat", "run_cli", "init_argv", "loop_file", "loop_json", "install"):
        locals()[_name] = getattr(fixtures.TokenFileSettingsTests, _name)

    def ok(self, *argv):
        rc, out = self.run_cli(list(argv))
        self.assertEqual(rc, 0, out)
        return out

    def maintainers(self):
        return config.maintainers(config.load_id("widgets"))

    def with_adjudicator(self):
        self.install("--adjudicator-login", ADJ, "--token", f"{ADJ}={self.pats['adj']}")
        self.assertEqual(self.maintainers(), {READER})

    def triage(self, *extra):
        return self.ok("triage", "--loop", "widgets", "--enable", "--triage-profile", "arbiter",
                       "--author", "owner", "--labels", "bug", *extra)

    def test_clearing_the_adjudicators_login(self):
        self.with_adjudicator()
        out = self.ok("set", "--loop", "widgets", "--adjudicator-login", "")
        self.assertEqual(self.maintainers(), {READER})
        self.assertIn(ADJ, out)
        self.assertTrue(self.pats["adj"].exists())

    def test_turning_adjudication_off(self):
        self.with_adjudicator()
        out = self.ok("set", "--loop", "widgets", "--adjudicator", "off")
        self.assertEqual(self.maintainers(), {READER})
        self.assertEqual(out.count(f"{ADJ} is in no seat now: its token mapping is removed"), 1)

    def test_turning_adjudication_off_with_another_setting(self):
        self.with_adjudicator()
        self.ok("set", "--loop", "widgets", "--adjudicator", "off", "--cap", "5")
        self.assertEqual(self.maintainers(), {READER})
        self.assertNotIn(ADJ, self.loop_json()["tokens"])

    def test_identity_keeps_the_old_mapping_and_says_what_it_means(self):
        # `identity` promises that the old credential stays mapped until the operator removes it.
        self.with_adjudicator()
        with mock.patch.object(gh, "principal", side_effect=lambda _l, login, fetch=None:
                               {"login": login, "id": 4242}):
            out = self.ok("identity", "--loop", "widgets", "--seat", "adjudicator", "--pat",
                          f"{TRI}={self.pat('tri')}")
        self.assertIn(ADJ, self.loop_json()["tokens"])
        self.assertIn(f"{ADJ} is in no seat now, but its token stays mapped", out)

    def test_triage_turned_off_or_given_another_login(self):
        self.install()
        self.triage("--login", TRI, "--token", f"{TRI}={self.pat('tri')}")
        self.triage("--login", TRI2, "--token", f"{TRI2}={self.pat('tri2')}")
        self.assertEqual(self.maintainers(), {READER})
        self.ok("triage", "--loop", "widgets", "--disable")
        self.assertEqual(self.maintainers(), {READER})
        # One the operator lists is a maintainer by their word, and keeps its mapping.
        self.triage("--login", TRI, "--token", f"{TRI}={self.pat('tri')}")
        self.triage("--login", TRI2, "--token", f"{TRI2}={self.pat('tri2')}", "--maintainer", TRI)
        self.assertIn(TRI, self.loop_json()["tokens"])
        self.assertEqual(self.maintainers(), {READER, TRI})


if __name__ == "__main__":
    unittest.main()
