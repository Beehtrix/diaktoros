#!/usr/bin/env python3
"""tools/efficiency.py: what is counted, and what is refused a count (#3489).

A small stand-in for the plugin is committed to a scratch repository and measured as a version
would be: real processes, the scripted GitHub, a real push. ``test_efficiency_vertical.py`` measures
the plugin itself, with a real Hermes."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import efficiency  # noqa: E402
import efficiency_github as github  # noqa: E402

COMMON = '''
import json, os, pathlib, sqlite3, subprocess, sys, urllib.error, urllib.request
HOME = pathlib.Path(os.environ["HOME"])
REPO = "/repos/acme/widgets"

def call(login, path, body=None, etag=None, host="https://api.github.com"):
    request = urllib.request.Request(host + path, data=body and json.dumps(body).encode(),
        headers={"Authorization": f"token dummy-{login}", **({"If-None-Match": etag} if etag else {})})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, answer.read(), answer.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, b"", None

def model():
    upstream = json.loads((HOME / "diaktoros-runtime.json").read_text())["upstream"]
    call("reader", "", {"messages": [], "tools": [{}]}, host=upstream)
    assert json.loads(call("reader", "", {"messages": []}, host=upstream)[1])["choices"]

def ran(seat):
    (HOME / "state").mkdir(exist_ok=True)
    with sqlite3.connect(HOME / "state" / "diaktoros-runs.sqlite") as con:
        con.execute("CREATE TABLE IF NOT EXISTS runs (seat TEXT, state TEXT, error TEXT)")
        con.execute("-- a note\\nINSERT INTO runs VALUES (?, 'succeeded', NULL)", (seat,))

def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env={
        "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "f", "GIT_AUTHOR_EMAIL": "f@example.invalid",
        "GIT_COMMITTER_NAME": "f", "GIT_COMMITTER_EMAIL": "f@example.invalid"})
'''
REVIEWER = '''
from common import *
payload = json.load(sys.stdin)
sha = payload["pull_request"]["head"]["sha"]
reviews = json.loads(call("reader", REPO + "/pulls/7/reviews")[1])
model()
verdict = "APPROVE" if reviews else "REQUEST_CHANGES"
call("reviewer", REPO + "/pulls/7/reviews", {"event": verdict, "body": "", "commit_id": sha})
call("reviewer", REPO + "/statuses/" + sha, {"context": "review",
     "state": "success" if reviews else "failure"})
ran("reviewer")
'''
FIXER = '''
import tempfile
from common import *
payload = json.load(sys.stdin)
if payload["review"]["state"] != "changes_requested":
    sys.exit()
model()
with tempfile.TemporaryDirectory() as work:
    git("clone", "-q", "-b", "add-greeting", "https://github.com/acme/widgets.git", work)
    (pathlib.Path(work) / "greeting.py").write_text("def greet(name):\\n    return 'Hello ' + name\\n")
    git("commit", "-qam", "fix", cwd=work)
    git("push", "-q", "https://github.com/acme/widgets.git", "HEAD:add-greeting", cwd=work)
call("fixer", REPO + "/issues/7/comments", {"body": "F1: fixed"})
call("fixer", REPO + "/pulls/7/requested_reviewers", {"reviewers": ["reviewer"]})
ran("fixer")
'''
WATCHDOG = '''
from common import *
status, body, etag = call("reader", REPO + "/pulls")
call("reader", REPO + "/pulls", etag=etag)
'''
FILES = {"scripts/common.py": COMMON, "scripts/gate_reviewer.py": REVIEWER,
         "scripts/gate_fixer.py": FIXER, "scripts/watchdog.py": WATCHDOG,
         "diaktoros/__init__.py": "", "plugin.yaml": "", "__init__.py": ""}


class StandIn(unittest.TestCase):
    """A scratch repository of versions, and a Hermes that is this Python."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        self.repo, self.hermes = self.root / "repo", self.root / "hermes"
        python = self.hermes / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(pathlib.Path(sys.executable).resolve())
        (self.repo / "tools").mkdir(parents=True)
        for name in efficiency.PARTS:
            shutil.copy(ROOT / "tools" / name, self.repo / "tools" / name)
        for where in (self.repo, self.hermes):
            self.git(where, "init", "-q")
            self.git(where, "commit", "-q", "--allow-empty", "-m", "first")
        patch = mock.patch.object(efficiency, "ROOT", self.repo)
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def git(where, *args) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-C", str(where), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def version(self, **changes) -> str:
        """Commit the stand-in with ``changes`` (a script's name to ``(old, new)`` text)."""
        for name, text in FILES.items():
            old, new = changes.get(pathlib.Path(name).stem, ("", ""))
            self.assertIn(old, text)
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text.replace(old, new, 1) if old else text)
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "version")
        return self.git(self.repo, "rev-parse", "HEAD")

    def run_main(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(shutil, "which", return_value="/usr/bin/bwrap"):
            code = efficiency.main([*argv, "--hermes", str(self.hermes)])
        return code, out.getvalue(), err.getvalue()


@unittest.skipUnless(sys.platform == "linux", "finds the work an event started in /proc")
class Measuring(StandIn):
    def test_the_same_version_twice_has_no_difference_and_counts_what_ran(self):
        version = self.version()
        code, out, err = self.run_main(version, version, "--json")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        old, new = result["versions"]
        self.assertEqual(old, new)
        self.assertEqual((old["commit"], result["script"], result["hermes"]),
                         (version, efficiency.script_revision(),
                          self.git(self.hermes, "rev-parse", "HEAD")))
        cycle, idle = (old["scenarios"][name] for name in ("Full cycle", "Idle sweep"))
        self.assertEqual(cycle["fix"]["git"], {"gate_fixer": {"clone": 1, "push": 1}})
        self.assertEqual(cycle["first review"]["github"], {"gate_reviewer": {
            "GET /repos/{repo}/pulls/{n}/reviews": {"spent": 1},
            "POST /repos/{repo}/pulls/{n}/reviews": {"spent": 1},
            "POST /repos/{repo}/statuses/{sha}": {"spent": 1}}})
        self.assertEqual(cycle["first review"]["queries"]["gate_reviewer"]["write"], 1)
        self.assertEqual(cycle["first review"]["queries"]["gate_reviewer"]["setup"], 1)
        self.assertEqual(idle["sweep"]["github"],
                         {"watchdog": {"GET /repos/{repo}/pulls": {"spent": 1, "free": 1}}})
        self.assertNotIn("What changed", efficiency.text_of(result))

    def test_a_difference_is_named_where_it_is(self):
        old = self.version()
        new = self.version(watchdog=("etag=etag)", 'etag=etag)\ncall("reader", "/user")'))
        code, out, err = self.run_main(old, new)
        self.assertEqual((code, err), (0, ""))
        for scenario in out.split("## ")[1:]:
            self.assertRegex(scenario, r"GitHub calls that spend +\d+ +\d+ +\+1\n")
            self.assertIn("What changed:\n  +1  watchdog GET /user (spent)\n", scenario + "\n")

    def test_a_scenario_that_ends_wrong_has_no_counts(self):
        for why, changes, said in (
                ("no review", {"gate_reviewer": ("model()", "sys.exit()")}, "reviews after the first turn"),
                ("no fix", {"gate_fixer": ("model()", "sys.exit()")}, "the commit the fix was made on"),
                ("a fix that fixes nothing", {"gate_fixer": ("+ name", "+ nmae")},
                 "the fix that was pushed"),
                ("a fix of something else", {"gate_fixer": ('"greeting.py"', '"widgets.py"')},
                 "the fix that was pushed"),
                ("a write sent twice", {"gate_fixer": (
                    'call("fixer", REPO + "/issues/7/comments", {"body": "F1: fixed"})',
                    'call("fixer", REPO + "/issues/7/comments", {"body": "F1: fixed"})\n' * 2)},
                 "writes on GitHub"),
                ("a failed run", {"common": ("'succeeded', NULL", "'failed', 'out of time'")},
                 "The runs' errors: ['out of time'"),
                ("no merge check", {"gate_reviewer": ('"success" if reviews', '"pending" if reviews')},
                 "the merge check"),
                ("a turn too many", {"watchdog": ("etag=etag)", "etag=etag)\nmodel()")}, "turns: expected 3"),
                ("a sweep that skips its work", {"watchdog": (
                    "status, body, etag", "sys.exit()\nstatus, body, etag")}, "never read the pull request"),
                *((f"a sweep that asks only for {asked}", {"watchdog": (
                    '/pulls")\ncall("reader", REPO + "/pulls"',
                    f'{asked}")\ncall("reader", REPO + "{asked}"')}, "never read the pull request")
                  for asked in ("/pulls/7/reviews", "/pulls?state=closed", "/pulls?per_page=1&page=2",
                                "/pulls?head=owner:another")),
                ("a sweep that complains", {"watchdog": (
                    "etag=etag)", 'etag=etag)\nif json.loads(body):\n    print("stuck")')},
                 "the watchdog reported a problem: stuck"),
                ("a crash", {"gate_reviewer": ("model()", "raise SystemExit(3)")}, "exited 3"),
                ("a request with no answer", {"watchdog": ("etag=etag)", 'etag=etag)\ncall("reader", "/new")')},
                 "GET /new"),
                ("a query with no answer", {"watchdog": ("etag=etag)",
                    'etag=etag)\ncall("reader", REPO + "/pulls?base=main")')}, "/pulls?base=main"),
                ("another host", {"watchdog": ("etag=etag)", '''etag=etag)
try:
    call("reader", "/x", host="https://example.com")
except OSError:
    pass''')}, "a connection to example.com")):
            with self.subTest(why):
                code, out, err = self.run_main(self.version(**changes))
                self.assertEqual((code, out), (1, ""), err)
                self.assertIn("nothing counted", err)
                self.assertIn(said, err)

    def test_a_sweep_that_never_costs_the_same_twice_has_no_counts(self):
        version = self.version(watchdog=("status, body, etag", '''n = HOME / "n"
n.write_text(str(int(n.read_text()) + 1 if n.exists() else 1))
for _ in range(int(n.read_text())):
    call("reader", "/user")
status, body, etag'''))
        code, out, err = self.run_main(version)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no two sweeps in a row cost the same", err)

    def test_work_an_event_leaves_behind_is_waited_for(self):
        version = self.version(gate_reviewer=("payload = json.load(sys.stdin)", '''
if len(sys.argv) == 1:
    subprocess.Popen([sys.executable, __file__, sys.stdin.read()], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    sys.exit()
import time; time.sleep(0.5)
payload = json.loads(sys.argv[1])'''))
        code, _, err = self.run_main(version)
        self.assertEqual((code, err), (0, ""))

    def test_what_it_cannot_measure_is_said(self):
        self.assertIn("is not a commit", self.run_main("no-such-tag")[2])
        with mock.patch.object(shutil, "which", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(efficiency.main(["HEAD", "--hermes", str(self.hermes)]), 1)
        self.assertIn("needs bubblewrap and a Hermes install", err.getvalue())
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            efficiency.main(["a", "b", "c"])


class Probe(unittest.TestCase):
    """What a process of the measured version sees and what it leaves in the log."""

    def run_script(self, text: str, ahead: float = 0) -> tuple[str, list]:
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            shutil.copy(ROOT / "tools" / "efficiency_probe.py", root / "sitecustomize.py")
            (root / "efficiency.json").write_text(json.dumps({
                "log": str(root / "log"), "port": 9, "hosts": [], "origin": "/nowhere/",
                "ahead": ahead}))
            (root / "watchdog.py").write_text(text)
            done = subprocess.run([sys.executable, str(root / "watchdog.py")], text=True,
                                  capture_output=True, check=False,
                                  env={"PATH": "/usr/bin:/bin", "PYTHONPATH": folder})
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            return done.stdout, [json.loads(line) for line in (root / "log").read_text().splitlines()]

    def test_a_timers_statements_are_apart_and_its_rounds_counted(self):
        _, log = self.run_script('''
import sqlite3, threading
def beat():
    con = sqlite3.connect(":memory:")
    con.execute("SELECT 'a' AS a")
    for _ in range(2):
        stop.wait(0.01)
        con.execute("SELECT 'b' AS b")
        con.execute("SELECT 'c' AS c")
    done.set()
stop, done = threading.Event(), threading.Event()
threading.Thread(target=beat).start()
done.wait()
stop.wait(0.01)
sqlite3.connect(":memory:").execute("SELECT 'd' AS d")
''')
        beat = [["watchdog", "beat", "", True], ["watchdog", "sql", "SELECT ? AS b", True],
                ["watchdog", "sql", "SELECT ? AS c", True]]
        self.assertEqual(log, [["watchdog", "sql", "SELECT ? AS a", False], *beat, *beat,
                               ["watchdog", "sql", "SELECT ? AS d", False]])

    def test_the_same_statement_is_logged_the_same_whatever_its_values(self):
        _, log = self.run_script('''
import sqlite3
con = sqlite3.connect(":memory:")
for value in (1, 1798427382.6628306, "it's", "x" * 500):
    con.execute("SELECT ? AS a" + " " + ", 1 AS longer_name" * 30, (value,))
con.execute("-- why it isn't obvious\\n  -- more\\nPRAGMA user_version")
con.execute("SELECT 1 -- after")
''')
        *same, pragma, after = [line[2] for line in log]
        self.assertEqual((len(same), len(set(same)), len(same[0])), (4, 1, 400))
        self.assertEqual((pragma, after), ("PRAGMA user_version", "SELECT ? -- after"))

    def test_the_clock_runs_ahead_everywhere_the_date_is_read(self):
        out, _ = self.run_script('''
import calendar, datetime, time
from datetime import datetime as named
utc = datetime.timezone.utc
print(int(time.time()), time.time_ns() // 10**9, calendar.timegm(time.gmtime()),
      int(time.mktime(time.localtime())), int(named.now(utc).timestamp()),
      int(datetime.datetime.utcnow().replace(tzinfo=utc).timestamp()),
      int(time.mktime(time.strptime(time.strftime("%Y %m %d %H %M %S"), "%Y %m %d %H %M %S"))))
print(time.gmtime(0).tm_year, isinstance(named.fromisoformat("2026-01-01"), datetime.datetime))
''', ahead=86400 * 400)
        import time
        clocks, rest = out.splitlines()
        for clock in clocks.split():
            self.assertAlmostEqual(int(clock) - time.time(), 86400 * 400, delta=30)
        self.assertEqual(rest, "1970 True")

    def test_a_statement_is_told_by_what_it_does(self):
        for sql, kind in (("SELECT 1", "read"), ("WITH a AS (SELECT 1) SELECT * FROM a", "read"),
                          ("insert into runs values (1)", "write"), ("UPDATE runs SET a=1", "write"),
                          ("BEGIN IMMEDIATE", "transaction"), ("COMMIT", "transaction"),
                          ("PRAGMA table_info(runs)", "setup"), ("ALTER TABLE runs ADD a", "setup"),
                          ("SELECT name FROM sqlite_master", "setup")):
            self.assertEqual(efficiency.kind_of(sql), kind, sql)


class ScriptedGitHub(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = github.World(pathlib.Path(tmp.name))
        self.server = github.Server(self.world, lambda request: b"", "/model")
        import threading
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path, body=None, login="reader", **headers):
        class Stay(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *_args):
                return None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"token dummy-{login}", **headers})
        try:
            with urllib.request.build_opener(Stay).open(request, timeout=10) as answer:
                return answer.status, answer.read(), dict(answer.headers)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), dict(exc.headers)

    def test_an_unchanged_read_is_free_and_a_changed_one_spends(self):
        self.world.open("fixer")
        path = "/repos/acme/widgets/pulls/7/reviews"
        status, _, headers = self.ask(path)
        again = self.ask(path, **{"If-None-Match": headers["ETag"]})
        self.assertEqual((status, again[0], again[1]), (200, 304, b""))
        self.ask(path, {"event": "APPROVE", "body": ""}, login="reviewer")
        self.assertEqual(self.ask(path, **{"If-None-Match": headers["ETag"]})[0], 200)
        shape = "GET /repos/{repo}/pulls/{n}/reviews"
        self.assertEqual((self.world.calls["other", shape, "spent"],
                          self.world.calls["other", shape, "free"]), (2, 1))

    def test_the_repository_is_real_and_a_tarball_is_a_redirect(self):
        head = self.world.repo.sha(github.BRANCH)
        status, _, headers = self.ask(f"/repos/acme/widgets/tarball/{head}")
        self.assertEqual((status, headers["Location"]),
                         (302, f"https://codeload.github.com/acme/widgets/legacy.tar.gz/{head}"))
        spent = sum(self.world.calls.values())
        archive = self.ask(f"/acme/widgets/legacy.tar.gz/{head}",
                           **{"X-Efficiency": "codeload.github.com worker"})
        self.assertEqual((archive[0], archive[1][:2], sum(self.world.calls.values())),
                         (200, b"\x1f\x8b", spent))
        files = json.loads(self.ask("/repos/acme/widgets/pulls/7/files")[1])
        self.assertEqual([(file["filename"], file["status"], file["additions"]) for file in files],
                         [("greeting.py", "added", 2)])
        self.assertTrue(files[0]["patch"].startswith("@@"))

    def test_a_listing_is_given_by_the_page_and_only_as_it_was_asked_for(self):
        self.world.open("fixer")
        for number in range(31):
            self.world.comment("fixer", {"body": str(number)}, github.PR)
        head = self.world.repo.sha(github.BRANCH)
        for path, held in (("/issues/7/comments", 30), ("/issues/7/comments?per_page=100", 31),
                           ("/issues/7/comments?page=2", 1), ("/issues/7/comments?per_page=10&page=5", 0),
                           ("/pulls", 1), ("/pulls?page=2", 0), ("/pulls?state=all&head=acme:add-greeting", 1),
                           ("/pulls?state=closed", 0), ("/pulls?head=acme:add", 0),
                           (f"/commits/{head}/check-runs", 1), (f"/commits/{head}/check-runs?page=2", 0)):
            answer = json.loads(self.ask("/repos/acme/widgets" + path)[1])
            with self.subTest(path):
                self.assertEqual(len(answer if isinstance(answer, list) else answer["check_runs"]), held)
        self.assertEqual((self.world.shown, self.world.unknown), (2, []))      # the two that held it
        for query in ("per_page=101", "page=0", "state=merged", "base=main", "state="):
            with self.subTest(query):
                self.assertEqual(self.ask("/repos/acme/widgets/pulls?" + query)[0], 404)
                self.assertIn(query, self.world.unknown.pop())

    def test_only_a_token_of_the_loop_is_answered_and_an_unknown_read_is_kept(self):
        self.assertEqual(self.ask("/user", login="stranger")[0], 401)
        self.assertEqual(self.ask("/repos/acme/widgets/branches/main/protection")[0], 404)
        self.assertEqual(self.world.unknown, [])
        self.assertEqual(self.ask("/repos/acme/widgets/something-new?page=1")[0], 404)
        self.assertEqual(self.ask("/repos/acme/widgets/issues/7/lock", {})[0], 404)
        self.assertEqual(self.world.unknown, ["GET /repos/acme/widgets/something-new?page=1",
                                              "POST /repos/acme/widgets/issues/7/lock"])


if __name__ == "__main__":
    unittest.main()
