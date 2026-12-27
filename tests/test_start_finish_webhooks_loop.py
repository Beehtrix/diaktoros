"""The wizard's webhooks part against a real loop file and a GitHub that keeps webhooks (#3378).

The real ``set``, ``apply --hooks`` and ``arm`` run; GitHub is tests/_hook_world.py, which
keeps the repository's webhooks and their deliveries. These prove what is on the repository
and in the loop after the part works and after each way it fails. What it says and asks is
tests/test_start_finish_webhooks.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextvars
import io
import json
import os
import pathlib
import re
import shlex
import signal
import sys
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_gate_shims as tgs  # noqa: E402
from diaktoros import config, desktop_finish, gh, hook_ping, wizard_finish  # noqa: E402
from diaktoros.cli import as_seen, hook_rollback, hooks_made  # noqa: E402
from diaktoros.cli import common as cli_common, setup_command, shield  # noqa: E402
from diaktoros.cli import start_declined, start_finish  # noqa: E402
from diaktoros.cli import start_finish_webhooks as hooks  # noqa: E402
from diaktoros.cli import start_finish_webhooks_undo as undo  # noqa: E402

THERE = "https://hooks.example.test"
UNDONE = ("It was undone: the webhooks this part created are deleted and the loop on "
          "acme/widgets hears from the watchdog's sweep again, as before.")
MISSED = ("A pull request opened since this part began was not announced to the loop, and is not "
          "picked up by itself: `hermes dk explain --loop widgets --pr N` says whether the loop has "
          "seen it, and `hermes dk review --loop widgets --pr N` asks for its review.")


def world(**change) -> dict:
    return {"hooks": [], "deliveries": {}, "ping": 200, "refuse": [], "fail": [], "calls": [],
            **change}


class World(tgs.Base):
    """A real loop on the sweep, armed, and a GitHub that keeps the repository's webhooks. No
    test of its own: ``Loop`` and tests/test_start_finish_webhooks_token.py build on it."""

    def setUp(self):
        super().setUp()
        self.github = self.tmp / "hook-world.json"
        self.set_world()
        self.enterContext(mock.patch.dict(os.environ, {
            "HOOK_WORLD": str(self.github),
            "DIAKTOROS_GH_STUB": str(pathlib.Path(__file__).with_name("_hook_world.py"))}))
        self.enterContext(mock.patch.object(hook_ping, "PING_WAIT", 0.0))
        self.install("acme/widgets")
        for argv in (["set", "--loop", "widgets", "--ingress", "sweep"], ["arm", "--loop", "widgets"]):
            rc, out = self.run_cli(argv)
            self.assertEqual(rc, 0, out)
        self.file = config.config_dir() / "widgets.json"
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        self.reader = self.loop["read_token"]
        self.after = {**self.loop, "host": THERE, "ingress": "repo-hooks"}

    def set_world(self, **change):
        now = json.loads(self.github.read_text()) if self.github.exists() else world()
        self.github.write_text(json.dumps({**now, **change}))

    def on_github(self, key="hooks"):
        return json.loads(self.github.read_text())[key]

    def writes(self) -> list:
        return [call[0] for call in self.on_github("calls") if call[0] != "GET"]

    def move(self, then=lambda: None) -> tuple:
        self.assertEqual(hooks._ready(self.loop, self.after, self.reader), ("", False))
        then()                              # what happens while the person reads the last question
        out, code = io.StringIO(), None
        with redirect_stdout(out):
            try:
                code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE,
                                   self.reader, "acme/widgets")
            except KeyboardInterrupt:
                code = "interrupted"
        return code, out.getvalue()

    def verb(self, *argv) -> int:
        return self.run_cli(list(argv))[0]

    def as_it_was(self):
        self.assertEqual(json.loads(self.file.read_bytes()), json.loads(self.shown))
        self.assertIsNotNone(start_finish.unfinished("acme/widgets", "webhooks"))


class Loop(World):
    """Against a real loop file, the real verbs, and a GitHub that keeps the webhooks."""

    def test_it_works_and_the_loop_is_on_webhooks_that_are_live_and_answered(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertIn("Webhooks are in place", out)
        self.assertIn(f"and each webhook's ping was answered. {MISSED} To go back: `hermes dk set "
                      "--loop widgets ", out)
        self.assertNotIn("catches what a webhook misses", out)
        self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
        made = self.on_github()
        self.assertEqual(sorted(hook["config"]["url"] for hook in made),
                         [f"{THERE}/p/coder/webhooks/widgets-fix", f"{THERE}/p/critic/webhooks/widgets-review"])
        self.assertTrue(all(hook["active"] for hook in made))
        self.assertIsNone(start_finish.unfinished("acme/widgets", "webhooks"), "nothing left to offer")
        self.assertEqual([hook["id"] for hook in made], [101, 102])

    def test_a_loop_that_labels_issues_gets_its_issues_webhook_with_the_others(self):
        # docs/commands.md, step 4: the webhooks part creates the one for issues when labels are on.
        rc, out = self.run_cli(["triage", "--loop", "widgets", "--enable", "--triage-profile",
                                "critic", "--author", "owner", "--labels", "bug,docs"])
        self.assertEqual(rc, 0, out)
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        self.after = {**self.loop, "host": THERE, "ingress": "repo-hooks"}
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted((hook["events"], hook["config"]["url"].rsplit("/", 1)[1], hook["active"])
                                for hook in self.on_github()),
                         [(["issues"], "widgets-triage", True), (["pull_request"], "widgets-review", True),
                          (["pull_request_review"], "widgets-fix", True)])

    def test_a_ping_the_gateway_refuses_undoes_everything(self):
        self.set_world(ping=401)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        # However long the move ran: every pull request opened since it began, not "the last
        # few minutes" (#3494 review, F1).
        self.assertTrue(out.endswith(f"as before. Nothing was saved.\n{MISSED}\n"), out)
        self.assertNotIn("last few minutes", out)
        self.assertIn("Webhooks were not set up: `arm` could not make them live, or the gateway "
                      f"refused GitHub's ping.\n{UNDONE}", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()

    def test_a_ping_nobody_saw_arrive_is_a_failure_here_though_arm_only_warns(self):
        self.set_world(ping=None)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("no ping delivery seen", out)                # arm's warning: it exited 0
        self.assertIn("Webhooks were not set up: GitHub's ping of webhook 101, 102 was not "
                      f"answered by the gateway at {THERE}.\n{UNDONE}", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()

    def test_a_hook_that_was_there_before_survives_the_undo(self):
        theirs = {"id": 55, "active": True, "name": "web", "events": ["push"],
                  "config": {"url": "https://ci.example.test/hook", "content_type": "json"}}
        self.set_world(hooks=[theirs], ping=500)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.on_github(), [theirs])
        self.as_it_was()

    def test_it_does_not_start_over_a_hook_for_one_of_the_loops_routes(self):
        for url in (f"{THERE}/p/critic/webhooks/widgets-review",        # this install's
                    "https://old.example.test/webhooks/widgets-fix"):   # another's, same route
            with self.subTest(url):
                self.set_world(hooks=[{"id": 9, "active": False, "config": {"url": url}}], calls=[])
                wrong, askable = hooks._ready(self.loop, self.after, self.reader)
                self.assertFalse(askable, "another account's token would not help")
                self.assertIn("acme/widgets already has webhooks for this loop's routes (9). This "
                              "part creates the webhooks it then answers for, and would delete "
                              "them to undo itself", wrong)
                self.assertIn(f"`hermes dk set --loop widgets --host {THERE} --ingress repo-hooks`, "
                              "then `hermes dk apply --loop widgets --hooks --no-form` and `hermes dk arm "
                              "--loop widgets`", wrong)
                self.assertEqual(self.writes(), [])

    def test_an_account_that_cannot_read_the_webhooks_is_told_what_it_takes(self):
        self.set_world(refuse=[self.reader])
        wrong, askable = hooks._ready(self.loop, self.after, self.reader)
        self.assertRegex(wrong, rf"^{self.reader}, the account the loop reads with, cannot read the "
                                r"webhooks of acme/widgets \(.+\)\. On webhooks the loop checks its own")
        self.assertFalse(askable, "another account's token does not let the loop read them")
        self.assertEqual(self.writes(), [])

    def test_an_account_the_loop_has_no_token_for_is_one_whose_token_is_asked_for(self):
        self.assertEqual(hooks._ready(self.loop, self.after, "stranger"),
                         ("The loop has no token for stranger", True))
        self.assertEqual(self.on_github("calls"), [["GET", "/repos/acme/widgets/hooks", self.reader]],
                         "asked only as the reader, and nothing as the stranger")

    def test_a_hook_github_will_not_delete_is_named_and_the_loop_still_goes_back(self):
        self.set_world(ping=401, fail=["DELETE"])
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertTrue(out.endswith(f"Then check: `hermes dk doctor --loop widgets`.\n{MISSED}\n"), out)
        for number in (101, 102):
            self.assertIn(f"webhook {number} was not deleted (", out)
            self.assertIn(f"`gh api -X DELETE repos/acme/widgets/hooks/{number}`", out)
        self.assertIn("Undoing it did not finish.", out)
        self.assertNotIn("was not set back", out)
        self.as_it_was()

    def test_the_undo_deletes_the_hooks_it_is_given_and_names_any_other_at_this_address(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        left = undo.undo("widgets", self.shown, THERE, [102, 999], self.reader, self.verb)
        self.assertEqual([hook["id"] for hook in self.on_github()], [101])
        self.assertEqual(left, ["webhook 101 posts to this loop's address and is not one this part "
                                "created, so it was left. If it should not be there: `gh api -X "
                                "DELETE repos/acme/widgets/hooks/101`"])
        self.assertNotIn(["DELETE", "/repos/acme/widgets/hooks/999", self.reader],
                         self.on_github("calls"), "one that is already gone is not asked for")
        self.as_it_was()

    def test_a_loop_something_else_changed_meanwhile_is_not_set_back_and_its_hooks_still_go(self):
        for argv in (["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"],
                     ["apply", "--loop", "widgets", "--hooks"], ["set", "--loop", "widgets", "--cap", "7"]):
            rc, out = self.run_cli(argv)
            self.assertEqual(rc, 0, out)
        ran = []
        left = undo.undo("widgets", self.shown, THERE, [101, 102], self.reader,
                         lambda *a: ran.append(a))
        self.assertEqual((ran, self.on_github()), ([], []))
        self.assertEqual(len(left), 1)
        self.assertIn("the loop is no longer as this part left it, so it was not set back onto the "
                      "sweep. Look first (`hermes dk status --loop widgets`), then: `hermes dk set "
                      "--loop widgets --host https://gateway.example --ingress sweep`", left[0])
        self.assertEqual(json.loads(self.file.read_bytes())["cap"], 7)

    def test_where_the_loop_is_against_the_one_shown(self):
        self.assertEqual(undo.state("widgets", self.shown, THERE), "as it was")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
        self.assertEqual(undo.state("widgets", self.shown, "https://else.example.test"), "other")
        self.file.write_text("{not json")
        self.assertEqual(undo.state("widgets", self.shown, THERE), "unknown")

    def test_webhooks_that_are_not_the_created_ones_are_not_proof(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        fresh = {101: set(), 102: set()}
        self.assertEqual(hooks._proven("widgets", self.reader, fresh), "")
        self.assertEqual(hooks._proven("widgets", self.reader, {101: set(), 103: set()}),
                         "the loop's webhooks on the repository are not the ones this part "
                         "created (101, 102, not 101, 103)")
        self.set_world(hooks=self.on_github()[:1])
        self.assertIn("are not the ones this part created (101, not 101, 102)",
                      hooks._proven("widgets", self.reader, fresh))

    def test_the_desktop_page_shows_the_part_as_the_terminal_stands_on_it(self):
        # The page's answer for this real loop, no fixture between it and the terminal's rules.
        def stands() -> tuple:
            where = desktop_finish.where(config.load_id("widgets"))
            return where["finish_webhooks"], where["finish_webhooks_command"]
        start = "hermes dk start --repo=acme/widgets"
        self.assertTrue(wizard_finish.lacks(self.loop, "webhooks"))
        self.assertNotIn("webhooks", desktop_finish.where(self.loop)["finish_lacks"], "no boxes")
        self.assertEqual(stands(), ("offer", start))
        start_declined.said_no(self.loop, "webhooks")
        self.assertEqual(stands(), ("declined", start + " --webhook-host https://YOUR-GATEWAY"))
        start_declined.asked(self.loop, "webhooks")
        self.assertEqual(self.run_cli(["arm", "--loop", "widgets", "--pause"])[0], 0)
        self.assertEqual(stands(), ("", ""), "a paused loop is not offered it, here or there")
        self.assertEqual(self.run_cli(["arm", "--loop", "widgets"])[0], 0)
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertEqual(stands(), ("", ""), "on webhooks: nothing left to offer")


class Form(World):
    """With a settings form that says something else than the loop does (#3508 review F1)."""

    def moved(self, **form) -> tuple:
        """``move`` with the plugin's settings form as the person filled it in."""
        with mock.patch.dict(cli_common._SETTINGS, form, clear=True):
            return self.move()

    def test_the_settings_form_moves_neither_the_webhooks_nor_the_loop(self):
        # #3508: `apply --hooks` pushed the form too. Its address got the webhooks, "in place" was
        # said of the one that was asked for, and its other settings went onto the loop unasked.
        code, out = self.moved(host="https://form.example.test", cap=7)
        self.assertEqual(code, 0, out)
        self.assertEqual({hook["config"]["url"].split("/p/")[0] for hook in self.on_github()}, {THERE})
        now, was = json.loads(self.file.read_bytes()), json.loads(self.shown)
        self.assertEqual({**now, "host": was["host"], "ingress": was["ingress"]}, was)
        self.assertEqual((now["host"], now["ingress"]), (THERE, "repo-hooks"))

    def test_the_settings_form_is_left_out_of_the_undo_too(self):
        self.set_world(ping=500)
        code, out = self.moved(host="https://form.example.test", cap=7)
        self.assertEqual(code, 1, out)
        self.assertIn(UNDONE, out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()

    def test_the_fix_for_an_unreachable_address_moves_the_hooks_whatever_the_form_says(self):
        # #3508 review F1: the commands as printed, with the form still naming the old address.
        self.assertEqual(self.move()[0], 0)
        moved = "https://moved.example.test"
        said = hook_ping.fix_line(self.loop, 502).replace("https://YOUR-GATEWAY", moved)
        steps = [shlex.split(step)[2:] for step in re.findall(r"`([^`]+)`", said)]
        self.assertEqual([step[0] for step in steps], ["show", "set", "apply", "arm"])
        for step in steps:
            rc, out = self.run_cli(step, settings={"host": THERE, "cap": 7})
            self.assertEqual(rc, 0, out)
        now = json.loads(self.file.read_bytes())
        self.assertEqual((now["host"], now["cap"]), (moved, json.loads(self.shown)["cap"]))
        self.assertEqual({hook["config"]["url"].split("/p/")[0] for hook in self.on_github()}, {moved})
        self.assertTrue(all(hook["active"] for hook in self.on_github()))

    def test_set_host_says_when_the_form_names_another_address(self):
        for form, said in (({"host": "https://form.example.test"}, True), ({"host": THERE + "/"}, False),
                           ({"host": ""}, False), ({}, False)):
            with self.subTest(form):
                self.verb("set", "--loop", "widgets", "--host", "https://gateway.example")
                rc, out = self.run_cli(["set", "--loop", "widgets", "--host", THERE], settings=form)
                self.assertEqual(rc, 0, out)
                self.assertIn("next: `hermes dk apply --loop widgets`", out)
                self.assertEqual("settings form still says" in out, said, out)
                if said:
                    self.assertIn("note: the plugin's settings form still says https://form.example.test, "
                                  "and `apply` puts that back. Change it there too, or add --no-form", out)


class Found(Loop):
    """What a review found (#3487): each fails on the part as first written."""

    def test_a_loop_that_had_no_address_gets_none_back(self):                       # F1
        raw = json.loads(self.file.read_bytes())
        del raw["host"]
        self.file.write_text(json.dumps(raw))
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        self.assertNotIn("host", json.loads(self.shown))
        self.after = {**self.loop, "host": THERE, "ingress": "repo-hooks"}
        self.set_world(ping=None)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn(UNDONE, out)
        self.assertEqual(self.on_github(), [])
        self.assertEqual(self.file.read_bytes(), self.shown, "the very bytes that were shown")
        self.as_it_was()

    def test_a_loop_with_no_address_that_works_names_no_address_to_go_back_to(self):
        raw = json.loads(self.file.read_bytes())
        del raw["host"]
        self.file.write_text(json.dumps(raw))
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertIn("To go back: `hermes dk set --loop widgets --ingress sweep`", out)

    def test_the_address_is_taken_off_only_exactly_the_loop_set_left(self):
        raw = json.loads(self.shown)
        del raw["host"]
        shown = json.dumps(raw).encode()
        self.file.write_text(json.dumps({**raw, "host": THERE, "cap": 7}))
        self.assertFalse(undo._unhost("widgets", shown, {"host": THERE}))
        self.assertEqual(json.loads(self.file.read_bytes())["cap"], 7)
        self.file.write_text(json.dumps({**raw, "host": THERE}))
        self.assertTrue(undo._unhost("widgets", shown, {"host": THERE}))
        self.assertEqual(self.file.read_bytes(), shown)

    def test_ctrl_c_as_the_first_set_returns_puts_the_loop_back(self):             # F2
        real = setup_command._verb

        def verb(*argv):
            code = real(*argv)
            if "--ingress=repo-hooks" in argv:
                self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
                raise KeyboardInterrupt
            return code
        with mock.patch.object(setup_command, "_verb", side_effect=verb):
            code, out = self.move()
        self.assertEqual(code, "interrupted", out)
        self.assertIn("Webhooks were not set up: it was interrupted.\n" + UNDONE, out)
        self.assertEqual(self.writes(), [])
        self.as_it_was()

    def other_installs(self):
        self.theirs = {"id": 55, "active": True, "name": "web", "events": ["pull_request"],
                       "config": {"url": "https://other.example/webhooks/widgets-fix",
                                  "content_type": "json"}}
        self.set_world(hooks=[*self.on_github(), self.theirs], ping=None)

    def test_another_installs_hook_made_while_the_person_answers_is_never_touched(self):   # F3
        code, out = self.move(then=self.other_installs)
        self.assertEqual(code, 1, out)
        self.assertIn("a webhook for one of the loop's routes appeared on the repository "
                      "meanwhile (55), and this part does not start over one", out)
        self.assertEqual((self.on_github(), self.writes()), ([self.theirs], []))
        self.as_it_was()

    def test_one_made_in_the_instant_before_apply_is_refused_by_apply_and_left_alone(self):  # F3
        real, looks = hooks._taken, []

        def taken(*a):                      # it appears right after the part's second look
            found = real(*a)
            if looks:
                self.other_installs()
            looks.append(1)
            return found
        with mock.patch.object(hooks, "_taken", side_effect=taken):
            code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("refused: installed fixer hook 55 points at unexpected URL", out)
        self.assertIn("Webhooks were not set up: `apply --hooks` could not create them.\n"
                      + UNDONE, out)
        self.assertEqual((self.on_github(), self.writes()), ([self.theirs], []))
        self.as_it_was()

    def test_an_old_answered_ping_does_not_prove_a_new_one_nobody_saw(self):               # F4
        real = setup_command._verb

        def verb(*argv):
            code = real(*argv)
            if "--hooks" in argv:           # each new hook has an answered ping; arm's are lost
                self.set_world(ping=None, deliveries={
                    str(hook["id"]): [{"id": 9000 + hook["id"], "event": "ping", "status_code": 200,
                                       "delivered_at": "2026-12-26T00:00:00Z"}]
                    for hook in self.on_github()})
            return code
        with mock.patch.object(setup_command, "_verb", side_effect=verb):
            code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("no ping delivery seen", out)                 # arm: silent, exit 0
        self.assertIn("GitHub's ping of webhook 101, 102 was not answered by the gateway", out)
        self.assertNotIn("Webhooks are in place", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()


class Second(Loop):
    """What the second review found (#3487)."""

    def racing_post(self, outcome):
        """``gh.api`` whose second hook POST never reaches GitHub, while someone else makes a
        hook at that very address. ``outcome``: a status GitHub answered with, ``None`` for no
        answer, or ``KeyboardInterrupt``."""
        real, posts = gh.api, []

        def api(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/hooks"):
                posts.append(body["config"]["url"])
                if len(posts) == 2:
                    self.theirs = {"id": 55, "active": True, "name": "web", "events": body["events"],
                                   "config": {"url": posts[-1], "content_type": "json"}}
                    self.set_world(hooks=[*self.on_github(), self.theirs])
                    if outcome is KeyboardInterrupt:
                        raise KeyboardInterrupt
                    gh._LAST.status, gh._LAST.error = outcome, "POST failed"
                    return None
            return real(loop, path, method, body, login)
        self.lands = lambda: self.set_world(hooks=[*self.on_github(), {     # as unanswered_post
            "id": 77, "active": False, "config": {"url": posts[1]}}])
        return mock.patch.object(gh, "api", api)

    def deleted(self) -> list:
        return [call[1].rsplit("/", 1)[1] for call in self.on_github("calls") if call[0] == "DELETE"]

    def test_a_hook_someone_made_at_this_address_during_a_failed_create_is_left_and_named(self):
        for outcome in (None, 502, 422, KeyboardInterrupt):         # F3
            with self.subTest(outcome):
                self.set_world(hooks=[], calls=[], deliveries={})
                with self.racing_post(outcome):
                    code, out = self.move()
                self.assertEqual(code, "interrupted" if outcome is KeyboardInterrupt else 1, out)
                self.assertEqual(self.on_github(), [self.theirs], "theirs is there, ours is not")
                self.assertEqual(self.deleted(), ["101"], "only the one GitHub confirmed to us")
                self.assertIn("webhook 55 posts to this loop's address and is not one this part "
                              "created, so it was left.", out)
                self.assertNotIn("It was undone", out)
                if outcome != 422:          # unanswered: the create itself says it cannot tell
                    self.assertIn("hook 55 appeared while a hook's creation went unanswered. It "
                                  "may be that hook or someone else's, so it was left: `gh api -X "
                                  "DELETE repos/acme/widgets/hooks/55`", out)
                self.as_it_was()

    def interrupted_as_answered(self, at: int = 2):
        """``gh.api`` with a real Ctrl-C (SIGINT) the moment GitHub has made the ``at``-th
        hook: after the POST succeeded, before its answer is back with the caller."""
        real, posts = gh.api, []

        def api(loop, path, method="GET", body=None, login=None):
            answer = real(loop, path, method, body, login)
            if method == "POST" and path.endswith("/hooks"):
                posts.append(path)
                if len(posts) == at:
                    signal.raise_signal(signal.SIGINT)
            return answer
        return mock.patch.object(gh, "api", api)

    def test_ctrl_c_as_a_hook_is_confirmed_still_deletes_it_by_its_id(self):       # F6
        with self.interrupted_as_answered():
            code, out = self.move()
        self.assertEqual(code, "interrupted", out)
        self.assertEqual((self.on_github(), sorted(self.deleted())), ([], ["101", "102"]))
        self.assertIn("interrupted while creating hooks: the ones already created were removed", out)
        self.assertIn("Webhooks were not set up: it was interrupted.\n" + UNDONE, out)
        self.assertNotIn("is not one this part created", out)
        self.as_it_was()

    def test_ctrl_c_as_a_hook_is_confirmed_under_plain_apply_leaves_none_behind(self):   # F6
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--host", THERE,
                                       "--ingress", "repo-hooks"])[0], 0)
        for at in (1, 2):
            with self.subTest(at):
                self.set_world(hooks=[], calls=[])
                with self.interrupted_as_answered(at), self.assertRaises(KeyboardInterrupt):
                    self.run_cli(["apply", "--loop", "widgets", "--hooks"])
                self.assertEqual(self.on_github(), [])
                self.assertEqual(len(self.deleted()), at)

    def late_ctrl_c(self, where: str):
        """A real Ctrl-C with the shield's grace long gone, once GitHub has answered the second
        hook's POST: as the answer comes back (``"answer"``), or while its ID is being noted
        (``"note"``). Third review, F6: the first fix stopped holding after ten seconds."""
        real, seen = getattr(*{"answer": (shield, "awaited"), "note": (hooks_made, "note")}[where]), []

        def then(*args, **kwargs):
            out = real(*args, **kwargs)
            seen.append(1)
            if len(seen) == 2:
                signal.raise_signal(signal.SIGINT)
            return out
        return (mock.patch.object(shield, "GRACE", 0.0),
                mock.patch.object(*{"answer": (shield, "awaited"), "note": (hooks_made, "note")}[where], then))

    def test_a_late_ctrl_c_after_the_post_has_answered_still_has_the_hooks_id(self):    # F6
        for where in ("answer", "note"):
            with self.subTest(where):
                self.set_world(hooks=[], calls=[], deliveries={})
                grace, signalled = self.late_ctrl_c(where)
                with grace, signalled:
                    code, out = self.move()
                self.assertEqual(code, "interrupted", out)
                self.assertEqual((self.on_github(), sorted(self.deleted())), ([], ["101", "102"]))
                self.assertIn("the ones already created were removed", out)
                self.assertNotIn("went unanswered", out)
                self.assertIn(UNDONE, out)
                self.as_it_was()

    def test_a_late_ctrl_c_under_plain_apply_leaves_no_hook_and_guesses_none(self):     # F6
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--host", THERE,
                                       "--ingress", "repo-hooks"])[0], 0)
        grace, signalled = self.late_ctrl_c("answer")
        with grace, signalled, self.assertRaises(KeyboardInterrupt):
            self.run_cli(["apply", "--loop", "widgets", "--hooks"])
        self.assertEqual((self.on_github(), sorted(self.deleted())), ([], ["101", "102"]))

    def stalled_post(self, release: threading.Event, finished: threading.Event):
        """``gh.api`` whose second hook POST hangs on its way to GitHub until ``release``, with
        a Ctrl-C while it hangs. It reaches GitHub, and makes its hook, only after that."""
        real, posts = gh.api, []

        def api(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/hooks"):
                posts.append(path)
                if len(posts) == 2:
                    signal.raise_signal(signal.SIGINT)
                    release.wait(30)
                    try:
                        return real(loop, path, method, body, login)
                    finally:
                        finished.set()
            return real(loop, path, method, body, login)
        return mock.patch.object(gh, "api", api)

    def given_up(self, run, settle: float, release_after: float | None):
        """``run`` with the second create given up on Ctrl-C (grace zero). The create is let
        through ``release_after`` seconds in, or only once ``run`` is over."""
        release, finished = threading.Event(), threading.Event()
        if release_after is not None:
            threading.Timer(release_after, release.set).start()
        with self.stalled_post(release, finished), mock.patch.object(shield, "GRACE", 0.0), \
                mock.patch.object(hook_rollback, "SETTLE", settle):
            got = run()
            before = self.on_github()               # what the cleanup could see
            release.set()
            self.assertTrue(finished.wait(20))
        return got, before

    UNANSWERED = ("got no answer and GitHub may still make it. The address does not show whose a "
                  "{} is: look at those there (`gh api repos/acme/widgets/hooks`), now and again "
                  "later, and delete only one this run made")

    def test_a_create_that_finishes_after_the_cleanup_looked_is_reported_not_undone(self):   # F7
        (code, out), before = self.given_up(self.move, 0.2, None)
        self.assertEqual(code, "interrupted", out)
        self.assertEqual(before, [], "nothing there when the cleanup looked")
        self.assertEqual(len(self.on_github()), 1, "and then GitHub made it")
        url = self.on_github()[0]["config"]["url"]
        self.assertIn(f"ROLLBACK FAILED: the create of the hook for {url} "
                      + self.UNANSWERED.format("hook"), out)
        self.assertIn(f"Undoing it did not finish. Still to do, in this order:\n   the create of "
                      f"the webhook for {url} " + self.UNANSWERED.format("webhook"), out)
        self.assertNotIn("It was undone", out)
        self.assertNotIn("the ones already created were removed", out)
        self.assertEqual(self.deleted(), ["101"])
        self.as_it_was()

    def test_under_plain_apply_such_a_create_is_reported_too(self):                         # F7
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--host", THERE,
                                       "--ingress", "repo-hooks"])[0], 0)
        said = io.StringIO()

        def apply():
            with redirect_stdout(said), self.assertRaises(KeyboardInterrupt):
                cli_common._install_hooks(config.load_id("widgets"), None)
        self.given_up(apply, 0.2, None)
        self.assertIn("interrupted while creating hooks: ROLLBACK FAILED: the create of the hook "
                      "for ", said.getvalue())
        self.assertIn(self.UNANSWERED.format("hook"), said.getvalue())
        self.assertEqual(len(self.on_github()), 1, "made after the cleanup looked")

    def test_a_given_up_create_that_answers_while_the_cleanup_waits_is_deleted_by_its_id(self):
        (code, out), before = self.given_up(self.move, 15.0, 0.4)
        self.assertEqual(code, "interrupted", out)
        self.assertEqual((before, self.on_github()), ([], []))
        self.assertEqual(sorted(self.deleted()), ["101", "102"])
        self.assertIn("the ones already created were removed", out)
        self.assertIn(UNDONE, out)
        self.assertNotIn("got no answer", out)
        self.as_it_was()

    def unanswered_post(self, status):
        """``gh.api`` whose second hook POST comes back with no usable answer and no Ctrl-C: a
        timeout or a dropped connection (``None``), or a 5xx. Nothing is on the repository
        when the cleanup looks; ``self.lands()`` is GitHub acting on the request afterwards."""
        real, posts = gh.api, []

        def api(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/hooks"):
                posts.append(body)
                if len(posts) == 2:
                    gh._LAST.status, gh._LAST.error = status, "no answer"
                    return None
            return real(loop, path, method, body, login)
        self.lands = lambda: self.set_world(hooks=[*self.on_github(), {
            "id": 77, "active": False, "config": {"url": posts[1]["config"]["url"]}}])
        return mock.patch.object(gh, "api", api)

    def test_a_create_that_timed_out_and_lands_later_was_reported_not_undone(self):         # F8
        for status in (None, 502):
            with self.subTest(status):
                self.set_world(hooks=[], calls=[], deliveries={})
                with self.unanswered_post(status):
                    code, out = self.move()
                self.assertEqual((code, self.on_github()), (1, []), out)
                self.lands()
                url = self.on_github()[0]["config"]["url"]
                self.assertIn(f"ROLLBACK FAILED: the create of the hook for {url} "
                              + self.UNANSWERED.format("hook"), out)
                self.assertIn("Webhooks were not set up: `apply --hooks` could not create them.\n"
                              "Undoing it did not finish. Still to do, in this order:\n   the "
                              f"create of the webhook for {url} " + self.UNANSWERED.format("webhook"),
                              out)
                self.assertNotIn("It was undone", out)
                self.assertNotIn("created hooks removed", out)
                self.assertEqual(self.deleted(), ["101"])
                self.as_it_was()

    def test_under_plain_apply_a_create_that_timed_out_is_reported_too(self):               # F8
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--host", THERE,
                                       "--ingress", "repo-hooks"])[0], 0)
        for status in (None, 502):
            with self.subTest(status):
                self.set_world(hooks=[], calls=[])
                with self.unanswered_post(status):
                    rc, out = self.run_cli(["apply", "--loop", "widgets", "--hooks"])
                self.assertNotEqual(rc, 0, out)
                self.assertIn("ROLLBACK FAILED: the create of the hook for ", out)
                self.assertIn(self.UNANSWERED.format("hook"), out)
                self.assertNotIn("created hooks removed", out)
                self.assertEqual((self.on_github(), self.deleted()), ([], ["101"]))

    # #3490: another hook at the address does not show that the unanswered create is finished.
    THOUGH_55 = ("the create of the {0} for {1} got no answer and GitHub may still make it, unless "
                 "{0} 55 is it. The address does not show whose a {0} is: look at those there (`gh "
                 "api repos/acme/widgets/hooks`), now and again later, and delete only one this "
                 "run made")

    def test_an_unanswered_create_is_reported_though_another_hook_is_at_its_address(self):
        for outcome in (None, 502, KeyboardInterrupt):
            with self.subTest(outcome):
                self.set_world(hooks=[], calls=[], deliveries={})
                with self.racing_post(outcome):
                    code, out = self.move()
                self.assertEqual(code, "interrupted" if outcome is KeyboardInterrupt else 1, out)
                self.assertEqual((self.on_github(), self.deleted()), ([self.theirs], ["101"]))
                self.lands()
                url = self.on_github()[1]["config"]["url"]
                self.assertEqual(url, self.theirs["config"]["url"])
                self.assertIn("ROLLBACK FAILED: " + self.THOUGH_55.format("hook", url), out)
                self.assertIn("Still to do, in this order:\n   "
                              + self.THOUGH_55.format("webhook", url), out)
                self.as_it_was()

    def test_plain_apply_reports_it_too_and_says_which_hook_it_took_for_its_own(self):
        self.assertEqual(self.run_cli(["set", "--loop", "widgets", "--host", THERE,
                                       "--ingress", "repo-hooks"])[0], 0)
        for status in (None, 502):
            with self.subTest(status):
                self.set_world(hooks=[], calls=[])
                with self.racing_post(status):
                    rc, out = self.run_cli(["apply", "--loop", "widgets", "--hooks"])
                self.assertNotEqual(rc, 0, out)
                self.assertEqual((self.on_github(), self.deleted()), ([], ["101", "55"]))
                self.lands()
                self.assertIn("ROLLBACK FAILED: " + self.THOUGH_55.format(
                    "hook", self.on_github()[0]["config"]["url"]), out)
                self.assertIn("hook 55 appeared while a hook's creation went unanswered. It may be "
                              "that hook or someone else's, and was taken to be that hook, to be "
                              "deleted", out)
                self.assertNotIn("created hooks removed", out)

    def test_an_unanswered_create_is_reported_though_the_cleanup_cannot_list_the_hooks(self):
        url = "https://gateway.example/webhooks/widgets-fix"
        for stop in (config.ConfigError("HTTP 502"), shield.Stalled("not finished after 120s")):
            with self.subTest(stop), hooks_made.recording() as made:
                said = hook_rollback.take_back(
                    config.load_id("widgets"), None, [], {url}, [], mock.Mock(side_effect=stop),
                    guess=False)
                self.assertIn(f"the create of the hook for {url} " + self.UNANSWERED.format("hook"),
                              said)
                self.assertEqual((len(said), made.unresolved), (2, [url]), said)

    def test_a_create_github_refused_is_not_an_unanswered_one(self):
        with self.unanswered_post(422):
            code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("created hooks removed", out)
        self.assertIn(UNDONE, out)
        self.assertNotIn("got no answer", out)
        self.as_it_was()

    def test_a_create_github_refused_guesses_nothing_for_any_caller(self):
        for argv in (["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"],):
            self.assertEqual(self.run_cli(argv)[0], 0)
        with self.racing_post(422):                                 # no recording: plain apply
            rc, out = self.run_cli(["apply", "--loop", "widgets", "--hooks"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("created hooks removed", out)
        self.assertEqual((self.on_github(), self.deleted()), ([self.theirs], ["101"]))

    def test_a_change_between_the_undos_look_and_its_set_is_not_overwritten(self):   # F5
        code, out = self.move()
        self.assertEqual(code, 0, out)
        real, reads = as_seen.read, []

        def read(lid):
            found = real(lid)
            reads.append(lid)
            if len(reads) == 1:             # someone else's change, right after the undo looked
                with mock.patch.object(as_seen, "read", real):
                    rc, said = self.run_cli(["set", "--loop", "widgets", "--host",
                                             "https://concurrent.example"])
                self.assertEqual(rc, 0, said)
            return found
        with mock.patch.object(as_seen, "read", read):
            left = undo.undo("widgets", self.shown, THERE, [101, 102], self.reader, self.verb)
        now = json.loads(self.file.read_bytes())
        self.assertEqual((now["host"], now["ingress"]), ("https://concurrent.example", "repo-hooks"))
        self.assertEqual(len(left), 1, left)
        self.assertIn("the loop was not set back onto the sweep", left[0])


class Shield(unittest.TestCase):
    """``shield.deferred`` and ``shield.awaited``: an answer is never lost to a Ctrl-C."""

    def tearDown(self):
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_a_held_ctrl_c_is_delivered_when_the_block_ends_and_not_before(self):
        after = []
        with self.assertRaises(KeyboardInterrupt):
            with shield.deferred() as held:
                signal.raise_signal(signal.SIGINT)
                after.append(held.came)
        self.assertEqual(after, [True], "the block went on")
        with shield.deferred() as held:
            pass                                            # none came: nothing is raised
        self.assertFalse(held.came)
        with self.assertRaises(KeyboardInterrupt), shield.deferred():
            signal.raise_signal(signal.SIGINT)
            raise ValueError("the block failed as well")    # the interrupt is not lost to it

    def test_an_answer_reaches_the_caller_and_what_the_call_raises_is_raised(self):
        held = shield.Held()
        self.assertEqual(shield.awaited(lambda: ("made", 7), held), ("made", 7))
        for exc in (ValueError("refused"), KeyboardInterrupt()):
            with self.subTest(type(exc).__name__), self.assertRaises(type(exc)) as raised:
                shield.awaited(lambda exc=exc: (_ for _ in ()).throw(exc), held)
            self.assertIs(raised.exception, exc)

    def test_the_call_runs_with_the_callers_context(self):
        var = contextvars.ContextVar("webhooks_test", default="unset")
        var.set("the caller's")
        self.assertEqual(shield.awaited(var.get, shield.Held()), "the caller's")

    def test_a_ctrl_c_however_late_waits_for_a_call_that_is_about_to_answer(self):
        with self.assertRaises(KeyboardInterrupt), shield.deferred() as held:
            def call():
                signal.raise_signal(signal.SIGINT)          # it comes while the call is out
                return "answer"
            got = shield.awaited(call, held, grace=30)
        self.assertEqual(got, "answer")

    def test_a_stalled_call_is_given_up_on_ctrl_c_past_the_grace_and_its_answer_is_kept(self):
        release = threading.Event()
        held = shield.Held()
        held.came = True
        with self.assertRaises(shield.GaveUp) as gave_up, mock.patch.object(shield, "GRACE", 0.0):
            shield.awaited(lambda: release.wait(20) and "late", held)
        self.assertIsInstance(gave_up.exception, KeyboardInterrupt)
        pending = gave_up.exception.pending
        self.assertEqual(pending.result(0.1), (False, None), "still out")
        release.set()
        self.assertEqual(pending.result(5), (True, "late"), "the call went on, and its answer is here")

    def test_giving_up_leaves_deferred_as_one_interrupt_that_still_carries_the_call(self):
        release = threading.Event()
        with self.assertRaises(shield.GaveUp) as gave_up, shield.deferred() as held:
            held.came = True
            shield.awaited(lambda: release.wait(20), held, grace=0)
        release.set()
        self.assertTrue(gave_up.exception.pending.result(5)[0])

    def test_a_given_up_call_that_raised_counts_as_not_answered(self):
        release, held = threading.Event(), shield.Held()
        held.came = True

        def call():
            release.wait(20)
            raise ValueError("no answer")
        with self.assertRaises(shield.GaveUp) as gave_up:
            shield.awaited(call, held, grace=0)
        release.set()
        gave_up.exception.pending._worker.join(5)
        self.assertEqual(gave_up.exception.pending.result(0), (False, None))

    def test_a_stalled_call_is_not_given_up_without_a_ctrl_c_or_before_the_grace(self):
        for held_came, grace in ((False, 0.0), (True, 30.0)):
            with self.subTest((held_came, grace)):
                held = shield.Held()
                held.came = held_came
                slow = threading.Event()
                threading.Timer(0.3, slow.set).start()
                self.assertEqual(shield.awaited(lambda slow=slow: slow.wait(10) and "answer", held, grace),
                                 "answer")


class Answered(unittest.TestCase):
    LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "owner"}

    def ask(self, deliveries, before=(), error=""):
        calls = []

        def fetch(_loop, path, **kwargs):
            calls.append((kwargs.get("method", "GET"), path))
            return (None, error) if error else (deliveries, "")
        with mock.patch.object(hook_ping.gh, "fetch", side_effect=fetch):
            found = hook_ping.answered(self.LOOP, 101, None, set(before), wait=0)
            known = hook_ping.known(self.LOOP, 101, None)
        self.assertEqual({method for method, _path in calls}, {"GET"}, "it sends nothing")
        self.assertEqual(known, None if error else {item.get("id") for item in deliveries})
        return found

    def test_only_a_newest_new_ping_answered_2xx_is_a_yes(self):
        ping = {"id": 1, "event": "ping", "status_code": 200, "delivered_at": "2026-12-26T00:00:01Z"}
        late = {"id": 2, "event": "ping", "status_code": 401, "delivered_at": "2026-12-26T00:00:02Z"}
        self.assertTrue(self.ask([ping]))
        self.assertTrue(self.ask([{**late, "event": "pull_request"}, ping]))
        self.assertTrue(self.ask([ping, late], before={2}), "the refusal was there before")
        for none in ([], [late], [ping, late], [{**ping, "status_code": None}],
                     [{**ping, "event": "pull_request"}]):
            with self.subTest(none):
                self.assertFalse(self.ask(none))
        self.assertFalse(self.ask([ping], before={1}), "a delivery that was already there")
        pending = {**late, "status_code": None}                     # second review: newer, unanswered
        self.assertFalse(self.ask([ping, pending]), "an earlier 200 does not answer a newer ping")
        self.assertFalse(self.ask([pending, ping]))
        self.assertTrue(self.ask([ping, pending], before={2}))
        self.assertFalse(self.ask(None, error="HTTP 404"))


if __name__ == "__main__":
    unittest.main()
