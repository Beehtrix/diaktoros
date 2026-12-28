"""The GitHub that ``tools/efficiency.py`` measures against: one repository, kept in memory and
in a bare git repository, answering over HTTP on this machine.

It answers what GitHub answers, as far as a count can tell: an ``ETag`` on every read and a 304
to a matching ``If-None-Match`` (free on the rate limit), a tarball as a redirect to codeload,
and an event for each write GitHub sends a webhook for. **A request it has no answer for is
kept in ``unknown``** and fails the scenario, so a version that asks something new is never
measured on a 404 nobody meant.
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import http.server
import json
import pathlib
import re
import subprocess
import threading
import time
import urllib.parse

OWNER, NAME = "acme", "widgets"
REPO = f"{OWNER}/{NAME}"
PR, ISSUE, BRANCH = 7, 3, "add-greeting"
LOGINS = {"reader": 1, "reviewer": 2, "fixer": 3}
API, CODELOAD = "api.github.com", "codeload.github.com"
# Where the webhooks go: without both of these the loop is paused, and a sweep does nothing.
HOOKS = "https://hooks.example.invalid"
ROUTES = {"pull_request": ("reviewer", "review"), "pull_request_review": ("fixer", "fix")}
STATES = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}
# The repository's files: the base, and what the pull request adds to it.
BASE = {"README.md": "# Widgets\n\nA small library.\n",
        "widgets.py": "def add(a, b):\n    return a + b\n",
        "test_widgets.py": "import widgets\n\n\ndef test_add():\n    assert widgets.add(2, 2) == 4\n"}
CHANGE = {"greeting.py": "def greet(name):\n    return 'Hello ' + nme\n"}
# Reads whose true answer is "there is none", which GitHub says with a 404.
ABSENT = re.compile(r"/repos/acme/widgets/(branches/main/protection.*|contents/.*)")


def stamp(at: float | None = None) -> str:
    when = datetime.datetime.fromtimestamp(time.time() if at is None else at, datetime.timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


class Refused(Exception):
    """GitHub's own refusal: a status and a message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Repository:
    """The bare repository behind the API: where the fixer's push lands."""

    def __init__(self, root: pathlib.Path):
        self.served, work = root / "github", root / "seed"
        self.bare = self.served / f"{REPO}.git"
        work.mkdir()
        self._run("init", "-q", "--bare", "-b", "main", str(self.bare))
        self._run("init", "-q", "-b", "main", str(work))
        for branch, files in (("main", BASE), (BRANCH, CHANGE)):
            if branch != "main":
                self._run("-C", str(work), "checkout", "-q", "-b", branch)
            for name, text in files.items():
                (work / name).write_text(text)
            self._run("-C", str(work), "add", ".")
            self._run("-C", str(work), "commit", "-q", "-m", f"{branch}: files")
            self._run("-C", str(work), "push", "-q", str(self.bare), branch)

    @staticmethod
    def _run(*args: str) -> bytes:
        env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "author",
               "GIT_AUTHOR_EMAIL": "author@example.invalid", "GIT_COMMITTER_NAME": "author",
               "GIT_COMMITTER_EMAIL": "author@example.invalid"}
        done = subprocess.run(["git", *args], env=env, capture_output=True, check=False)
        if done.returncode:
            raise Refused(404, f"git {args[2] if len(args) > 2 else args[0]}: "
                               f"{done.stderr.decode(errors='replace').strip()[:200]}")
        return done.stdout

    def git(self, *args: str) -> bytes:
        return self._run("--git-dir", str(self.bare), *args)

    def text(self, *args: str) -> str:
        return self.git(*args).decode().strip()

    def sha(self, name: str) -> str:
        return self.text("rev-parse", "--verify", f"{name}^{{commit}}")

    def commit(self, sha: str) -> dict:
        tree, parents, name, date, message = self.text(
            "show", "-s", "--format=%T%n%P%n%an%n%cI%n%B", sha).split("\n", 4)
        who = {"name": name, "email": "author@example.invalid", "date": date}
        return {"sha": sha, "tree": {"sha": tree}, "message": message, "author": who,
                "committer": who, "parents": [{"sha": parent} for parent in parents.split()]}

    def files(self, old: str, new: str) -> list[dict]:
        out = []
        for line in self.text("diff", "--name-status", "--no-renames", old, new).splitlines():
            state, name = line.split("\t", 1)
            plus, minus, _ = self.text("diff", "--numstat", old, new, "--", name).split("\t", 2)
            patch = self.text("diff", old, new, "--", name)
            out.append({"filename": name, "additions": int(plus), "deletions": int(minus),
                        "changes": int(plus) + int(minus), "patch": patch[patch.find("@@"):],
                        "status": {"A": "added", "D": "removed"}.get(state[0], "modified"),
                        "sha": self.text("rev-parse", f"{new if state[0] != 'D' else old}:{name}")})
        return out


