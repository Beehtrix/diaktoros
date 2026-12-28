"""What ``tools/efficiency.py`` puts inside the version it measures, as its ``sitecustomize.py``.

Python loads that file in every host process the plugin starts, since the plugin's root is on
their path. It counts at the edges of the standard library (``sqlite3``, ``http.client``,
``subprocess``) and names nothing in the plugin, so one script measures versions whose code has
nothing in common. It changes three things, all outside the plugin:

* an HTTPS connection goes to the scripted GitHub, and a host nobody answers for is refused;
* git's ``https://github.com/`` is a local repository;
* the clock may run ahead, so sweeps are 15 minutes apart without waiting for them.

``efficiency.json`` beside it says where the scripted GitHub is and where the counts go.
"""
import datetime
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time

SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "efficiency.json")
GITHUB = "https://github.com/"
# On a timer: what a thread does after a wait that ran out, until it waits again. How often it
# happens depends on how long the turn took, so it is counted apart (``timed``).
_THREAD = threading.local()
# SQLite hands over a statement with the comments written before it.
COMMENTS = re.compile(r"\A(?:\s*--[^\n]*(?:\n|\Z))+")
# The values in a statement, which are in it when SQLite hands it over.
VALUES = re.compile(r"'(?:[^']|'')*'|\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b")


def program(argv: list) -> str:
    """Which of the plugin's programs this is: a script by its name, a module run with ``-m`` as
    ``worker`` (the host starts no other)."""
    for word in argv[1:]:
        if word == "-m":
            return "worker"
        if word.endswith(".py"):
            return os.path.basename(word)[:-3]
        if not word.startswith("-"):
            break
    return "other"


def record(out: int, kind: str, what: str) -> None:
    """One line of the log. A single ``write`` to a file opened for append, so processes that
    write at once cannot mix their lines. The first of a timer's round is a ``beat`` too."""
    lines = [[PROGRAM, kind, what, timed()]]
    if timed() and not _THREAD.seen:
        _THREAD.seen = True
        lines.insert(0, [PROGRAM, "beat", "", True])
    os.write(out, "".join(json.dumps(line) + "\n" for line in lines).encode())


def timed() -> bool:
    return getattr(_THREAD, "timed", False)


def shape(sql: str) -> str:
    """A statement without its comments and values, so the same one reads the same each time. The
    values go before it is cut: a longer one must not move where the cut falls."""
    return " ".join(VALUES.sub("?", COMMENTS.sub("", sql)).split())[:400]


def count_queries(out: int) -> None:
    real = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(lambda sql: record(out, "sql", shape(sql)))
        return connection
    sqlite3.connect = sqlite3.dbapi2.connect = connect


def mark_timers() -> None:
    real = threading.Event.wait

    def wait(self, timeout=None):
        _THREAD.timed = False
        done = real(self, timeout)
        _THREAD.seen = False
        _THREAD.timed = not done and threading.current_thread() is not threading.main_thread()
        return done
    threading.Event.wait = wait


def redirect_https(out: int, port: int, hosts: list) -> None:
    def connect(self):
        if self.host not in hosts:
            record(out, "refused", str(self.host))
            raise OSError(f"the efficiency script has no {self.host}")
        self.sock = socket.create_connection(("127.0.0.1", port), self.timeout)

    def endheaders(self, *args, **kwargs):
        if isinstance(self, http.client.HTTPSConnection):
            late = "timed" if timed() else ""
            self.putheader("X-Efficiency", f"{self.host} {PROGRAM} {late}".strip())
        return real(self, *args, **kwargs)
    real = http.client.HTTPConnection.endheaders
    http.client.HTTPSConnection.connect = connect
    http.client.HTTPConnection.endheaders = endheaders


def redirect_git(out: int, origin: str) -> None:
    real = subprocess.Popen.__init__

    def start(self, args, *rest, **kwargs):
        words = [os.fsdecode(word) for word in args] if isinstance(args, (list, tuple)) else []
        if words and os.path.basename(words[0]) == "git":
            env = dict(os.environ if kwargs.get("env") is None else kwargs["env"])
            at = int(env.get("GIT_CONFIG_COUNT", "0"))
            for key, value in ((f"url.file://{origin}.insteadOf", GITHUB),
                               ("protocol.file.allow", "always")):
                env[f"GIT_CONFIG_KEY_{at}"], env[f"GIT_CONFIG_VALUE_{at}"] = key, value
                at += 1
            env["GIT_CONFIG_COUNT"] = str(at)
            kwargs["env"] = env
            if any(word.startswith(GITHUB) for word in words):
                verbs = [word for word in words if word in ("fetch", "push", "clone", "ls-remote")]
                record(out, "git", verbs[0] if verbs else "other")
        return real(self, args, *rest, **kwargs)
    subprocess.Popen.__init__ = start


def move_clock(ahead: float) -> None:
    """The time of day, ``ahead`` seconds from now. The monotonic clock is left alone: it times
    waits, and nothing waits longer for the date."""
    seconds, nanoseconds, real_datetime = time.time, time.time_ns, datetime.datetime
    delta = datetime.timedelta(seconds=ahead)

    class Ahead(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + delta

        @classmethod
        def utcnow(cls):
            return super().now(datetime.timezone.utc).replace(tzinfo=None) + delta

    def at(function):
        return lambda when=None: function(seconds() + ahead if when is None else when)
    strftime, local = time.strftime, time.localtime
    time.strftime = lambda form, when=None: strftime(
        form, local(seconds() + ahead) if when is None else when)
    time.gmtime, time.localtime, time.ctime = map(at, (time.gmtime, time.localtime, time.ctime))
    time.time = lambda: seconds() + ahead
    time.time_ns = lambda: nanoseconds() + int(ahead * 1e9)
    datetime.datetime = Ahead


def install(settings: dict) -> None:
    out = os.open(settings["log"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    count_queries(out)
    mark_timers()
    redirect_https(out, settings["port"], settings["hosts"])
    redirect_git(out, settings["origin"])
    if settings.get("ahead"):
        move_clock(settings["ahead"])


PROGRAM = program(getattr(sys, "orig_argv", sys.argv))
if __name__ == "sitecustomize":
    with open(SETTINGS, encoding="utf-8") as handle:
        install(json.load(handle))
