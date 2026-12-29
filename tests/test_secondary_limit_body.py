"""A secondary rate limit's 403, as GitHub sends it: the documentation link first, the message after
(#3643)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import unittest
import urllib.error
from unittest import mock

from diaktoros import gh, gh_cache, gh_calls, github_app
from diaktoros.broker import filing
from diaktoros.run_supervisor import pr_facts

LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "reader", "base": "main", "tokens": {}}
HEAD = "a" * 40
ROW = {"pr": 7, "head": HEAD, "repo": "acme/widgets", "seat": "reviewer"}
LIMIT = {"documentation_url": "https://docs.github.com/en/free-pro-team@latest/rest/overview/"
                              "resources-in-the-rest-api#secondary-rate-limits",
         "message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."}
REFUSED = {"documentation_url": "https://docs.github.com/rest/pulls/pulls#list-pull-requests-files",
           "message": "Resource not accessible by personal access token", "status": "403"}


class SecondaryLimitBody(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(gh, "token", return_value="t"), mock.patch.object(gh, "log"),
                      mock.patch.object(gh, "envnames", mock.Mock(get=lambda name: None)),
                      mock.patch.object(gh_calls, "record"), mock.patch.object(gh_cache, "_WRITES", False),
                      mock.patch.object(github_app, "jwt", return_value="jwt"),
                      mock.patch("diaktoros.config.host_guards.guard_network")):
            patch.start()
            self.addCleanup(patch.stop)

    def refused(self, body, call, indent=None, code=403):
        def answer(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, "Forbidden", {},
                                         io.BytesIO(body if isinstance(body, bytes) else
                                                    json.dumps(body, indent=indent).encode()))
        with mock.patch("urllib.request.urlopen", side_effect=answer):
            return call()

    def error(self, body, **kwargs):
        return self.refused(body, lambda: gh.fetch(LOOP, "/repos/acme/widgets/pulls/7")[1], **kwargs)

    def test_it_is_a_limit_that_passes_and_not_a_refusal(self):
        for indent in (None, 2):
            with self.subTest(indent=indent):
                error = self.error(LIMIT, indent=indent)
                self.assertTrue(gh.transient_failure(error), error)
                self.assertFalse(gh.persistent_failure(error), error)
                self.assertTrue(gh.failure_reason(error).startswith(
                    "HTTP 403: You have exceeded a secondary rate limit"), error)
                self.assertNotIn("needs permission", filing._label_gap(
                    ["bug"], gh.failure_reason(error), 403, False, "reader", "acme/widgets"))

    def test_a_call_as_the_app_itself_says_so_too(self):
        answer = self.refused(LIMIT, lambda: github_app._as_app(LOOP, "reader[bot]", "/app/installations/1"))
        self.assertTrue(gh.transient_failure(answer.error), answer.error)

    def test_the_turn_waits_for_the_file_list(self):
        # The first attempt: an unread list is retried, never shown to the seat as a partial view.
        pull = {"number": 7, "head": {"sha": HEAD, "ref": "fix-7"}, "base": {"sha": "b" * 40, "ref": "main"},
                "user": {"login": "fixer"}, "changed_files": 1}
        with mock.patch.object(gh, "api", return_value=pull), self.assertRaisesRegex(ValueError, "rate limit"):
            self.refused(LIMIT, lambda: pr_facts.pr_change(LOOP, ROW))

    def test_a_plain_refusal_stays_final_and_every_line_stays_short(self):
        error = self.error(REFUSED)
        self.assertTrue(gh.persistent_failure(error))
        self.assertFalse(gh.transient_failure(error))
        self.assertIn("Resource not accessible by personal access token", error)
        deep = b"[" * 100_000 + b"0" + b"]" * 100_000          # nested past what JSON can be read
        for body in (LIMIT, REFUSED, {"message": "x" * 500}, ["odd"], {}, "text", b"<html>", b"",
                     deep, b'{"a": ' + deep + b', "message": "no"}'):
            by_app = self.refused(body, lambda: github_app._as_app(LOOP, "reader[bot]", "/app")).error
            for error in (self.error(body), by_app):
                self.assertTrue(error.startswith("HTTP 403"), error)
                self.assertLessEqual(len(error), len("HTTP 403 ") + 120)


if __name__ == "__main__":
    unittest.main()