class World:
    """The repository's state on GitHub, and what was asked of it."""

    def __init__(self, root: pathlib.Path):
        self.repo = Repository(root)
        self.lock = threading.RLock()
        self.opened = stamp(time.time() - 600)
        self.is_open = False
        self.reviews: list[dict] = []
        self.comments: dict[int, list] = {PR: [], ISSUE: []}
        self.statuses: dict[str, list] = {}
        self.asked: list[str] = []             # the reviewers a review is requested from
        self.labels: list[str] = []
        self.events: list[tuple[str, dict]] = []     # the webhooks GitHub owes
        self.calls: collections.Counter = collections.Counter()
        self.writes: list[str] = []
        self.unknown: list[str] = []
        self.shown = 0                         # answers sent that held the open pull request
        self.ids = 100
        self.updated = self.opened

    # -- what GitHub shows ------------------------------------------------------------------

    @staticmethod
    def user(login: str) -> dict:
        return {"login": login, "id": LOGINS[login], "type": "User"}

    def pull(self) -> dict:
        head, base = self.repo.sha(BRANCH), self.repo.sha("main")
        where = {"full_name": REPO, "default_branch": "main", "fork": False,
                 "owner": {"login": OWNER}, "name": NAME}
        return {"number": PR, "id": 7000, "node_id": "PR_7", "state": "open", "draft": False,
                "title": "Add a greeting", "body": f"Adds a greeting.\n\nCloses #{ISSUE}",
                "user": self.user("fixer"), "author_association": "MEMBER", "locked": False,
                "html_url": f"https://github.com/{REPO}/pull/{PR}", "merged": False,
                "merged_at": None, "closed_at": None, "created_at": self.opened,
                "updated_at": self.updated, "mergeable": True, "mergeable_state": "clean",
                "rebaseable": True, "requested_teams": [], "auto_merge": None,
                "requested_reviewers": [self.user(login) for login in self.asked],
                "labels": [{"name": label} for label in self.labels], "assignees": [],
                "commits": int(self.repo.text("rev-list", "--count", f"{base}..{head}")),
                "changed_files": len(self.repo.files(base, head)),
                "base": {"ref": "main", "sha": base, "repo": where},
                "head": {"ref": BRANCH, "sha": head, "repo": where, "user": {"login": OWNER}}}

    def issue(self, number: int) -> dict:
        shown = {"number": number, "id": number, "state": "open", "state_reason": None,
                 "title": "A greeting is missing", "body": "The library should greet by name.",
                 "user": self.user("fixer"), "author_association": "MEMBER", "labels": [],
                 "assignees": [], "comments": len(self.comments[number]), "locked": False,
                 "created_at": self.opened, "updated_at": self.opened,
                 "html_url": f"https://github.com/{REPO}/issues/{number}"}
        if number == PR:
            pull = self.pull()
            shown.update({key: pull[key] for key in ("title", "body", "labels", "updated_at")},
                         pull_request={"url": f"https://{API}/repos/{REPO}/pulls/{PR}"})
        return shown

    def checks(self, sha: str) -> list[dict]:
        self.repo.sha(sha)
        return [{"id": 1, "name": "tests", "status": "completed", "conclusion": "success",
                 "head_sha": sha, "started_at": self.opened, "completed_at": self.opened,
                 "app": {"id": 15368, "slug": "github-actions"}, "html_url": "", "details_url": "",
                 "output": {"title": None, "summary": None}, "check_suite": {"id": 1}}]

    def compare(self, old: str, new: str) -> dict:
        old, new = self.repo.sha(old), self.repo.sha(new)
        merge_base = self.repo.text("merge-base", old, new)
        ahead, behind = (int(self.repo.text("rev-list", "--count", f"{a}..{b}"))
                         for a, b in ((old, new), (new, old)))
        commits = self.repo.text("rev-list", "--reverse", f"{old}..{new}").split()
        return {"status": ("identical" if old == new else "diverged" if ahead and behind
                           else "ahead" if ahead else "behind"),
                "ahead_by": ahead, "behind_by": behind, "total_commits": ahead,
                "base_commit": self.shown_commit(old), "files": self.repo.files(merge_base, new),
                "merge_base_commit": self.shown_commit(merge_base),
                "commits": [self.shown_commit(sha) for sha in commits]}

    def shown_commit(self, name: str) -> dict:
        commit = self.repo.commit(self.repo.sha(name))
        return {"sha": commit["sha"], "commit": commit, "parents": commit["parents"],
                "author": self.user("fixer"), "committer": self.user("fixer")}

    def open(self, login: str) -> None:
        """The pull request opens."""
        self.is_open, self.opened = True, stamp()
        self.happened("pull_request", "opened", login)

    # -- what a write changes ---------------------------------------------------------------

    def happened(self, event: str, action: str, sender: str, **more) -> None:
        self.updated = stamp()
        self.events.append((event, {
            "action": action, "number": PR, "pull_request": self.pull(),
            "repository": {"full_name": REPO, "default_branch": "main"},
            "sender": self.user(sender), **more}))

    def review(self, login: str, body: dict) -> dict:
        self.ids += 1
        made = {"id": self.ids, "user": self.user(login), "body": body.get("body") or "",
                "state": STATES[body["event"]], "submitted_at": stamp(),
                "commit_id": body.get("commit_id") or self.repo.sha(BRANCH),
                "author_association": "MEMBER",
                "html_url": f"https://github.com/{REPO}/pull/{PR}#pullrequestreview-{self.ids}"}
        self.reviews.append(made)
        self.asked = [name for name in self.asked if name != login]
        self.happened("pull_request_review", "submitted", login,
                      review={**made, "state": made["state"].lower()})
        return made

    def ask(self, login: str, body: dict) -> dict:
        for name in body.get("reviewers") or []:
            if name not in self.asked:
                self.asked.append(name)
                self.happened("pull_request", "review_requested", login,
                              requested_reviewer=self.user(name))
        return self.pull()

    def comment(self, login: str, body: dict, number: int) -> dict:
        self.ids += 1
        made = {"id": self.ids, "user": self.user(login), "body": body["body"],
                "created_at": stamp(), "updated_at": stamp(), "author_association": "MEMBER",
                "html_url": f"https://github.com/{REPO}/pull/{number}#issuecomment-{self.ids}"}
        self.comments[number].append(made)
        return made

    def status(self, login: str, body: dict, sha: str) -> dict:
        self.ids += 1
        made = {"id": self.ids, "state": body["state"], "context": body["context"],
                "description": body.get("description"), "target_url": body.get("target_url"),
                "creator": self.user(login), "created_at": stamp(), "updated_at": stamp()}
        self.statuses.setdefault(self.repo.sha(sha), []).insert(0, made)
        return made

    def combined(self, sha: str) -> dict:
        latest: dict[str, dict] = {}
        for made in self.statuses.get(self.repo.sha(sha), []):
            latest.setdefault(made["context"], made)
        states = {made["state"] for made in latest.values()}
        return {"sha": sha, "total_count": len(latest), "statuses": list(latest.values()),
                "state": ("failure" if states & {"failure", "error"} else
                          "success" if states == {"success"} else "pending")}

    def graphql(self, body: dict) -> dict:
        query = body.get("query") or ""
        if "closingIssuesReferences" in query:
            nodes = [{"number": ISSUE, "repository": {"nameWithOwner": REPO}}]
            return {"data": {"repository": {"pullRequest": {
                "closingIssuesReferences": {"nodes": nodes}}}}}
        raise LookupError("GraphQL")


