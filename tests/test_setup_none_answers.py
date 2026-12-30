"""`setup`'s optional questions say what Enter does, and can be answered with none (#3706).

Each test drives the real interactive `setup`, whose `init` writes the loop file read here. The
settings form is filled in, as it is for anyone installing a second loop.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_setup as base  # noqa: E402
from diaktoros import host_notice  # noqa: E402

# The profiles are the fixture's (``fixture.reset``): init refuses one that is not there.
FORM = {"fixer_check": "make check", "adjudicator_profile": "arbiter",
        "host_notice_route": "dk-host", "required_checks": "tests, lint",
        "human_paths": "infra/*", "shadow_profile": "critic", "review_only": "dependabot"}
# The form's other shadow fields: each says how the form's shadow runs.
SHADOW = {"shadow_every": "1", "shadow_escalate": "on", "shadow_file_issues": "on",
          "shadow_issues_daily": "7", "shadow_always_paths": "src/*",
          "shadow_never_paths": "docs/*"}
# A phrase of each optional question, by the form field it defaults to.
QUESTIONS = {"fixer_check": "a command the fixer always runs",
             "adjudicator_profile": "Adjudicate a PR whose rounds are spent?",
             "host_notice_route": "host-wide route for notices",
             "required_checks": "the CI checks that must pass",
             "human_paths": "paths only a human may approve",
             "shadow_profile": "profile for shadow reviews",
             "review_only": "the fixer never touches"}
NONE = {"fixer_check": "", "adjudicator_profile": "", "host_notice_route": "",
        "required_checks": [], "human_paths": [], "shadow_profile": "", "review_only": []}
KEPT = {**FORM, "required_checks": ["tests", "lint"], "human_paths": ["infra/*"],
        "review_only": ["dependabot"]}


class NoneAnswers(base.Setup):
    def setUp(self):
        super().setUp()
        host_notice.path().unlink(missing_ok=True)
        self.addCleanup(host_notice.path().unlink, missing_ok=True)

    def install(self, answer: str, form: dict, *extra) -> dict[str, str]:
        """An interactive setup that answers each optional question with ``answer`` and takes
        Enter elsewhere: the optional questions as they were asked, by form field."""
        asked: dict[str, str] = {}

        def typed(prompt=""):
            key = next((key for key, phrase in QUESTIONS.items() if phrase in prompt), None)
            if key is None:
                return ""
            asked[key] = prompt
            return answer
        flags = [flag for flag in self.flags(*extra) if flag != "--yes"]
        with patch("builtins.input", typed), \
                patch.object(sys.stdin, "isatty", return_value=True, create=True):
            rc, out = self.setup_cli(*flags, settings=form)
        self.assertEqual(rc, 0, out)
        return asked

    def installed(self) -> dict:
        """What the install wrote, by form field."""
        raw = json.loads(base.LOOP_FILE.read_text())
        return {"fixer_check": raw.get("fixer_check") or "",
                "adjudicator_profile": (raw.get("adjudicator") or {}).get("profile", ""),
                "host_notice_route": ((host_notice.read() or {}).get("observer")
                                      or {}).get("route", ""),
                "required_checks": raw.get("required_checks") or [],
                "human_paths": raw.get("human_paths") or [],
                "shadow_profile": (raw.get("shadow") or {}).get("profile", ""),
                "review_only": raw.get("review_only") or []}

    def test_none_can_be_said_over_the_forms_value(self):
        self.assertEqual(set(self.install("-", FORM)), set(QUESTIONS))
        self.assertEqual(self.installed(), NONE)

    def test_enter_keeps_the_forms_value_and_the_question_says_so(self):
        asked = self.install("", FORM)
        self.assertEqual(self.installed(), KEPT)
        for key in QUESTIONS:
            with self.subTest(question=key):
                none = "every check" if key == "required_checks" else "none"
                self.assertIn(f"(Enter: keep the value shown; -: {none}) [{FORM[key]}]",
                              asked[key])
                self.assertNotIn("blank", asked[key])

    def test_with_a_blank_form_blank_is_none_and_the_question_says_so(self):
        asked = self.install("", {})
        self.assertEqual(self.installed(), NONE)
        for key in QUESTIONS:
            with self.subTest(question=key):
                none = "every check" if key == "required_checks" else "none"
                self.assertIn(f"(blank: {none}): ", asked[key])

    def test_a_shadow_can_be_turned_down_with_the_forms_other_shadow_fields_set(self):
        self.install("-", {**FORM, **SHADOW})
        self.assertEqual(self.installed(), NONE)
        self.assertFalse(json.loads(base.LOOP_FILE.read_text()).get("shadow"))

    def test_blank_is_no_shadow_when_the_form_has_shadow_fields_but_no_profile(self):
        asked = self.install("", SHADOW)
        self.assertIn("(blank: none): ", asked["shadow_profile"])
        self.assertEqual(self.installed(), NONE)

    def test_yes_takes_the_forms_values(self):
        rc, out = self.setup_cli(*self.flags(), settings=FORM)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.installed(), KEPT)

    def test_an_empty_flag_says_none_over_the_forms_value(self):
        empty = ["--fixer-check=", "--adjudicator-profile=", "--host-notice-route=",
                 "--required-check=", "--human-path=", "--shadow-profile=", "--review-only="]
        rc, out = self.setup_cli(*self.flags(*empty), settings={**FORM, **SHADOW})
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.installed(), NONE)

    def test_a_shadow_flag_beside_a_shadow_turned_off_is_still_refused(self):
        rc, out = self.setup_cli(*self.flags("--shadow-profile=", "--shadow-every=2"),
                                 settings=FORM)
        self.assertEqual(rc, 2, out)
        self.assertIn("needs a shadow profile", out)

    def test_apply_turns_the_shadow_off_with_the_forms_other_shadow_fields_set(self):
        rc, out = self.setup_cli(*self.flags(), settings=FORM)
        self.assertEqual((rc, self.installed()["shadow_profile"]), (0, "critic"), out)
        form = {**SHADOW, "shadow_profile": "off"}
        rc, out = t.run_cli(t.parser_for(form).parse_args(["apply", "--loop", base.LOOP_ID]))
        self.assertEqual((rc, self.installed()["shadow_profile"]), (0, ""), out)

    def test_a_loop_with_no_fixer_is_not_offered_none_for_its_authors(self):
        asked: list[str] = []

        def typed(prompt=""):
            asked.append(prompt)
            return ""
        flags = ["--no-fixer", "--dry-run", "--repo", t.REPO, "--id", base.LOOP_ID,
                 "--host", t.HOST, "--reviewer", t.REVIEWER, "--reviewer-profile",
                 "reviewer-profile", "--reviewer-token", str(t.SEAT_PATS[0]),
                 "--read-token", t.READ_LOGIN, "--read-token-file", str(t.READ_PAT),
                 *[f"--{key}={value}" for key, value in self.paths.items()]]
        with patch("builtins.input", typed), \
                patch.object(sys.stdin, "isatty", return_value=True, create=True):
            rc, out = self.setup_cli(*flags, settings={"review_only": "dependabot"})
        self.assertEqual(rc, 0, out)
        question = next(q for q in asked if "whose pull requests this loop reviews" in q)
        self.assertIn("[dependabot]", question)
        self.assertNotIn("-: none", question)


def load_tests(loader, _tests, _pattern):
    """This file's own tests only: ``base.Setup``'s run in ``test_setup``."""
    return unittest.TestSuite(NoneAnswers(name) for name in loader.getTestCaseNames(NoneAnswers)
                              if name in vars(NoneAnswers))


if __name__ == "__main__":
    unittest.main()
