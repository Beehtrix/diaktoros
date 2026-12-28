#!/usr/bin/env python3
"""What the loop costs to run, counted the same way for two versions (#3489).

    python3 tools/efficiency.py v0.8.0 v0.9.0            # the old version, then the new one
    python3 tools/efficiency.py v0.8.0 v0.9.0 --json
    python3 tools/efficiency.py v0.8.0                   # one version: a baseline

It runs the real gates, watchdog and worker of each version, exported from git, with a real
Hermes in the real sandbox. Two things are scripted: GitHub (``efficiency_github.py``) and what
the model answers. The database queries and GitHub requests are counted from outside the code
(``efficiency_probe.py``), and no function of the plugin is named, so a version may move or
rename anything and still be measured.

* **Full cycle:** a pull request opens, gets changes requested, is fixed and is approved, and
  the watchdog sweeps once.
* **Idle sweep:** a sweep of that approved pull request once nothing is left to do. It counts
  only when the sweep after it costs exactly the same.

A scenario that ends in the wrong state fails and prints no counts: a review that never ran must
not read as a saving. Needs Linux, bubblewrap and a Hermes install, and reads its commit into the
result. Nothing of the user's is read or written: the loop, its state and its home are temporary.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

import efficiency_github as github

ROOT = pathlib.Path(__file__).resolve().parents[1]
PARTS = ("efficiency.py", "efficiency_github.py", "efficiency_probe.py")
MODEL_PATH = "/v1/chat/completions"
SWEEP_EVERY = 900               # seconds between sweeps, as the watchdog's cron job runs
SETTLE_SWEEPS = 6               # sweeps allowed until two in a row cost the same
TURN_TIMEOUT = 300              # seconds for the work an event starts
GATES = {"pull_request": "gate_reviewer", "pull_request_review": "gate_fixer"}
# A row of the table: its name, then where its number is in a phase's counts.
ROWS = (("Database queries", ("queries", ("read", "write"))),
        ("  reads", ("queries", ("read",))),
        ("  writes", ("queries", ("write",))),
        ("Transaction statements", ("queries", ("transaction",))),
        ("Table set-up statements", ("queries", ("setup",))),
        ("GitHub calls that spend", ("github", ("spent",))),
        ("GitHub calls that are free", ("github", ("free",))),
        ("Git transfers", ("git", ("fetch", "push", "clone", "ls-remote", "other"))))
CLIENT = "python -m diaktoros.broker_client "
# What the model does in each turn: one command, then it says it is done.
FIRST_REVIEW = """cat > /work/review.md <<'END'
F1 [correctness]: greeting.py:2: `nme` is not defined, so `greet` always fails.

## Requirements
- Greets by the name given: not met, see F1

Not verified: nothing
END
""" + CLIENT + "review --verdict REQUEST_CHANGES --body-file /work/review.md"
FIX = """sed -i 's/nme/name/' /work/greeting.py
printf 'F1: the name is spelled as the argument is.\\n' > /work/answers.md
""" + CLIENT + "push --files greeting.py --message 'Greet by the name given' && " + (
    CLIENT + "request_review --answers-file /work/answers.md --findings F1=fixed")
FIXED = [("greeting.py", "@@ -1,2 +1,2 @@\n def greet(name):\n"
                         "-    return 'Hello ' + nme\n+    return 'Hello ' + name")]
SECOND_REVIEW = """cat > /work/review.md <<'END'
F1: fixed

## Requirements
- Greets by the name given: met, `return 'Hello ' + name` in greeting.py:2

