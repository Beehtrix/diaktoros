"""GitHub tokens Hermes keeps, and ones held while a command runs (#3514).

``Kept`` and the classes after it run on a stand-in for Hermes's side (``_kept_tokens``). The last
one is a real Hermes: a real ``hermes dk token`` in a home of its own, read back the way the
gateway's gates and the worker have to, from an interpreter that cannot import Hermes.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import _kept_tokens  # noqa: E402
from diaktoros import (broker, config, doctor, gh, onboarding, onboarding_record, safe_push, selftest,  # noqa: E402
                       token_store)
from diaktoros.cli import token_command  # noqa: E402
from diaktoros.config import blocks, credentials, loop_checks  # noqa: E402
from diaktoros.doctor import identity_checks  # noqa: E402
from diaktoros.state import backup  # noqa: E402

REV, FIX, OTHER = "ghp_rev000000000000000000", "ghp_fix000000000000000000", "ghp_other0000000000000000"
LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "reader",
        "tokens": {"reader": "/nowhere/reader.pat", "Rev-Bot": "hermes", "fix-bot": "hermes"},
        "seats": {"reviewer": {"login": "rev-bot"}, "fixer": {"login": "fix-bot"}}}


class Case(unittest.TestCase):
    def setUp(self):
        self.hermes = _kept_tokens.install(self, {"rev-bot": REV, "fix-bot": FIX})


class Kept(Case):
    def test_a_loop_that_says_hermes_gets_the_token_and_names_no_file(self):
        self.assertEqual((gh.token(LOOP, "rev-bot"), gh.token(LOOP, "FIX-BOT")), (REV, FIX))
        self.assertIsNone(gh.token_path(LOOP, "rev-bot"))
        self.assertIsNone(gh.credential_path(LOOP, "rev-bot"))
        self.assertEqual(gh.token_path(LOOP), pathlib.Path("/nowhere/reader.pat"))

    def test_each_login_is_its_own_credential_and_an_unmapped_one_is_none(self):
        keys = [token_store.credential_key(LOOP, login) for login in ("reader", "rev-bot", "fix-bot")]
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(token_store.credential_key(LOOP, "REV-BOT"), keys[1])
        self.assertIsNone(token_store.credential_key(LOOP, "nobody"))

    def test_a_token_that_is_not_there_is_an_error_that_says_what_to_run(self):
        self.hermes.secret = json.dumps({"fix-bot": FIX})
        with self.assertRaisesRegex(gh.GitHubError, "Hermes keeps no token for rev-bot: `hermes dk "
                                                    "token --save rev-bot`"):
            gh.token(LOOP, "rev-bot")

    def test_hermes_is_asked_once_and_again_after_github_refuses_a_token_or_a_while(self):
        reads = []
        with mock.patch.object(token_store, "_here", side_effect=lambda: reads.append(1) or self.hermes.secret):
            for _ in range(3):
                gh.token(LOOP, "rev-bot")
            self.assertEqual(len(reads), 1)
            self.hermes.secret = json.dumps({"rev-bot": OTHER})
            self.assertEqual(gh.token(LOOP, "rev-bot"), REV)
            gh.refusal(LOOP, "rev-bot", REV, 403)
            self.assertEqual(gh.token(LOOP, "rev-bot"), REV)
            gh.refusal(LOOP, "rev-bot", REV, 401)
            self.assertEqual((gh.token(LOOP, "rev-bot"), len(reads)), (OTHER, 2))
            with mock.patch.object(token_store.time, "monotonic", return_value=token_store._read[0] + 301):
                gh.token(LOOP, "rev-bot")
            self.assertEqual(len(reads), 3)

    def test_a_secret_that_is_not_this_plugins_json_is_never_shown_or_written_over(self):
        for text in ("ghp_pasted_by_hand", "[1]", '"x"'):
            self.hermes.secret = text
            token_store.drop()
            with self.assertRaises(token_store.StoreError) as caught:
                token_store.has("rev-bot")
            self.assertIn("is not the JSON object this plugin saves there", str(caught.exception))
            self.assertNotIn("ghp_", str(caught.exception))
            self.assertEqual(token_store.save("rev-bot", REV)[1], False)
            self.assertEqual(self.hermes.secret, text)


class Saving(Case):
    def test_a_save_keeps_the_others_and_says_whether_it_added_one(self):
        self.assertEqual(token_store.save("New-Bot", OTHER), ("", True))
        self.assertEqual(self.hermes.tokens, {"rev-bot": REV, "fix-bot": FIX, "new-bot": OTHER})
        self.assertEqual(token_store.save("new-bot", OTHER), ("", False))    # there: not this call's
        self.assertEqual(gh.token({"tokens": {"new-bot": "hermes"}}, "new-bot"), OTHER)

    def test_another_token_is_replaced_only_when_asked(self):
        said, added = token_store.save("rev-bot", OTHER)
        self.assertIn("Hermes already keeps another token for rev-bot", said)
        self.assertEqual((added, self.hermes.tokens["rev-bot"]), (False, REV))
        self.assertEqual(token_store.problem("rev-bot", OTHER), said)
        self.assertEqual(token_store.problem("rev-bot", REV), "")
        self.assertEqual(token_store.save("rev-bot", OTHER, replace=True), ("", True))
        self.assertEqual(self.hermes.tokens["rev-bot"], OTHER)

    def test_a_save_that_reads_back_as_something_else_is_not_called_kept(self):
        """The name set in Hermes's own environment, or by an administrator, wins over ``.env``."""
        with mock.patch.object(token_store, "_here", return_value="{}"):
            said, added = token_store.save("rev-bot", OTHER)
        self.assertIn("Hermes did not keep rev-bot's token: something else sets", said)
        self.assertIn("all the same: once nothing else sets that name", said)
        self.assertFalse(added)

    def test_a_refusal_is_said_without_the_token(self):
        self.hermes.refuses = f"cannot set it to {OTHER} or {REV}: managed"
        said, added = token_store.save("new-bot", OTHER)
        self.assertEqual(added, False)
        self.assertIn("Hermes did not save it (ValueError: cannot set it to", said)
        self.assertNotIn("ghp_", said)

    def test_a_save_that_lands_and_then_fails_is_undone(self):        # review of #3520, F3
        before = self.hermes.tokens
        self.hermes.breaks = 1
        said, added = token_store.save("new-bot", OTHER)
        self.assertEqual((added, self.hermes.tokens), (False, before))
        self.assertIn("Hermes did not save it (OSError", said)
        self.assertNotIn("all the same", said)
        self.hermes.breaks = 1                              # a replaced one is the old one again
        self.assertFalse(token_store.save("rev-bot", OTHER, replace=True)[1])
        self.assertEqual(self.hermes.tokens, before)

    def test_a_save_that_cannot_be_read_back_is_undone_and_said_when_that_cannot_be_told(self):
        before, down = self.hermes.tokens, token_store.StoreError("it is down")
        for answers, unsure in ((("", down), False), (("", down, down), False),
                                (("", down, down, down), True)):
            left = list(answers)

            def here(left=left):
                answer = left.pop(0) if left else ""
                if answer:
                    raise answer
                return self.hermes.secret
            with self.subTest(answers), mock.patch.object(token_store, "_here", here):
                said, added = token_store.save("new-bot", OTHER)
            self.assertFalse(added)
            self.assertIn("it is down", said)
            self.assertEqual(self.hermes.tokens, before)
            self.assertEqual("`hermes dk token --remove new-bot` deletes it" in said, unsure, said)

    def test_a_removal_that_fails_says_what_is_there_now_and_not_what_was(self):
        self.hermes.breaks = 1                              # deleted, and then it failed
        self.assertEqual(token_store.remove("rev-bot"), "")
        self.assertEqual(self.hermes.tokens, {"fix-bot": FIX})
        self.hermes.refuses = "managed"
        self.assertIn("fix-bot's token is still kept by Hermes", token_store.remove("fix-bot"))
        with mock.patch.object(token_store, "_here", side_effect=token_store.StoreError("it is down")):
            self.assertIn("fix-bot's token may still be kept by Hermes (it is down)",
                          token_store.remove("fix-bot"))

    def test_a_hermes_without_the_call_is_named_as_that(self):
        with mock.patch.object(token_store, "_context", return_value=None):
            self.assertIn("update it (`hermes update`)", token_store.save("new-bot", OTHER)[0])

    def test_a_removal_leaves_the_others_and_the_last_one_leaves_nothing(self):
        self.assertIn("another token for rev-bot by now", token_store.remove("rev-bot", OTHER))
        self.assertEqual(token_store.remove("REV-bot", REV), "")
        self.assertEqual(self.hermes.tokens, {"fix-bot": FIX})
        self.assertEqual(token_store.remove("rev-bot"), "")                  # gone is gone
        self.assertEqual((token_store.remove("fix-bot"), self.hermes.secret), ("", ""))
        self.hermes.secret, self.hermes.refuses = json.dumps({"fix-bot": FIX}), "managed"
        self.assertIn("`hermes dk token --remove fix-bot`", token_store.remove("fix-bot"))