# -- the routes: a read, then a write --------------------------------------------------------


def _tree(world: World, sha: str) -> dict:
    rows = []
    for line in world.repo.text("ls-tree", "-r", "-l", sha).splitlines():
        meta, name = line.split("\t", 1)
        mode, kind, oid, size = meta.split()
        rows.append({"path": name, "mode": mode, "type": kind, "sha": oid, "size": int(size)})
    return {"sha": sha, "truncated": False, "tree": rows}


def _one_review(world: World, number: str) -> dict:
    for made in world.reviews:
        if made["id"] == int(number):
            return made
    raise Refused(404, "Not Found")


def _pulls(world: World, asked: dict) -> list[dict]:
    shown = (world.is_open and asked.get("state", "open") != "closed"
             and asked.get("head", f"{OWNER}:{BRANCH}") == f"{OWNER}:{BRANCH}")
    return [world.pull()] if shown else []


# What a query may ask for, by the end of its path. Anything else has no answer here: one that
# ignored it would show what GitHub does not.
PAGING = {"per_page": r"[1-9]\d?|100", "page": r"[1-9]\d*"}
SELECTS = {"/pulls": {"state": "open|closed|all", "head": ".+", "direction": "asc|desc",
                      "sort": "created|updated|popularity|long-running"}}