Not verified: nothing
END
""" + CLIENT + "review --verdict APPROVE --body-file /work/review.md"
# The writes GitHub must have had by the end of the full cycle, each once.
CYCLE_WRITES = {
    "reviewer: POST /repos/{repo}/pulls/{n}/reviews REQUEST_CHANGES": 1,
    "fixer: POST /repos/{repo}/issues/{n}/comments": 1,
    "fixer: POST /repos/{repo}/pulls/{n}/requested_reviewers": 1,
    "reviewer: POST /repos/{repo}/pulls/{n}/reviews APPROVE": 1}


class Failed(Exception):
    """The scenario did not end as it must, so it has no counts."""


def kind_of(sql: str) -> str:
    """What a statement does: the ledger's own preparation (``setup``) is apart, since it is most
    of what a short process runs and says nothing about the work."""
    word = sql.split(None, 1)[0].upper() if sql.strip() else ""
    if word in ("PRAGMA", "CREATE", "ALTER", "DROP", "ANALYZE", "VACUUM") or "sqlite_master" in sql:
        return "setup"
    if word in ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "END"):
        return "transaction"
    return "read" if word in ("SELECT", "WITH", "VALUES", "EXPLAIN") else "write"


class Host:
    """One version of the plugin on a temporary host, and the counts of what it did."""

    def __init__(self, ref: str, root: pathlib.Path, hermes: pathlib.Path):
        self.root, self.home, self.plugin = root, root / "home", root / "plugin"
        self.home.mkdir(mode=0o700)
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", ref, "diaktoros", "scripts",
                                  "plugin.yaml", "__init__.py"], capture_output=True, check=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(self.plugin, filter="data")
        shutil.copy(ROOT / "tools" / "efficiency_probe.py", self.plugin / "sitecustomize.py")
        self.python = hermes / "venv" / "bin" / "python"
        self.world = github.World(root)
        self.script = ""                 # the command the model runs in the turn that comes
        self.output = ""                 # what that command printed
        self.asked = 0                   # turns the model was asked to do
        self.server = github.Server(self.world, self.model, MODEL_PATH)
        self.log = root / "counts.jsonl"
        self.settings(ahead=0)
        self.configure(hermes)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def settings(self, ahead: float) -> None:
        self.ahead = ahead
        (self.plugin / "efficiency.json").write_text(json.dumps({
            "log": str(self.log), "port": self.server.server_port, "ahead": ahead,
            "origin": f"{self.world.repo.served}/", "hosts": [github.API, github.CODELOAD, "127.0.0.1"]}))

    def configure(self, hermes: pathlib.Path) -> None:
        """A loop with a reviewer and a fixer that may push, everything else as it defaults."""
        tokens = {}
        for login in github.LOGINS:
            tokens[login] = str(self.root / f"{login}.token")
            self.private(self.root / f"{login}.token", f"dummy-{login}")
        loop = {"id": "widgets", "repo": github.REPO, "base": "main", "cap": 3,
                "host": github.HOOKS,
                "fixers": ["fixer"], "reviewers": ["reviewer"], "reviewer_seat": "reviewer",
                "seats": {"reviewer": {"profile": "reviewer", "route": "review", "login": "reviewer"},
                          "fixer": {"profile": "fixer", "route": "fix", "login": "fixer"}},
                "read_token": "reader", "tokens": tokens, "state_dir": str(self.home / "state"),
                "unattended_fixer_push": True, "merge_check": "on"}
        (self.home / "diaktoros.d").mkdir()
        self.private(self.home / "diaktoros.d" / "widgets.json", json.dumps(loop))
        routes = {}
        for event, (seat, route) in github.ROUTES.items():
            (self.home / "profiles" / seat).mkdir(parents=True)
            routes[route] = {"events": [event], "profile": seat, "script": f"{GATES[event]}.py",
                             "secret": "dummy-secret", "prompt": "", "skills": [],
                             "host": github.HOOKS, "deliver": "log"}
        self.private(self.home / "webhook_subscriptions.json", json.dumps(routes))
        self.private(self.root / "model.key", "dummy-model-key")
        python = pathlib.Path(os.readlink(self.python))
        self.private(self.home / "diaktoros-runtime.json", json.dumps({
            "source": str(hermes), "venv": str(hermes / "venv"), "runtime": str(python.parents[2]),
            "upstream": f"https://127.0.0.1:{self.server.server_port}{MODEL_PATH}",
            "key_file": str(self.root / "model.key"), "model": "scripted-model"}))

    @staticmethod
    def private(path: pathlib.Path, text: str) -> None:
        path.write_text(text)
        path.chmod(0o600)

    def model(self, request: dict) -> bytes:
        """The model's answer: the turn's command, then, once it has run, that it is done. A
        request that offers no tools is not a turn: some versions of Hermes ask for a title."""
        if not request.get("tools"):
            return json.dumps({"id": "scripted", "object": "chat.completion", "created": 1,
                               "model": "scripted-model", "choices": [{
                                   "index": 0, "finish_reason": "stop",
                                   "message": {"role": "assistant", "content": "Scripted"}}]}).encode()
        ran = [message for message in request.get("messages", []) if message.get("role") == "tool"]
        if ran:
            self.output = str(ran[-1].get("content"))
            delta, finish = {"role": "assistant", "content": "Done."}, "stop"
        else:
            self.asked += 1
            call = {"index": 0, "id": f"call-{self.asked}", "type": "function", "function": {
                "name": "terminal", "arguments": json.dumps({"command": self.script})}}
            delta, finish = {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
        chunk = {"id": "scripted", "object": "chat.completion.chunk", "created": 1,
                 "model": "scripted-model"}
        lines = [{**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                 {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}]
        return "".join(f"data: {json.dumps(line)}\n\n" for line in lines).encode() + b"data: [DONE]\n\n"

    # -- running it -------------------------------------------------------------------------

    def run(self, script: str, stdin: str = "") -> str:
        """Run one of the plugin's scripts as Hermes does, then wait for the work it started."""
        env = {"HOME": str(self.home), "HERMES_HOME": str(self.home), "PATH": "/usr/bin:/bin",
               "PYTHONPATH": str(self.plugin), "PYTHONDONTWRITEBYTECODE": "1",
               "TMPDIR": tempfile.gettempdir()}
        done = subprocess.run([str(self.python), str(self.plugin / "scripts" / f"{script}.py")],
                              input=stdin, capture_output=True, text=True, env=env, cwd=self.root,
                              timeout=TURN_TIMEOUT, check=False)
        self.settle()
        if done.returncode:
            raise Failed(f"{script} exited {done.returncode}: {done.stderr.strip()[-600:]}")
        return done.stdout.strip() + done.stderr

    def alive(self) -> list[int]:
        """The processes working for this host: each names its folder on its command line."""
        found, marker = [], os.fsencode(str(self.root))
        for entry in pathlib.Path("/proc").iterdir():
            if entry.name.isdigit() and int(entry.name) != os.getpid():
                try:
                    if marker in (entry / "cmdline").read_bytes():
                        found.append(int(entry.name))
                except OSError:
                    continue
        return found

    def settle(self) -> None:
        until = time.monotonic() + TURN_TIMEOUT
        while self.alive():
            if time.monotonic() > until:
                self.stop()
                raise Failed(f"work still running after {TURN_TIMEOUT} seconds")
            time.sleep(0.1)

    def stop(self) -> None:
        for pid in self.alive():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def close(self) -> None:
        self.stop()
        self.server.shutdown()
        self.server.server_close()

    def deliver(self, script: str) -> None:
        """Hand GitHub's oldest webhook to its gate, with ``script`` as the model's next turn."""
        self.script = script
        if not self.world.events:
            raise Failed("GitHub has no webhook to send: the step before this one did nothing")
        event, payload = self.world.events.pop(0)
        self.said = self.run(GATES[event], json.dumps(payload))

    def expect(self, what: str, found, wanted) -> None:
        if found != wanted:
            errors = [error for *_, error in self.ledger("seat, state, error") if error]
            raise Failed(f"{what}: expected {wanted}, found {found}. The runs' errors: "
                         f"{errors or 'none'}. The model's last command printed: "
                         f"{self.output[-600:] or 'nothing'}")

    def runs(self) -> list[tuple]:
        """Each run's seat and state."""
        return sorted(self.ledger("seat, state"))

    def ledger(self, columns: str) -> list[tuple]:
        """``columns`` of every run; none when there is no ledger, or it does not have them."""
        path = self.home / "state" / "diaktoros-runs.sqlite"
        if not path.exists():
            return []
        try:
            with contextlib.closing(sqlite3.connect(path)) as ledger:
                return ledger.execute(f"SELECT {columns} FROM runs").fetchall()
        except sqlite3.Error:
            return []

    # -- counting ---------------------------------------------------------------------------

    def counts(self) -> dict:
        """What was counted since the last call, by program. Two runs of a version differ in
        nothing but ``timer``: how often it fires is how long the turns took."""
        queries: dict = collections.defaultdict(collections.Counter)
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.write_text("")
        statements: collections.Counter = collections.Counter()
        git: dict = collections.defaultdict(collections.Counter)
        timer: dict = {"beats": 0, "statements": collections.Counter()}
        for program, kind, what, timed in map(json.loads, lines):
            if kind == "beat":
                timer["beats"] += 1
            elif kind == "sql" and timed:
                timer["statements"][f"{program}: {what}"] += 1
            elif kind == "sql":
                kind = kind_of(what)
                queries[program][kind] += 1
                statements[f"{program} {kind}: {what}"] += 1
            elif kind == "git":
                git[program][what] += 1
            else:
                self.world.unknown.append(f"a connection to {what}")
        timer["statements"] = dict(sorted(timer["statements"].items()))
        with self.world.lock:
            calls, self.world.calls = self.world.calls, collections.Counter()
        requests: dict = collections.defaultdict(lambda: collections.defaultdict(dict))
        for (program, request, kind), number in sorted(calls.items()):
            requests[program][request][kind] = number
        if self.world.unknown:
            raise Failed("asked for something the scripted GitHub has no answer for: "
                         + ", ".join(sorted(set(self.world.unknown))))
        return {"queries": {name: dict(sorted(found.items())) for name, found in sorted(queries.items())},
                "github": {name: dict(found) for name, found in sorted(requests.items())},
                "git": {name: dict(found) for name, found in sorted(git.items())},
                "statements": dict(sorted(statements.items())), "timer": timer}