class Held(Case):
    def test_a_held_token_works_as_a_token_file_would_and_is_known_to_the_redactor(self):
        held = token_store.hold(f" {OTHER}\n")
        loop = {"read_token": "try", "tokens": {"try": str(held)}}
        self.assertEqual((gh.token(loop), gh.token_path(loop)), (OTHER, None))
        self.assertFalse(held.exists())
        redact = selftest.Redactor()
        redact.add_file(held)
        self.assertEqual(redact(f"it was {OTHER}"), "it was [REDACTED]")
        self.assertIsNone(token_store.held("held:99"))

    def test_a_loop_file_cannot_name_a_held_token(self):
        held = str(token_store.hold(OTHER))
        with self.assertRaisesRegex(config.ConfigError, "tokens.x: "):
            loop_checks._check_tokens({"tokens": {"x": held}, "read_token": "x"}, "widgets")


class Checks(Case):
    def test_the_loop_file_takes_the_word_for_a_token_and_never_for_an_app_key(self):
        loop = {"tokens": {"x": "hermes"}, "read_token": "x"}
        loop_checks._check_tokens(loop, "widgets")
        self.assertEqual(loop["tokens"], {"x": "hermes"})
        with self.assertRaises(config.ConfigError):
            blocks.check_apps({"x[bot]": {"app_id": 1, "key_file": "hermes"}}, {}, "widgets")
        with self.assertRaises(config.ConfigError):
            credentials.check_token_file("hermes", "--app x[bot] key")

    def test_a_mapping_to_a_token_hermes_does_not_keep_is_refused_where_it_is_made(self):
        credentials.check_token("hermes", "--token rev-bot", login="rev-bot")
        with self.assertRaisesRegex(config.ConfigError, "--token nobody: Hermes keeps no token for nobody"):
            credentials.check_token("hermes", "--token nobody", login="nobody")
        credentials.verify_credentials({**LOOP, "read_token": "", "tokens": {
            "rev-bot": "hermes", "fix-bot": "hermes"}}, {"reviewer", "fixer"})
        with self.assertRaisesRegex(config.ConfigError, "widgets: Hermes keeps no token for gone"):
            credentials.verify_credentials({**LOOP, "tokens": {"gone": "hermes"}})

    def test_the_broker_and_an_adjudicator_take_two_kept_tokens_as_two_credentials(self):
        principals = {"rev-bot": 1, "fix-bot": 2}
        with mock.patch.object(gh, "principal", side_effect=lambda _loop, login, _fetch=None: {
                "login": login, "id": principals[login]}):
            broker._verify_identities(LOOP, ("rev-bot", "fix-bot"), "the two")
        self.assertEqual(credentials.reader_problem({**LOOP, "read_token": "rev-bot", "seats": {
            "fixer": {"login": "fix-bot"}}}), "")

    def test_doctor_says_where_each_is_and_what_to_run_when_it_is_not_there(self):
        loop = {**LOOP, "tokens": {**LOOP["tokens"], "gone": "hermes"}}
        found = {check.name: check for check in identity_checks.check_tokens(loop)}
        self.assertEqual((found["token:fix-bot"].status, found["token:gone"].status),
                         (doctor.VERIFIED, doctor.ABSENT))
        self.assertIn("kept by Hermes", found["token:fix-bot"].detail)
        self.assertIn("`hermes dk token --save gone`", found["token:gone"].fix)
        self.assertNotIn(REV, repr(found))

    def test_a_replaced_token_makes_what_onboarding_proved_with_the_old_one_stale(self):
        loop = {"tokens": {"rev-bot": "hermes"}}
        before = onboarding._credential_hashes(loop)
        token_store.save("rev-bot", OTHER, replace=True)
        self.assertNotEqual(onboarding._credential_hashes(loop), before)
        token_store.remove("rev-bot")
        with self.assertRaises(onboarding.CredentialUnreadable):
            onboarding._credential_hashes(loop)

    def test_the_onboarding_record_blanks_out_the_tokens_hermes_keeps(self):
        self.assertEqual(sorted(onboarding_record._secrets(LOOP, {})), sorted([REV, FIX]))

    def test_a_restore_names_a_login_whose_token_this_host_does_not_keep(self):
        self.assertEqual(backup.missing_tokens({"tokens": {"one": {"rev-bot": "hermes", "gone": "hermes"}}}),
                         ["one: Hermes keeps no token for gone: `hermes dk token --save gone`"])

    @unittest.skipUnless(pathlib.Path("/usr/bin/git").exists(), "git is not installed here")
    def test_the_fixers_push_reads_it_from_a_private_file_gone_when_it_ends(self):
        with tempfile.TemporaryDirectory() as folder, safe_push._isolated(
                LOOP, "fix-bot", {"name": "fix-bot", "email": "e"}, f"{folder}/remote.git") as (git, _url):
            file = pathlib.Path(git.env["DIAKTOROS_TOKEN_FILE"])
            self.assertEqual((file.parent, file.read_text(), stat.S_IMODE(file.stat().st_mode)),
                             (git.root, FIX, 0o600))
        self.assertFalse(file.exists())