def asked_for(path: str, query: str) -> dict:
    """The query's values by name."""
    known = {**PAGING, **SELECTS.get("/" + path.rsplit("/", 1)[-1], {}),
             **({"recursive": "1"} if "/git/trees/" in path else {})}
    asked = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
    if any(name not in known or not re.fullmatch(known[name], value) for name, value in asked.items()):
        raise LookupError(path)
    return asked


def paged(answer, asked: dict):
    """The page that was asked for, of an answer that is a list or holds one."""
    size = int(asked.get("per_page", 30))
    start = (int(asked.get("page", 1)) - 1) * size
    if isinstance(answer, list):
        return answer[start:start + size]
    return {name: held[start:start + size] if name in ("check_runs", "statuses") else held
            for name, held in answer.items()}


READS = [(re.compile(pattern + r"\Z"), answer) for pattern, answer in (
    (r"/repos/acme/widgets", lambda w, q: {
        "full_name": REPO, "name": NAME, "default_branch": "main", "private": False,
        "archived": False, "owner": {"login": OWNER, "type": "User"},
        "permissions": {"admin": False, "push": True, "pull": True}}),
    (r"/repos/acme/widgets/pulls", _pulls),
    (r"/repos/acme/widgets/pulls/7", lambda w, q: w.pull()),
    (r"/repos/acme/widgets/pulls/7/reviews", lambda w, q: w.reviews),
    (r"/repos/acme/widgets/pulls/7/reviews/(\d+)", lambda w, q, n: _one_review(w, n)),
    (r"/repos/acme/widgets/pulls/7/comments", lambda w, q: []),
    (r"/repos/acme/widgets/pulls/7/requested_reviewers", lambda w, q: {
        "users": [w.user(login) for login in w.asked], "teams": []}),
    (r"/repos/acme/widgets/pulls/7/files", lambda w, q: w.compare("main", BRANCH)["files"]),
    (r"/repos/acme/widgets/pulls/7/commits", lambda w, q: w.compare("main", BRANCH)["commits"]),
    (r"/repos/acme/widgets/issues", lambda w, q: [
        w.issue(number) for number in ((PR, ISSUE) if w.is_open else (ISSUE,))]),
    (r"/repos/acme/widgets/issues/([37])", lambda w, q, n: w.issue(int(n))),
    (r"/repos/acme/widgets/issues/([37])/comments", lambda w, q, n: w.comments[int(n)]),
    (r"/repos/acme/widgets/issues/([37])/(?:events|timeline)", lambda w, q, n: []),
    (r"/repos/acme/widgets/issues/([37])/labels", lambda w, q, n: w.issue(int(n))["labels"]),
    (r"/repos/acme/widgets/labels", lambda w, q: []),
    (r"/repos/acme/widgets/hooks", lambda w, q: [
        {"id": at, "name": "web", "active": True, "events": [event], "type": "Repository",
         "config": {"url": f"{HOOKS}/p/{seat}/webhooks/{route}", "content_type": "json"},
         "created_at": w.opened, "updated_at": w.opened, "last_response": {"code": 200}}
        for at, (event, (seat, route)) in enumerate(ROUTES.items(), 1)]),
    (r"/repos/acme/widgets/rulesets", lambda w, q: []),
    (r"/repos/acme/widgets/rules/branches/main", lambda w, q: []),
    (r"/repos/acme/widgets/git/ref/heads/(.+)", lambda w, q, name: {
        "ref": f"refs/heads/{name}", "object": {"type": "commit", "sha": w.repo.sha(name)}}),
    (r"/repos/acme/widgets/git/commits/(\w+)", lambda w, q, sha: w.repo.commit(sha)),
    (r"/repos/acme/widgets/git/trees/(\w+)", lambda w, q, sha: _tree(w, sha)),
    (r"/repos/acme/widgets/commits/(\w+)", lambda w, q, sha: w.shown_commit(sha)),
    (r"/repos/acme/widgets/commits/(\w+)/check-runs", lambda w, q, sha: {
        "total_count": 1, "check_runs": w.checks(sha)}),
    (r"/repos/acme/widgets/commits/(\w+)/status", lambda w, q, sha: w.combined(sha)),
    (r"/repos/acme/widgets/commits/(\w+)/statuses", lambda w, q, sha: w.statuses.get(sha, [])),
    (r"/repos/acme/widgets/compare/([\w-]+)\.\.\.([\w-]+)", lambda w, q, a, b: w.compare(a, b)),
)]
WRITES = [(method, re.compile(pattern + r"\Z"), change) for method, pattern, change in (
    ("POST", r"/repos/acme/widgets/pulls/7/reviews", World.review),
    ("POST", r"/repos/acme/widgets/pulls/7/requested_reviewers", World.ask),
    ("POST", r"/repos/acme/widgets/statuses/(\w+)", World.status),
    ("POST", r"/repos/acme/widgets/issues/([37])/comments",
     lambda w, login, body, n: w.comment(login, body, int(n))),
)]


