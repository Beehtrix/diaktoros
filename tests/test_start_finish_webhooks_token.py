"""The webhooks part's admin token, against a real loop file and a GitHub that keeps webhooks (#3378).

The loop's own account cannot manage the repository's webhooks, so the part asks for an admin's
token (``start_finish_webhooks_admin``). These run the real prompt's checks against the stub
GitHub (tests/_hook_world.py, which also answers whose a token is), then the real ``set``,
``apply --hooks`` and ``arm``: where the token ends up when the move works, and that neither a
mapping nor a file of this run's is left when it does not.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import io
import json
import os
import pathlib
import stat
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_finish_webhooks_loop as base  # noqa: E402
from diaktoros import config, gate, selftest  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402
from diaktoros.cli import setup_command, start_command, start_keys  # noqa: E402
from diaktoros.cli import start_finish_webhooks as hooks  # noqa: E402
from diaktoros.cli import start_finish_webhooks_admin as admins  # noqa: E402
from diaktoros.cli import start_finish_webhooks_undo as undo  # noqa: E402

THERE, UNDONE = base.THERE, base.UNDONE
SECRET = "ghp_adminTOKENadminTOKENadminTOKEN0123"
WHY = "The loop has no token for boss"


class Token(base.World):
    def setUp(self):
        super().setUp()
        # The loop's own account can read the repository's webhooks and not change them (a
        # fine-grained token with Webhooks: read); "boss" is an admin.
        self.set_world(readonly=[self.reader], user="boss")
        self.theirs = self.tmp / "boss.pat"             # a file of the person's own
        self.theirs.write_text(SECRET + "\n")
        self.theirs.chmod(0o600)
        self.key = start_keys.destination("boss")       # where a typed one is saved
        self.said = io.StringIO()

        def whose(_token, _repo):                       # GitHub's answer to "whose token is this"
            login = self.on_github("user")
            if not login:
                raise FetchDenied("GitHub did not say")
            return login
        self.enterContext(mock.patch.object(admins.try_target, "login", side_effect=whose))

    def ask(self, file=None, typed=(SECRET,), wanted="", loop=None):
        """The prompt as the part runs it: ``file`` is ``--hook-admin-token-file``, else the
        token is ``typed`` at the keyboard (one entry per try)."""
        args = argparse.Namespace(hook_admin_token=str(file) if file else "")
        keyboard = iter(typed)
        with mock.patch.object(start_command, "_typed", side_effect=lambda _ask: next(keyboard, "")), \
                redirect_stdout(self.said):
            given = admins.ask(args, loop or self.loop, WHY, wanted, selftest.Redactor())
        if given:
            self.addCleanup(given.done)
        return given

    def move(self, given) -> tuple:
        wrong, wrote = given.save()
        self.assertEqual(wrong, "")
        with redirect_stdout(self.said):
            code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE, given.login,
                               "acme/widgets", given, wrote)
        return code, self.said.getvalue()

    def now(self) -> dict:
        return json.loads(self.file.read_bytes())

    def test_an_admin_the_loop_has_no_token_for_is_asked_for(self):
        self.assertEqual(hooks._ready(self.loop, self.after, "boss"), (WHY, True))
        self.assertEqual(hooks._ready(self.loop, self.after, self.reader), ("", False),
                         "the loop's own account reads them: whether it may write is not known yet")

    def test_a_reader_that_cannot_read_the_webhooks_stops_it_whoever_would_create_them(self):
        # #3498 review, F1: on webhooks the gates and the watchdog ask as the reader whether the
        # loop is armed. An admin's token does not help them, so it is not asked for.
        self.set_world(refuse=[self.reader], readonly=[])
        for admin in (self.reader, "boss"):
            with self.subTest(admin):
                wrong, askable = hooks._ready(self.loop, self.after, admin)
                self.assertFalse(askable)
                self.assertRegex(wrong, r"^reader-acct, the account the loop reads with, cannot read "
                                        r"the webhooks of acme/widgets \(.*HTTP 404")
                self.assertIn("On webhooks the loop checks its own webhooks as that account, so its "
                              "token must be able to read them", wrong)
        self.assertEqual(self.writes(), [])

    def test_the_readers_own_token_fails_at_the_create_and_the_move_is_undone(self):
        # Read and not write passes the first look (#3496): it is found out at the create.
        with redirect_stdout(self.said):
            code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE, self.reader,
                               "acme/widgets")
        self.assertEqual(code, 1, self.said.getvalue())
        self.assertIn("`apply --hooks` could not create them", self.said.getvalue())
        self.assertEqual((self.file.read_bytes(), self.on_github()), (self.shown, []))

    def test_after_the_move_the_gate_and_the_watchdog_can_tell_the_loop_is_armed(self):
        # #3498 review, F1, end to end: not the wizard's own ping as the admin, but what the
        # unattended loop asks as its reader.
        code, out = self.move(self.ask())
        self.assertEqual(code, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual(gate.hooks_read(loop), (True, ""))
        self.set_world(refuse=[self.reader], readonly=[])       # what it would be otherwise
        self.assertIsNone(gate.hooks_read(loop)[0])

    def test_a_typed_token_is_checked_saved_after_the_yes_and_used_for_the_webhooks(self):
        given = self.ask()
        self.assertEqual((given.login, given.file, given.value), ("boss", self.key, SECRET))
        self.assertFalse(self.key.exists(), "nothing is saved by asking")
        self.assertEqual(self.now(), json.loads(self.shown), "and nothing changed")
        code, out = self.move(given)
        self.assertEqual(code, 0, out)
        self.assertEqual((self.key.read_text().strip(), stat.S_IMODE(self.key.stat().st_mode)),
                         (SECRET, 0o600))
        self.assertEqual(self.now()["tokens"]["boss"], str(self.key))
        self.assertEqual(undo.state("widgets", self.shown, THERE, tokens=given.tokens), "moved")
        made = [call for call in self.on_github("calls") if call[0] == "POST" and call[1].endswith("/hooks")]
        self.assertEqual([call[2] for call in made], ["boss", "boss"], "created as the admin")
        self.assertEqual(len(self.on_github()), 2)
        self.assertNotIn(SECRET, out)

    def test_a_file_of_the_persons_own_is_read_where_it_is_and_never_written(self):
        given = self.ask(file=self.theirs)
        self.assertEqual((given.login, given.file, given.value), ("boss", self.theirs.resolve(), ""))
        self.assertIn("read from", given.says(selftest.Redactor()))
        code, out = self.move(given)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.now()["tokens"]["boss"], str(self.theirs.resolve()))
        self.assertFalse(self.key.exists(), "no copy of it is made")
        self.assertEqual(self.theirs.read_text(), SECRET + "\n")

    def test_a_move_that_fails_leaves_no_mapping_and_no_file_of_this_runs(self):
        self.set_world(ping=401)
        given = self.ask()
        code, out = self.move(given)
        self.assertEqual(code, 1, out)
        self.assertIn(UNDONE, out)
        self.assertEqual(self.file.read_bytes(), self.shown, "the mapping is gone with the move")
        self.assertFalse(self.key.exists(), "and so is the token this run saved")
        self.assertEqual(self.on_github(), [])
        self.assertNotIn(SECRET, out)

    def test_a_move_that_fails_never_touches_the_persons_own_file(self):
        self.set_world(ping=401)
        code, out = self.move(self.ask(file=self.theirs))
        self.assertEqual(code, 1, out)
        self.assertIn(UNDONE, out)
        self.assertEqual(self.file.read_bytes(), self.shown)
        self.assertEqual(self.theirs.read_text(), SECRET + "\n")

    def test_a_key_file_that_was_there_before_this_run_is_not_deleted_by_its_undo(self):
        self.assertEqual(start_keys.save(SECRET, self.key), "")     # an earlier run's, same token
        self.set_world(ping=401)
        given = self.ask()
        self.assertEqual(given.save(), ("", False), "there already: not this run's to delete")
        given = self.ask()
        code, out = self.move(given)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.file.read_bytes(), self.shown)
        self.assertEqual(self.key.read_text().strip(), SECRET)

    def test_a_loop_changed_meanwhile_keeps_its_mapping_and_the_file_and_both_are_named(self):
        given = self.ask()
        code, out = self.move(given)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--cap", "7"])[0], 0)
        left = undo.undo("widgets", self.shown, THERE, [101, 102], "boss", self.verb,
                         given.tokens, (self.key, SECRET))
        self.assertEqual(self.on_github(), [], "its webhooks are deleted, as the admin")
        self.assertEqual(len(left), 2, left)
        self.assertIn("the loop is no longer as this part left it, so it was not set back", left[0])
        self.assertIn("the loop still maps boss's token: remove its line under \"tokens\" in "
                      f"{self.file}", left[1])
        self.assertEqual(self.now()["tokens"]["boss"], str(self.key), "the loop still reads it")
        self.assertTrue(self.key.exists(), "so the file stays")

    def test_a_mapping_that_cannot_be_taken_back_keeps_its_file_and_is_named(self):
        self.set_world(ping=401)
        given = self.ask()
        with mock.patch.object(undo, "_unhost", return_value=False):
            code, out = self.move(given)
        self.assertEqual(code, 1, out)
        self.assertIn("Undoing it did not finish.", out)
        self.assertIn("the loop still maps boss's token: remove its line under \"tokens\"", out)
        self.assertEqual(self.now()["tokens"]["boss"], str(self.key))
        self.assertTrue(self.key.exists(), "the loop still reads it, so the file is not deleted")
        self.assertEqual(self.now()["ingress"], "sweep", "the move itself was set back")

    def saved_then(self, verb):
        """The typed token saved, then the move with ``set`` replaced by ``verb``."""
        given = self.ask()
        wrong, wrote = given.save()
        self.assertEqual((wrong, wrote, self.key.exists()), ("", True, True))
        code = None
        with mock.patch.object(setup_command, "_verb", side_effect=verb), redirect_stdout(self.said):
            try:
                code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE, "boss",
                                   "acme/widgets", given, wrote)
            except KeyboardInterrupt:
                code = "interrupted"
        return code, self.said.getvalue()

    def test_a_set_that_refuses_leaves_no_token_of_this_runs_on_disk(self):            # F2
        code, out = self.saved_then(lambda *_argv: 2)
        self.assertEqual(code, 2, out)
        self.assertIn("The loop is as it was; nothing was changed. The token this run saved was "
                      "deleted.", out)
        self.assertFalse(self.key.exists())
        self.assertEqual(self.file.read_bytes(), self.shown)

    def test_ctrl_c_before_the_move_leaves_no_token_of_this_runs_on_disk(self):         # F2
        def verb(*_argv):
            raise KeyboardInterrupt
        code, out = self.saved_then(verb)
        self.assertEqual(code, "interrupted", out)
        self.assertIn("The token this run saved was deleted.", out)
        self.assertFalse(self.key.exists())

    def test_a_loop_someone_else_changed_before_the_set_keeps_the_file_and_names_it(self):  # F2
        real = setup_command._verb

        def verb(*argv):                    # another change lands first: the bound `set` refuses
            self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--cap", "7"])[0], 0)
            return real(*argv)
        code, out = self.saved_then(verb)
        self.assertEqual(code, 2, out)
        self.assertIn(f"The token this run saved is at {self.key} and was left, since the loop may "
                      "be using it: delete that file if `hermes dk show --loop widgets` does not "
                      "name it.", out)
        self.assertTrue(self.key.exists())
        self.assertNotIn("boss", self.now()["tokens"])

    def test_a_file_another_run_made_in_the_same_moment_is_not_this_runs_to_delete(self):   # F3
        real, other = start_keys._there, []

        def before_the_look(fd, to, value):     # the other run saves first: found, not created
            if not other:
                other.append(1)
                self.assertEqual(start_keys.write(SECRET, self.key), ("", True))
            return real(fd, to, value)

        def after_the_look(fd, to, value):      # it saves between the look and the create
            found = real(fd, to, value)
            if not other:
                other.append(1)
                self.assertEqual(start_keys.write(SECRET, self.key), ("", True))
            return found
        for when, got in ((before_the_look, ""), (after_the_look, "could not write")):
            with self.subTest(when.__name__):
                other.clear()
                self.key.unlink(missing_ok=True)
                given = self.ask()
                with mock.patch.object(start_keys, "_there", side_effect=when):
                    wrong, wrote = given.save()
                self.assertFalse(wrote, "whatever else: the other run made it")
                self.assertTrue(wrong.startswith(got), wrong)
                self.assertEqual(self.key.read_text().strip(), SECRET)
        # And through the undo of a failed move: the other run's file is still there.
        self.key.unlink()
        self.set_world(ping=401)
        other.clear()
        given = self.ask()
        with mock.patch.object(start_keys, "_there", side_effect=before_the_look):
            wrong, wrote = given.save()
        self.assertEqual((wrong, wrote), ("", False))
        with redirect_stdout(self.said):
            code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE, "boss",
                               "acme/widgets", given, wrote)
        self.assertEqual((code, self.file.read_bytes()), (1, self.shown), self.said.getvalue())
        self.assertEqual(self.key.read_text().strip(), SECRET, "the other run's file")

    def refused(self, why: str, **how):
        self.assertIsNone(self.ask(**how))
        said = self.said.getvalue()
        self.assertIn(why, said)
        self.assertTrue(said.endswith("Nothing was changed and no token was saved.\n"), said)
        self.assertFalse(self.key.exists())
        self.assertEqual(self.now(), json.loads(self.shown))
        self.assertEqual([call for call in self.on_github("calls") if call[0] != "GET"], [])
        self.assertNotIn(SECRET, said)
        self.assertEqual(list(pathlib.Path(admins.tempfile.gettempdir()).glob("dk-hook-admin-*")), [],
                         "the scratch directory that held the token is removed")

    def test_an_account_the_loop_already_has_a_token_for_is_refused(self):
        for login in (self.reader, self.loop["seats"]["reviewer"]["login"],
                      self.loop["seats"]["fixer"]["login"]):
            with self.subTest(login):
                self.said = io.StringIO()
                self.set_world(user=login.upper())      # a login is one account whatever its case
                self.refused(f"that is {login.upper()}, an account this loop already has a token "
                             "for, and saving this one would replace it.", typed=(SECRET,) * 3)

    def test_a_token_that_cannot_read_the_webhooks_either_is_refused(self):
        self.set_world(refuse=["try"])
        self.refused("boss's token cannot read the webhooks of acme/widgets either (",
                     typed=(SECRET,) * 3)

    def test_a_token_of_another_account_than_the_one_named_is_refused(self):
        self.refused("that token is boss's, and --hook-admin names chief", file=self.theirs,
                     wanted="chief")

    def test_a_flags_file_is_tried_once_and_the_keyboard_three_times(self):
        self.set_world(refuse=["try"])
        self.assertIsNone(self.ask(file=self.theirs))
        self.assertEqual(self.said.getvalue().count("cannot read the webhooks of acme/widgets either"), 1)
        self.said = io.StringIO()
        self.assertIsNone(self.ask(typed=(SECRET,) * 5))
        self.assertEqual(self.said.getvalue().count("cannot read the webhooks of acme/widgets either"), 3)

    def test_no_token_given_ends_it(self):
        self.refused("GitHub token of an admin of the repository: not given. "
                     "(--hook-admin-token-file)", typed=())

    def test_a_token_whose_account_github_will_not_name_is_refused(self):
        self.set_world(user="")
        self.refused("can't tell whose token that is:", file=self.theirs)

    def test_a_file_put_there_while_ours_is_being_removed_is_never_deleted(self):       # F4
        other, real_rename, real_there = "ghp_ANOTHERcredentialANOTHERcredential01", os.rename, start_keys._there

        def replaced(to):                               # someone swaps the file for theirs
            to.unlink()
            self.assertEqual(start_keys.write(other, to), ("", True))

        def before_it_is_moved(src, dst, **kwargs):
            replaced(self.key)
            return real_rename(src, dst, **kwargs)

        def after_it_is_moved(fd, to, value):
            if to != self.key and not self.key.exists():
                self.assertEqual(start_keys.write(other, self.key), ("", True))
            return real_there(fd, to, value)
        for name, patched, says in (
                ("before it is moved aside", mock.patch.object(start_keys.os, "rename", before_it_is_moved),
                 "no longer holds the token this run saved, so it was left"),
                ("after it is moved aside", mock.patch.object(start_keys, "_there", after_it_is_moved), "")):
            with self.subTest(name):
                self.key.unlink(missing_ok=True)
                self.assertEqual(start_keys.write(SECRET, self.key), ("", True))
                with patched:
                    said = admins.remove(self.key, SECRET)
                self.assertIn(says, said)
                self.assertEqual(self.key.read_text().strip(), other, "theirs is still there")
                self.assertEqual(self.beside(), [self.key.name], "and nothing is left aside")

    def beside(self) -> list:
        return sorted(path.name for path in self.key.parent.iterdir())

    def test_a_file_that_cannot_be_checked_or_deleted_is_named_where_it_really_is(self):  # F7
        real_there, real_unlink, real_link = start_keys._there, os.unlink, os.link

        def unreadable(fd, to, value):
            if to != self.key:                          # the file moved aside
                raise OSError(5, "Input/output error")
            return real_there(fd, to, value)

        def stuck(*_args, **_kwargs):
            raise OSError(16, "Device or resource busy")
        # It could not be checked: it is put back, and the path named is the one that exists.
        self.assertEqual(start_keys.write(SECRET, self.key), ("", True))
        with mock.patch.object(start_keys, "_there", side_effect=unreadable):
            said = admins.remove(self.key, SECRET)
        self.assertEqual(said, f"{self.key} could not be checked or deleted (Input/output error), "
                               "so it was left")
        self.assertEqual((self.beside(), self.key.read_text().strip()), ([self.key.name], SECRET))
        # It was ours and could not be unlinked: it is back, and its other name is given too.
        with mock.patch.object(start_keys.os, "unlink", side_effect=stuck):
            said = admins.remove(self.key, SECRET)
        aside, name = self.beside()
        self.assertEqual(name, self.key.name)
        self.assertEqual(said, f"{self.key} could not be checked or deleted (Device or resource "
                               f"busy), so it was left. Nothing was deleted; it is back at "
                               f"{self.key}, with a second name that could not be removed: "
                               f"{self.key.parent / aside}")
        real_unlink(self.key.parent / aside)
        real_unlink(self.key)
        # It could be neither checked nor put back: it stays aside, and that path is the one named.
        self.assertEqual(start_keys.write(SECRET, self.key), ("", True))
        with mock.patch.object(start_keys, "_there", side_effect=unreadable), \
                mock.patch.object(start_keys.os, "link", side_effect=stuck):
            said = admins.remove(self.key, SECRET)
        (left,) = self.beside()
        self.assertRegex(left, r"^\.boss-pat\.[0-9a-f]{16}\.removing$")
        self.assertEqual(said, f"{self.key} could not be checked or deleted (Input/output error), "
                               f"so it was left. Nothing was deleted; it could not be put back at "
                               f"{self.key}: it is now at {self.key.parent / left}")
        self.assertEqual((self.key.parent / left).read_text().strip(), SECRET)
        self.assertIs(os.link, real_link)

    def test_a_file_that_took_the_unfinished_ones_place_survives_its_cleanup(self):       # F6
        other, real_rename = "ghp_ANOTHERcredentialANOTHERcredential01", os.rename

        def swapped_first(src, dst, **kwargs):          # in the instant before the cleanup
            self.key.unlink()
            self.key.write_text(other + "\n")
            return real_rename(src, dst, **kwargs)
        given = self.ask()
        with mock.patch.object(start_keys.os, "fsync", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(start_keys.os, "rename", swapped_first):
            wrong, wrote = given.save()
        self.assertEqual((wrong, wrote, self.beside()),
                         (f"could not write {self.key}: No space left on device", False, [self.key.name]))
        self.assertEqual((self.beside(), self.key.read_text().strip()), ([self.key.name], other),
                         "theirs is back at its name, and nothing is left aside")

    def test_a_file_put_there_after_the_cleanups_identity_check_survives_it(self):       # F6
        # The race itself: the file is looked at, another takes its name, then the unlink. A
        # cleanup that stats and unlinks the one name deletes theirs (#3500).
        other, real_stat, swaps = "ghp_ANOTHERcredentialANOTHERcredential01", os.stat, []

        def swapped_after(path, *args, **kwargs):
            found = real_stat(path, *args, **kwargs)
            if kwargs.get("dir_fd") is not None and self.key.name in str(path) and not swaps:
                swaps.append(path)
                self.key.unlink(missing_ok=True)
                self.key.write_text(other + "\n")
            return found
        given = self.ask()
        with mock.patch.object(start_keys.os, "fsync", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(start_keys.os, "stat", swapped_after):
            wrong, wrote = given.save()
        self.assertEqual(len(swaps), 1, "the swap ran, once")
        self.assertEqual((wrong, wrote), (f"could not write {self.key}: No space left on device", False))
        self.assertEqual(self.beside(), [self.key.name], "theirs is there, and nothing is left aside")
        self.assertEqual(self.key.read_text(), other + "\n", "with its own contents")

    def test_a_token_file_that_cannot_be_finished_is_not_left_behind(self):              # F5
        for raised, kind in ((OSError(28, "No space left on device"), "an error"),
                             (KeyboardInterrupt(), "Ctrl-C")):
            with self.subTest(kind):
                given = self.ask()
                with mock.patch.object(start_keys.os, "fsync", side_effect=raised):
                    try:
                        got = given.save()
                    except KeyboardInterrupt:
                        got = "interrupted"
                self.assertEqual(got, "interrupted" if kind == "Ctrl-C" else
                                 (f"could not write {self.key}: No space left on device", False))
                self.assertFalse(self.key.exists(), "no half-written token is left")
                self.assertEqual(self.now(), json.loads(self.shown))

    def test_a_write_that_fails_stops_the_part_with_nothing_changed_and_nothing_saved(self):  # F5
        # Through the wizard's own offer: the last yes, then the save fails.
        args = argparse.Namespace(webhook_host=THERE, hook_admin="boss", hook_admin_token="")
        answers, keyboard = iter(["y", "y"]), iter([SECRET])
        with mock.patch.object(hooks, "_yes", side_effect=lambda _question: next(answers) == "y"), \
                mock.patch.object(start_command, "_typed", side_effect=lambda _ask: next(keyboard, "")), \
                mock.patch.object(hooks.hook_checks, "gateway_reachable", return_value=(True, "")), \
                mock.patch.object(start_keys.os, "fsync", side_effect=OSError(28, "No space left on device")), \
                redirect_stdout(self.said):
            code = hooks.offer(args, "acme/widgets", selftest.Redactor(), True)
        said = self.said.getvalue()
        self.assertEqual(code, 2, said)
        self.assertIn(f"could not write {self.key}: No space left on device\nNothing was changed.", said)
        self.assertFalse(self.key.exists())
        self.assertEqual((self.file.read_bytes(), self.writes()), (self.shown, []))

    def test_only_a_file_still_holding_this_runs_token_is_deleted(self):
        self.assertEqual(start_keys.save(SECRET, self.key), "")
        self.assertIn("no longer holds the token this run saved", admins.remove(self.key, "another"))
        self.assertTrue(self.key.exists())
        self.assertEqual(admins.remove(self.key, SECRET), "")
        self.assertFalse(self.key.exists())
        self.assertEqual(admins.remove(self.key, SECRET), "", "already gone is gone")


if __name__ == "__main__":
    unittest.main()