class Command(Case):
    def token(self, **flags) -> tuple[int, str]:
        out = io.StringIO()
        args = argparse.Namespace(**{"save": "", "remove": "", "from_file": "", **flags})
        with contextlib.redirect_stdout(out), \
                mock.patch.object(config, "all_loops", return_value=[LOOP]), \
                mock.patch.object(gh, "fetch", side_effect=self.whose):
            code = token_command.cmd_token(args)
        return code, out.getvalue()

    def whose(self, loop, path, login=None):
        self.assertEqual(path, "/user")
        name = {REV: "Rev-Bot", OTHER: "new-bot"}.get(gh.token(loop, login))
        return ({"login": name}, "") if name else (None, "HTTP 401 Bad credentials")

    def test_the_list_names_logins_and_loops_and_no_token(self):
        self.hermes.secret = json.dumps({**self.hermes.tokens, "new-bot": OTHER})
        self.assertEqual(self.token(), (0, "fix-bot: used by widgets\nnew-bot: used by no loop\n"
                                           "rev-bot: used by widgets\n"))

    def test_a_token_is_saved_only_as_the_account_github_says_it_is(self):
        file = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "pat"
        file.write_text(OTHER + "\n")
        code, out = self.token(save="new-bot", from_file=str(file))
        self.assertEqual((code, self.hermes.tokens["new-bot"]), (0, OTHER), out)
        self.assertIn("No loop uses it yet: give new-bot=hermes where", out)
        self.assertEqual(file.read_text(), OTHER + "\n")
        for login, held, why in (("fix-bot", OTHER, "that token is new-bot's, not fix-bot's"),
                                 ("fix-bot", "ghp_unknown", "GitHub did not say whose token")):
            file.write_text(held)
            code, out = self.token(save=login, from_file=str(file))
            self.assertEqual((code, self.hermes.tokens[login]), (2, FIX), out)
            self.assertIn(why, out)
            self.assertNotIn(held, out)

    def test_a_typed_one_replaces_what_is_kept(self):
        self.hermes.secret = json.dumps({"rev-bot": "ghp_the_old_one"})
        with mock.patch("diaktoros.cli.start_command._typed", return_value=REV):
            code, out = self.token(save="rev-bot")
        self.assertEqual((code, self.hermes.tokens), (0, {"rev-bot": REV}), out)
        self.assertIn("Used by widgets, from the next turn on.", out)
        with mock.patch("diaktoros.cli.start_command._typed", return_value=""):
            self.assertEqual(self.token(save="rev-bot"), (2, "no token given; nothing changed\n"))

    def test_one_a_loop_uses_is_not_removed(self):
        code, out = self.token(remove="rev-bot")
        self.assertEqual((code, self.hermes.tokens["rev-bot"]), (2, REV), out)
        self.assertIn("widgets would lose rev-bot's token", out)
        self.hermes.secret = json.dumps({"new-bot": OTHER})
        code, out = self.token(remove="new-bot")
        self.assertEqual((code, self.hermes.secret), (0, ""), out)
        self.assertIn("until it is revoked there", out)
        self.assertEqual(self.token(remove="new-bot"),
                         (0, "Hermes keeps no token for new-bot; nothing changed\n"))