def sweep(host: Host, quiet: bool = True) -> dict:
    """One sweep, ``SWEEP_EVERY`` after the last, and what it cost."""
    host.settings(ahead=host.ahead + SWEEP_EVERY)
    shown = host.world.shown
    host.said = host.run("watchdog")
    if host.said and quiet:
        raise Failed(f"the watchdog reported a problem: {host.said[-600:]}")
    cost = host.counts()
    if host.world.is_open and host.world.shown == shown:
        raise Failed("the sweep never read the pull request: it did not do its work")
    return cost


def steady_sweep(host: Host, quiet: bool = True) -> dict:
    """The first sweep that says nothing and whose cost the next one repeats exactly."""
    before = None
    for _ in range(SETTLE_SWEEPS):
        now = sweep(host, quiet)
        cost = {section: found for section, found in now.items() if section != "timer"}
        if cost == before and not host.said:
            return now
        before = cost
    raise Failed(f"no two sweeps in a row cost the same in {SETTLE_SWEEPS}: {host.said[-600:]}")


def set_up(host: Host) -> None:
    """Sweep the new host until it has nothing left to install or say, before the clock reads
    now. None of it is counted: a host is set up once."""
    host.settings(ahead=-(SETTLE_SWEEPS + 1) * SWEEP_EVERY)
    steady_sweep(host, quiet=False)
    host.settings(ahead=0)


