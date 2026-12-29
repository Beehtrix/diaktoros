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
from diaktoros.cli import common as cli_common, route_sync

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

    def test_turning_adjudication_off_with_a_new_role_for_its_account(self):
        # The command's other flags make the account a maintainer: it keeps its mapping, in the
        # first of the two writes as well, so a refusal between them loses nothing.
        write, tokens = cli_common._write_config, []

        def written(loop, **kwargs):
            path = write(loop, **kwargs)
            tokens.append(sorted(self.loop_json()["tokens"]))
            return path
        self.with_adjudicator()
        for role in ("--maintainer", "--operator-agent"):
            with self.subTest(role), mock.patch.object(cli_common, "_write_config", written):
                before = self.loop_file().read_bytes()
                out = self.ok("set", "--loop", "widgets", "--adjudicator", "off", role, ADJ)
                self.assertNotIn("token mapping", out)
                self.assertEqual(self.maintainers(), {READER, ADJ})
                self.assertEqual([ADJ in names for names in tokens], [True, True])
                self.ok("set", "--loop", "widgets", "--adjudicator-profile", "arbiter")
                self.loop_file().write_bytes(before)
                tokens.clear()
        self.ok("set", "--loop", "widgets", "--adjudicator", "off", "--maintainer", "owner")
        self.assertEqual(self.maintainers(), {READER, "owner"})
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

    def test_triage_shows_what_it_will_write(self):
        self.install()
        self.triage("--login", TRI, "--token", f"{TRI}={self.pat('tri')}")
        change = ("--login", TRI2, "--token", f"{TRI2}={self.pat('tri2')}")
        for extra in (("--dry-run",), ()):
            out = self.triage(*change, *extra)
            self.assertNotIn(f"{TRI} (the operator", out)
            self.assertEqual(out.count(f"{TRI} is in no seat now: its token mapping is removed"), 1)
        for extra in (("--dry-run",), ()):
            out = self.ok("triage", "--loop", "widgets", "--disable", *extra)
            self.assertEqual(out.count(f"{TRI2} is in no seat now: its token mapping is removed"), 1)

    def test_the_login_that_leaves_cannot_be_the_one_that_does_the_hook_work(self):
        # Its mapping goes at the write, and the hooks are reconciled after it.
        self.install()
        self.triage("--login", TRI, "--token", f"{TRI}={self.pat('tri')}")
        before, change = self.loop_file().read_bytes(), (
            "triage", "--loop", "widgets", "--login", TRI2, "--token", f"{TRI2}={self.pat('tri2')}",
            "--admin-token", TRI)
        for extra in (("--dry-run",), ()):
            rc, out = self.run_cli([*change, *extra])
            self.assertEqual(rc, 2, out)
            self.assertIn(f"refused: --admin-token {TRI} is the login this takes out", out)
            self.assertEqual(self.loop_file().read_bytes(), before)
        with mock.patch.object(route_sync, "_ensure_hooks", return_value=0) as hooks:
            self.ok(*change, "--maintainer", TRI)
        self.assertIn(TRI, hooks.call_args.args[0]["tokens"])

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
