"""The fix ``hook_ping`` gives for a ping the gateway did not take: about the secret only when the
answer was about the secret (found by moving a loop to an address GitHub could not reach)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import unittest
from unittest import mock

from diaktoros import config, gh, hook_ping, route_intent, selftest
from diaktoros.doctor import hook_checks

LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "reader"}
SECRET, ADDRESS = "share one fresh secret", "check that GitHub can reach your Hermes gateway"


class Fix(unittest.TestCase):
    def github(self, code):
        lists = iter([[], [{"id": 1, "event": "ping", "status_code": code}]])
        return mock.patch.object(gh, "fetch", side_effect=lambda loop, path, method="GET", **_:
                                 (None, "") if method == "POST" else (next(lists), ""))

    def test_the_fix_follows_what_was_answered(self):
        for code, fix, other in ((401, SECRET, ADDRESS), (403, SECRET, ADDRESS),
                                 (502, ADDRESS, SECRET), (404, ADDRESS, SECRET)):
            with self.subTest(code), self.github(code):
                status, line = hook_ping.ping(LOOP, 5, "reader", wait=0)
                self.assertEqual(status, hook_ping.REJECTED)
                self.assertIn(f"ping answered HTTP {code}", line)
                self.assertIn(fix, line.split("fix: ")[1])
                self.assertNotIn(other, line)

    def test_selftest_gives_the_same_fix(self):
        hook = {"id": 5, "config": {"url": "https://gw.example/webhooks/widgets-review"}}
        for code, fix in ((401, SECRET), (502, ADDRESS)):
            report = selftest.Report(out=io.StringIO())
            with self.subTest(code), self.github(code), \
                    mock.patch.object(gh, "hooks_read", return_value=([hook], "")), \
                    mock.patch.object(route_intent, "routes_of",
                                      return_value={"reviewer": "widgets-review"}), \
                    mock.patch.object(config, "hook_roles", return_value=["reviewer"]), \
                    mock.patch.object(hook_checks, "split_route_hooks", return_value=([hook], [])), \
                    mock.patch.object(hook_ping, "PING_WAIT", 0.0):
                selftest.check_hook_signatures(report, LOOP, ping=True)
                (_step, name, mark, _detail, said), = [tuple(row[:5]) for row in report.results]
                self.assertEqual((name, mark), ("hook:5", selftest.FAIL))
                self.assertIn(fix, said)


if __name__ == "__main__":
    unittest.main()