def full_cycle(host: Host) -> dict:
    """A pull request from opened to approved, then one sweep. Counted by phase."""
    world, phases = host.world, {}
    world.open("fixer")
    host.deliver(FIRST_REVIEW)
    host.expect("reviews after the first turn", [made["state"] for made in world.reviews],
                ["CHANGES_REQUESTED"])
    phases["first review"] = host.counts()
    before = world.repo.sha(github.BRANCH)
    host.deliver(FIX)
    after = world.repo.sha(github.BRANCH)
    host.expect("the commit the fix was made on", world.repo.commit(after)["parents"],
                [{"sha": before}])
    host.expect("the fix that was pushed", [(changed["filename"], changed["patch"]) for changed in
                                            world.repo.files(before, after)], FIXED)
    phases["fix"] = host.counts()
    host.deliver(SECOND_REVIEW)
    host.expect("reviews after the third turn",
                [(made["state"], made["commit_id"]) for made in world.reviews],
                [("CHANGES_REQUESTED", before), ("APPROVED", after)])
    phases["second review"] = host.counts()
    host.deliver("")                              # the approval, which asks nothing of the fixer
    host.expect("webhooks left", world.events, [])
    phases["approval"] = host.counts()
    phases["sweep"] = sweep(host)
    host.expect("turns", host.asked, 3)
    writes = collections.Counter(write for write in world.writes if "/statuses/" not in write)
    host.expect("writes on GitHub", dict(writes), CYCLE_WRITES)
    host.expect("the merge check", world.combined(after)["state"], "success")
    host.expect("the ledger's runs", host.runs(), [("fixer", "succeeded"), ("reviewer", "succeeded"),
                                                   ("reviewer", "succeeded")])
    return phases


