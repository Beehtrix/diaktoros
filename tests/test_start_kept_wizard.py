"""What Hermes cannot keep stops the wizard before it asks (#2965, #3514).

``test_token_store`` proves what is refused; this, on the wizard's fixture, that a refusal comes
before the last question, with nothing installed, saved or changed.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_review as review  # noqa: E402
from diaktoros import token_store  # noqa: E402

TOKEN, REV, TO_TRY, INSTALL = review.TOKEN, review.REV, review.TO_TRY, review.INSTALL
NOTHING = "Nothing is installed and no token was saved."


class AtTheWizard(review.Review):
    def stopped(self, why: str):
        """Refused before the last question: nothing asked, nothing installed, nothing saved."""
        before = self.kept.secret
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (2, []), out)
        self.assertIn(why, out)
        self.assertIn(NOTHING, out)
        self.assertNotIn(INSTALL, self.asked())
        self.assertEqual(self.left, ["y"])
        self.assertEqual(self.kept.secret, before)

    def test_another_token_kept_for_that_account_stops_it_and_is_left(self):
        self.assertEqual(token_store.save("vex-bot", "someone elses"), ("", True))
        self.stopped("Hermes already keeps another token for vex-bot. To replace it: "
                     "`hermes dk token --save vex-bot`")

    def test_a_hermes_that_cannot_be_asked_stops_it(self):
        with mock.patch.object(token_store, "_here", side_effect=token_store.StoreError("it is down")):
            self.stopped("it is down")

    def test_what_is_kept_is_not_the_json_this_plugin_saves(self):
        self.kept.secret = "ghp_typed_into_the_form_by_hand"
        self.stopped("DIAKTOROS_GITHUB_TOKENS is not the JSON object this plugin saves there")

    def test_the_same_token_already_kept_is_used(self):
        token_store.save("mona", TOKEN)
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (0, self.verbs()), out)
        self.assertEqual(self.saved(), {"mona": TOKEN, "vex-bot": REV})

    def test_a_save_hermes_refuses_after_the_yes_installs_nothing(self):
        self.kept.refuses = f"managed by your administrator, not {TOKEN}"
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups, self.saved()), (2, [], {}), out)
        self.assertIn("Hermes did not save it (ValueError: managed by your administrator", out)
        self.assertNotIn(TOKEN, out)

    def second_save_fails(self, meanwhile=lambda: None):
        """The reader's token is saved and the reviewer's is refused."""
        save = self.kept.set_declared_secret

        def once(name, value):
            if "vex-bot" in value:
                meanwhile()
                raise ValueError("the disk is full")
            save(name, value)
        with mock.patch.object(self.kept, "set_declared_secret", side_effect=once):
            code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (2, []), out)
        self.assertIn("the disk is full", out)
        return out

    def test_a_second_save_that_fails_takes_the_first_one_back(self):           # #3523
        self.assertIn("Nothing is installed.\nThe token saved for mona was deleted again.\n",
                      self.second_save_fails())
        self.assertEqual(self.saved(), {})

    def test_a_second_save_that_lands_and_then_fails_leaves_neither(self):      # review of #3520, F3
        save = self.kept.set_declared_secret

        def once(name, value):
            self.kept.breaks = int("vex-bot" in value)
            save(name, value)
        with mock.patch.object(self.kept, "set_declared_secret", side_effect=once):
            code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups, self.saved()), (2, [], {}), out)
        self.assertIn("The token saved for mona was deleted again.", out)

    def test_a_first_token_that_was_there_before_is_not_taken_back(self):
        token_store.save("mona", TOKEN)
        self.assertNotIn("deleted again", self.second_save_fails())
        self.assertEqual(self.saved(), {"mona": TOKEN})

    def test_a_first_token_that_cannot_be_taken_back_is_named(self):
        def refuse():
            self.enterContext(mock.patch.object(token_store, "remove", return_value=(
                "mona's token is still kept by Hermes: `hermes dk token --remove mona`")))
        out = self.second_save_fails(refuse)
        self.assertIn("Nothing is installed.\nmona's token is still kept by Hermes: `hermes dk token "
                      "--remove mona`.\n", out)
        self.assertEqual(self.saved(), {"mona": TOKEN})


for _name in dir(review.Review):                           # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(AtTheWizard, _name, None)

if __name__ == "__main__":
    unittest.main()