class Asked(unittest.TestCase):
    """Where Hermes cannot be imported, its own interpreter is asked, in a process of its own."""

    def ask(self, script: str):
        with tempfile.TemporaryDirectory() as folder:
            python = pathlib.Path(folder) / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text(f"#!/bin/sh\n{script}\n")
            python.chmod(0o755)
            with mock.patch.object(config, "host_path", return_value=pathlib.Path(folder) / "none"), \
                    mock.patch("diaktoros.seat_model.hermes_interpreter", return_value=(str(python), folder)):
                return token_store._asked()

    def test_its_answer_is_the_secret_and_a_failure_is_said_without_one(self):
        self.assertEqual(self.ask("""printf '{"rev-bot": "x"}'; echo noise >&2"""), '{"rev-bot": "x"}')
        with self.assertRaises(token_store.StoreError) as caught:
            self.ask(f"echo 'boom {REV}' >&2; exit 3")
        self.assertIn("exit 3: boom [REDACTED]", str(caught.exception))

    def test_with_no_hermes_to_ask_it_says_so(self):
        with mock.patch.object(config, "host_path", return_value=pathlib.Path("/nowhere/none")), \
                mock.patch.dict(sys.modules, {"hermes_cli": None}), \
                self.assertRaisesRegex(token_store.StoreError, "cannot find Hermes to ask"):
            token_store._asked()