def shape(path: str) -> str:
    """A request's path with the names that vary taken out, so equal requests count together."""
    path = path.split("?", 1)[0].replace(f"/repos/{REPO}", "/repos/{repo}")
    path = re.sub(r"/[0-9a-f]{40}(?=/|\Z)", "/{sha}", path)
    path = re.sub(r"/compare/.+", "/compare/{range}", path)
    return re.sub(r"/\d+(?=/|\Z)", "/{n}", path).replace(f"/{BRANCH}", "/{branch}")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server: "Server"

    def log_message(self, *_args):
        pass

    def answer(self, status: int, data, **headers: str) -> None:
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(raw)),
                            **{key.replace("_", "-"): value for key, value in headers.items()}}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def login(self) -> str:
        """Who the request's token is: ``dummy-<login>``, the only kind the loop has."""
        login = (self.headers.get("Authorization") or "").rpartition("dummy-")[2]
        if login not in LOGINS:
            raise Refused(401, "Bad credentials")
        return login

    def read(self, path: str, query: str) -> None:
        world, etag = self.server.world, None
        tarball = re.fullmatch(rf"/repos/{REPO}/tarball/(\w+)", path)
        if path == "/user":
            answer = world.user(self.login())
        elif tarball:
            self.login()
            return self.counted(302, b"", Location=f"https://{CODELOAD}/{REPO}/legacy.tar.gz/"
                                                   f"{tarball.group(1)}")
        else:
            self.login()
            asked = asked_for(path, query)
            for pattern, reader in READS:
                found = pattern.match(path)
                if found:
                    answer = paged(reader(world, asked, *found.groups()), asked)
                    break
            else:
                if not ABSENT.fullmatch(path):
                    raise LookupError(path)
                raise Refused(404, "Not Found")
            etag = f'W/"{hashlib.sha256(json.dumps(answer, sort_keys=True).encode()).hexdigest()}"'
        if etag and self.headers.get("If-None-Match") == etag:
            self.counted(304, b"", ETag=etag)
        else:
            self.counted(200, answer, **({"ETag": etag} if etag else {}))
        if answer and re.fullmatch(rf"/repos/{REPO}/pulls(/{PR})?", path):
            world.shown += world.is_open

    def write(self, method: str, path: str, body: dict) -> None:
        world, login = self.server.world, self.login()
        if path == "/graphql":
            return self.counted(200, world.graphql(body))
        for wanted, pattern, change in WRITES:
            found = pattern.match(path) if method == wanted else None
            if found:
                made = change(world, login, body, *found.groups())
                detail = body.get("event") or body.get("state") or ""
                world.writes.append(f"{login}: {method} {shape(path)} {detail}".strip())
                return self.counted(201, made)
        raise LookupError(path)

    def counted(self, status: int, data, **headers: str) -> None:
        """Answer, and count the request: its program, its shape and whether it was free."""
        _host, program, *timed = (self.headers.get("X-Efficiency") or f"{API} other").split()
        cost = "free" if status == 304 or self.path.split("?")[0] == "/rate_limit" else "spent"
        kind = "timed" if timed else cost
        self.server.world.calls[program, f"{self.command} {shape(self.path)}", kind] += 1
        self.answer(status, data, **headers)

    def handle_github(self) -> None:
        world = self.server.world
        path, _, query = self.path.partition("?")
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        host = (self.headers.get("X-Efficiency") or API).split()[0]
        with world.lock:
            try:
                if host == CODELOAD:       # not the API: it spends nothing, and is not counted
                    sha = path.rsplit("/", 1)[-1]
                    self.answer(200, world.repo.git(
                        "archive", "--format=tar.gz", f"--prefix={OWNER}-{NAME}-{sha[:7]}/", sha))
                elif self.command == "GET":
                    self.read(path, query)
                else:
                    self.write(self.command, path, json.loads(raw or b"{}"))
            except Refused as exc:
                self.counted(exc.status, {"message": str(exc)})
            except LookupError:
                world.unknown.append(f"{self.command} {self.path}")
                self.counted(404, {"message": "Not Found"})

    do_GET = do_PUT = do_PATCH = do_DELETE = handle_github

    def do_POST(self) -> None:
        if self.path == self.server.model_path:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.answer(200, self.server.model(request), Content_Type=(
                "text/event-stream" if request.get("stream") else "application/json"))
        else:
            self.handle_github()


class Server(http.server.ThreadingHTTPServer):
    """The scripted GitHub, and the scripted model on the one path the plugin's proxy calls."""

    daemon_threads = True

    def __init__(self, world: World, model, model_path: str):
        super().__init__(("127.0.0.1", 0), Handler)
        self.world, self.model, self.model_path = world, model, model_path
