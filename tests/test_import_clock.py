"""A test module that reads the clock when it is imported passes hours later too (#3518).

A suite can take over an hour, and unittest imports every module before it runs the first test. An
item dated at import is then older than the test that reads it thinks: two tests that build "an hour
old" issues at import failed in every such run, and passed alone. So the clock is read when a test
runs. A module that reads it at import is found here and fails, unless ``KEPT`` says why it may;
then it is run again with the clock moved ahead after its import.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import functools
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
AHEAD_S = 9000
# The modules that may read the clock at import, and why. Each is run with the clock moved ahead.
KEPT = {"test_fix_reply": "TURN is the one start its times count from; what they date is built in a test"}
CLOCK = {"time.time", "datetime.now", "datetime.datetime.now", "datetime.utcnow", "datetime.datetime.utcnow"}
LATER = f"""
import io, sys, time, unittest
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/.."]
import _home_guard
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[2])
real = time.time
time.time = lambda: real() + {AHEAD_S}
done = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
print("ran", done.testsRun, "failed", [str(test) for test, _why in done.failures + done.errors])
"""


def _dotted(node) -> str:
    """``a.b.c`` as written, or "" for a call on anything but a name."""
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def _calls(node, inside: bool) -> set:
    """The names called under ``node``; not in a function's body unless ``inside``."""
    found, todo = set(), [node]
    while todo:
        for child in ast.iter_child_nodes(todo.pop()):
            if inside or not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                todo.append(child)
                if isinstance(child, ast.Call):
                    found.add(_dotted(child.func))
    return found


def _script(node) -> bool:
    """An ``if __name__ == "__main__":`` block, which no import runs."""
    return isinstance(node, ast.If) and "__name__" in ast.unparse(node.test)


def _readers(tree) -> set:
    """A module's own functions that read the clock, by themselves or through one another."""
    called = {node.name: _calls(node, True) for node in tree.body if isinstance(node, ast.FunctionDef)}
    found: set = set()
    while more := {name for name, names in called.items() if name not in found and names & (CLOCK | found)}:
        found |= more
    return found


@functools.cache
def at_import(directory: pathlib.Path) -> dict:
    """The test modules of ``directory`` whose import reads the clock, and the first line that does."""
    trees = {path.stem: ast.parse(path.read_text(encoding="utf-8")) for path in directory.glob("*.py")}
    readers = {name: _readers(tree) for name, tree in trees.items()}
    found = {}
    for name, tree in sorted(trees.items()):
        hot = CLOCK | readers[name]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                hot |= {f"{a.asname or a.name}.{fn}" for a in node.names for fn in readers.get(a.name, ())}
            elif isinstance(node, ast.ImportFrom):
                hot |= {a.asname or a.name for a in node.names if a.name in readers.get(node.module, ())}
        lines = [node.lineno for node in tree.body if not _script(node) and hot & _calls(ast.Module([node], []), False)]
        if lines and name.startswith("test_"):
            found[name] = lines[0]
    return found


def later(directory: pathlib.Path, name: str) -> str:
    """What the module's tests say when they run ``AHEAD_S`` after its import."""
    done = subprocess.run([sys.executable, "-c", LATER, str(directory), name], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=300, cwd=HERE.parent)
    said = done.stdout.strip().splitlines()
    return said[-1] if said else f"exit {done.returncode}: {done.stderr[-500:]}"


class ImportClock(unittest.TestCase):
    def test_no_module_reads_the_clock_at_import_but_the_ones_that_say_why(self):
        self.assertEqual({f"{name}.py:{line}" for name, line in at_import(HERE).items() if name not in KEPT},
                         set(), "read the clock when a test runs (#3518)")
        self.assertEqual(set(KEPT) - set(at_import(HERE)), set(), "no longer needed in KEPT")

    def test_those_pass_hours_later(self):
        for name in KEPT:
            with self.subTest(name):
                self.assertRegex(later(HERE, name), r"^ran [1-9]\d* failed \[\]$")

    def test_the_listings_that_failed_are_built_when_a_test_runs(self):
        for name in ("test_triage_sweep_resume", "test_triage_sweep_progress"):
            with self.subTest(name):
                self.assertNotIn(name, at_import(HERE))
                self.assertRegex(later(HERE, name), r"^ran [1-9]\d* failed \[\]$")

    def test_what_it_finds_and_that_a_stale_item_fails(self):
        # The fault itself, small: an item an hour old at import, and a test that says so.
        helper = "import time\ndef iso(age):\n    return time.time() - age\ndef issue(age):\n    return iso(age)\n"
        case = ("import time, unittest\nimport helper as h\n{at_import}\n"
                "class T(unittest.TestCase):\n    def test_age(self):\n        item = {in_test}\n"
                "        self.assertLess(time.time() - item, 3700)\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, text in (("helper.py", helper), ("_home_guard.py", ""),
                               ("test_stale.py", case.format(at_import="ITEM = h.issue(3600)", in_test="ITEM")),
                               ("test_listed.py", case.format(at_import="ITEMS = [h.issue(3600) for _ in 'ab']",
                                                              in_test="ITEMS[0]")),
                               ("test_fresh.py", case.format(at_import="MAKE = lambda: h.issue(3600)",
                                                             in_test="MAKE()")
                                + 'if __name__ == "__main__":\n    print(time.time())\n')):
                (root / name).write_text(text)
            self.assertEqual(at_import(root), {"test_stale": 3, "test_listed": 3})
            for name, failed in (("test_stale", 1), ("test_listed", 1), ("test_fresh", 0)):
                said = later(root, name)
                self.assertEqual(len(re.findall(r"test_age", said)), 2 * failed, said)


if __name__ == "__main__":
    unittest.main()