@_home_guard.needs_real_hermes(reason="no Hermes checkout")
class RealHermes(unittest.TestCase):
    def setUp(self):
        self.source = pathlib.Path(_home_guard.HERMES_AGENT_SOURCE)
        self.home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "hermes"
        plugin = self.home / "plugins" / "diaktoros"
        plugin.mkdir(parents=True)
        for name in ("diaktoros", "scripts", "skill"):
            shutil.copytree(ROOT / name, plugin / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("plugin.yaml", "__init__.py"):
            shutil.copy(ROOT / name, plugin / name)
        (self.home / "config.yaml").write_text("plugins:\n  enabled: [diaktoros]\n")
        self.stub = self.home / "gh-stub"            # GitHub: whose the token is, by the login asked as
        self.stub.write_text("#!/bin/sh\nprintf '{\"login\": \"%s\", \"id\": 7}' \"$GH_LOGIN\"\n")
        self.stub.chmod(0o755)
        self.python = self.source / "venv" / "bin" / "python"

    def env(self, **more) -> dict:
        return {"HOME": str(self.home), "HERMES_HOME": str(self.home), "PATH": "/usr/bin:/bin",
                "PYTHONDONTWRITEBYTECODE": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1", **more}

    def dk(self, *argv) -> str:
        done = subprocess.run([str(self.source / "venv" / "bin" / "hermes"), "dk", *argv],
                              env=self.env(DIAKTOROS_GH_STUB=str(self.stub)), cwd=self.home, text=True,
                              capture_output=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def save(self, login: str, token: str) -> None:
        file = self.home / "given"
        file.write_text(token)
        self.assertIn(f"Hermes now keeps that token for {login}.",
                      self.dk("token", "--save", login, "--from-file", str(file)))
        file.unlink()

    def test_saved_by_the_command_read_by_the_host_and_out_of_agents_terminals(self):
        self.save("rev-bot", REV)
        self.save("fix-bot", FIX)
        self.assertIn("fix-bot: used by no loop\nrev-bot: used by no loop", self.dk("token"))
        kept = self.home / ".env"
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o600)
        self.assertIn(token_store.SECRET, kept.read_text())
        # As a gate or a worker reads it: this interpreter cannot import Hermes.
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}), \
                mock.patch.object(token_store, "_read", None), \
                mock.patch("diaktoros.seat_model.hermes_interpreter",
                           return_value=(str(self.python), str(self.source))):
            self.assertEqual(json.loads(token_store._asked()), {"rev-bot": REV, "fix-bot": FIX})
        # And an ordinary agent's terminal: a declared secret is left out, any other name is not.
        with kept.open("a") as file:
            file.write("SOME_OTHER_NAME=seen\n")
        shown = subprocess.run([str(self.python), "-c", (
            "import sys, pathlib, os\n"
            f"sys.path.insert(0, {str(self.source)!r})\n"
            "from hermes_cli.env_loader import load_hermes_dotenv\n"
            "load_hermes_dotenv(hermes_home=pathlib.Path(os.environ['HERMES_HOME']))\n"
            "from terminal_backends.local import build_subprocess_env\n"
            f"names = ({token_store.SECRET!r}, 'SOME_OTHER_NAME')\n"
            "env = build_subprocess_env()\n"
            "print([n in os.environ for n in names], [n in env for n in names])\n")],
            env=self.env(), cwd=self.home, text=True, capture_output=True, timeout=120, check=False)
        self.assertEqual(shown.stdout.splitlines()[-1:], ["[True, True] [False, True]"], shown.stderr[-800:])
        self.dk("token", "--remove", "rev-bot")
        self.dk("token", "--remove", "fix-bot")
        self.assertNotIn(token_store.SECRET, kept.read_text())


if __name__ == "__main__":
    unittest.main()