def idle_sweep(host: Host) -> dict:
    """A sweep of the approved pull request, with nothing to do."""
    writes = list(host.world.writes)
    cost = steady_sweep(host)
    host.expect("turns after the idle sweeps", host.asked, 3)
    host.expect("writes after the idle sweeps", host.world.writes, writes)
    return {"sweep": cost}


SCENARIOS = (("Full cycle", full_cycle), ("Idle sweep", idle_sweep))


def commit_of(ref: str, where: pathlib.Path) -> str:
    done = subprocess.run(["git", "-C", str(where), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
                          capture_output=True, text=True, check=False)
    if done.returncode:
        raise Failed(f"{ref} is not a commit in {where}")
    return done.stdout.strip()


def measure(ref: str, hermes: pathlib.Path) -> dict:
    """Every scenario of one version, each phase with its raw counts."""
    commit = commit_of(ref, ROOT)
    with tempfile.TemporaryDirectory(prefix="efficiency-", ignore_cleanup_errors=True) as folder:
        host = Host(commit, pathlib.Path(folder), hermes)
        try:
            set_up(host)
            scenarios = {name: scenario(host) for name, scenario in SCENARIOS}
        except Failed as exc:
            raise Failed(f"{ref}: {exc}") from exc
        finally:
            host.close()
    return {"name": ref, "commit": commit, "scenarios": scenarios}


def total(phases: dict, section: str, kinds: tuple) -> int:
    """The counts of ``kinds`` over every phase and program."""
    found = 0
    for phase in phases.values():
        for counted in phase[section].values():
            for kinds_of in (counted.values() if section == "github" else (counted,)):
                found += sum(kinds_of.get(kind, 0) for kind in kinds)
    return found


def per_beat(phases: dict) -> float:
    """Statements each time a timer fires while a turn runs. How often it fires depends on the
    machine, so the total is in no row."""
    beats = sum(phase["timer"]["beats"] for phase in phases.values())
    ran = sum(sum(phase["timer"]["statements"].values()) for phase in phases.values())
    return round(ran / beats, 1) if beats else 0


def figures(phases: dict) -> dict:
    return {**{name: total(phases, *where) for name, where in ROWS},
            "Statements per timer beat": per_beat(phases)}


def details(phases: dict) -> collections.Counter:
    """Each request and statement with how often it ran, for what changed between versions."""
    found: collections.Counter = collections.Counter()
    for phase in phases.values():
        for program, requests in phase["github"].items():
            for request, kinds in requests.items():
                for kind, number in kinds.items():
                    found[f"{program} {request} ({kind})"] += number
        for statement, number in phase["statements"].items():
            found[statement] += number
    return found


def table(heads: list[str], rows: list[tuple]) -> list[str]:
    widths = [max(len(str(row[at])) for row in [heads, *rows]) for at in range(len(heads))]
    return ["  ".join(str(cell).ljust(width) if at == 0 else str(cell).rjust(width)
                      for at, (cell, width) in enumerate(zip(row, widths, strict=True))).rstrip()
            for row in [heads, *rows]]


def compared(old: dict, new: dict, limit: int) -> list[str]:
    """One scenario of two versions: its figures side by side, then what is behind them."""
    before, after = figures(old), figures(new)
    lines = table(["", "old", "new", "change"], [
        (name, before[name], after[name], f"{round(after[name] - before[name], 1):+}"
         if after[name] != before[name] else "0") for name in before])
    moved = collections.Counter(details(new))
    moved.subtract(details(old))
    changes = sorted(((number, what) for what, number in moved.items() if number),
                     key=lambda item: (-abs(item[0]), item[1]))
    if changes:
        lines += ["", "What changed:"] + [f"  {number:+}  {what[:150]}" for number, what in changes[:limit]]
        if len(changes) > limit:
            lines.append(f"  and {len(changes) - limit} more (--json has them all)")
    return lines


def text_of(result: dict, limit: int = 15) -> str:
    versions = result["versions"]
    lines = [f"{at}: {version['name']} ({version['commit'][:8]})"
             for at, version in zip(("old", "new") if len(versions) > 1 else ("version",),
                                    versions, strict=True)]
    lines += [f"Hermes: {result['hermes'][:8]}", f"script: {result['script'][:12]}"]
    for name, _ in SCENARIOS:
        lines += ["", f"## {name}", ""]
        phases = [version["scenarios"][name] for version in versions]
        if len(phases) > 1:
            lines += compared(*phases, limit)
            continue
        shown = {phase: figures({phase: found}) for phase, found in phases[0].items()}
        if len(shown) > 1:
            shown["total"] = figures(phases[0])
        lines += table(["", *shown], [(row, *(found[row] for found in shown.values()))
                                      for row in figures(phases[0])])
    return "\n".join(lines)


def script_revision() -> str:
    """What identifies the script that measured: a digest of its three files."""
    digest = hashlib.sha256()
    for name in PARTS:
        digest.update((ROOT / "tools" / name).read_bytes())
    return digest.hexdigest()


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("versions", nargs="+", metavar="VERSION",
                        help="one commit, tag or branch for a baseline, or the old and the new one")
    parser.add_argument("--hermes", type=pathlib.Path,
                        default=pathlib.Path.home() / ".hermes" / "hermes-agent",
                        help="the Hermes checkout both versions run with (default: the installed one)")
    parser.add_argument("--json", action="store_true", help="the raw counts, as JSON")
    args = parser.parse_args(argv)
    if len(args.versions) > 2:
        parser.error("compares two versions at most")
    try:
        if not shutil.which("bwrap") or not (args.hermes / "venv" / "bin" / "python").exists():
            raise Failed(f"needs bubblewrap and a Hermes install (looked in {args.hermes})")
        result = {"script": script_revision(), "hermes": commit_of("HEAD", args.hermes),
                  "versions": [measure(ref, args.hermes) for ref in args.versions]}
    except Failed as exc:
        print(f"efficiency: nothing counted: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2) if args.json else text_of(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
