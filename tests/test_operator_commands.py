"""#3569: every ``run_supervisor`` command printed for the operator runs as printed.

They said ``python -m diaktoros.run_supervisor reconcile DB <run>``: the module is not importable
outside the plugin's folder, and ``DB`` is no ledger. Each test here takes the text from the entry
point that prints it (``notify``, ``status``, ``explain``, ``retry``, ``selftest``) and pastes its
commands into a shell in another directory, with no ``PYTHONPATH`` or ``HERMES_HOME`` set.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desktop_retry as tdr  # noqa: E402
from diaktoros import desktop_api, explain_ruling, selftest  # noqa: E402
from diaktoros.cli import operations  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUOTED = re.compile(r"`([^`]*diaktoros\.run_supervisor[^`]*)`")


class Printed(tdr.Fixture):
    def commands(self, text: str, operation: str) -> list[str]:
        """The printed ``operation`` commands in ``text``, each once."""
        found = [c for c in dict.fromkeys(QUOTED.findall(text))
                 if f"diaktoros.run_supervisor {operation} " in c]
        self.assertTrue(found, text)
        return found

    def paste(self, command: str) -> str:
        """Run ``command`` in a shell outside the plugin, its REASON filled in; its stdout."""
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "HERMES_HOME")}
        done = subprocess.run(["sh", "-c", command.replace("REASON", "checked")], cwd="/", env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, f"{command}\n{done.stderr[-800:]}")
        return done.stdout.strip()

    def settles(self, text: str, run: str) -> None:
        """The one ``reconcile`` command in ``text`` names ``run`` and settles it."""
        (command,) = self.commands(text, "reconcile")
        self.assertEqual(self.paste(command), "reconciled")
        self.assertEqual(self.state_of(run)["state"], "failed")

    def uncertain(self) -> str:
        return self.row("uncertain", error="worker lost", pid=None, launch_intent="gone")["id"]

    def printed(self, call, *args) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            call(*args)
        return out.getvalue()


class Notices(Printed):
    def test_the_uncertain_notice_commands_run(self):
        run, sent = self.uncertain(), []
        self.assertEqual(self.sup.notify(sent.append), 1)
        (status,) = self.commands(sent[0], "status")
        self.assertEqual([row["id"] for row in json.loads(self.paste(status))], [run])
        self.settles(sent[0], run)

    def test_the_failed_notice_retry_command_runs(self):
        run, sent = self.row("failed", error="x")["id"], []
        self.assertEqual(self.sup.notify(sent.append), 1)
        (retry,) = self.commands(sent[0], "retry")
        self.assertIn("rearmed", self.paste(retry))
        self.assertEqual(self.state_of(run)["state"], "pending")

    def test_the_stall_notice_command_runs(self):
        run, sent = self.uncertain(), []
        self.sup.notify(sent.append)
        with ledger.connect(self.db) as con:
            ago = time.time() - 4 * 86400
            con.execute("UPDATE runs SET updated=?", (ago,))
            con.execute("UPDATE operator_notices SET delivered=?", (ago,))
        self.assertEqual(self.sup.notify(sent.append), 1)
        self.assertIn("still uncertain after 4d", sent[1])
        self.settles(sent[1], run)

    def test_the_truncated_ruling_notice_command_prints_that_ruling(self):
        run = self.row("done", seat="adjudicator")["id"]
        self.ruling(run)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE rulings SET body=?", ("long " * 400,))
        text = self.sup._ruling_message(self.sup.rulings(run_id=run)[0])
        (command,) = self.commands(text, "rulings")
        (ruling,) = json.loads(self.paste(command))
        self.assertEqual(ruling["body"], "long " * 400)


class Reports(Printed):
    def test_status_and_explain_commands_run(self):
        run = self.uncertain()
        listed = self.printed(operations._print_ledger_runs, self.loop, None, "  ", 10)
        report = {"blockers": [], "head": tdr.HEAD, "next": {"action": "wait"}}
        held = self.printed(operations._print_held, self.loop, 356, report)
        self.assertEqual(self.commands(held, "reconcile"), self.commands(listed, "reconcile"))
        self.settles(held, run)

    def test_the_retry_refusal_command_is_whole_and_runs(self):
        run = self.uncertain()
        args = types.SimpleNamespace(loop="widgets", pr=356, seat="reviewer")
        self.settles(self.printed(operations.cmd_retry, args), run)

    def test_explains_unposted_ruling_command_runs(self):
        self.ruling(self.row("done", seat="adjudicator")["id"])
        case = types.SimpleNamespace(loop=self.loop, number=356, head=tdr.HEAD, marker=None)
        with mock.patch.object(explain_ruling, "record", return_value={"comment": "none"}):
            text = explain_ruling.comment_words(case)
        (command,) = self.commands(text, "rulings")
        self.assertEqual(len(json.loads(self.paste(command))), 1)

    def test_selftests_status_command_runs(self):
        self.uncertain()
        out = io.StringIO()
        selftest._ledger_attention(selftest.Report(out=out), "supervisor", self.loop, self.db,
                                   self.sup.attention(tdr.REPO), 1)
        (command,) = self.commands(out.getvalue(), "status")
        self.assertEqual(len(json.loads(self.paste(command))), 1)

    def test_the_desktop_page_names_no_host_path(self):
        self.uncertain()
        pages = [json.dumps(desktop_api.pr_view("widgets", 356))]
        with self.assertRaises(desktop_api.Conflict) as refused:
            self.retry()
        pages.append(str(refused.exception))
        for page in pages:
            self.assertIn("the reconcile command `hermes dk status` prints", page)
            for path in (str(self.home), str(ROOT), sys.executable):
                self.assertNotIn(path, page)


class Command(Printed):
    def test_macos_commands_carry_the_native_acknowledgement(self):
        from diaktoros import operator_commands
        run = self.uncertain()
        mac = mock.Mock(platform="darwin", executable=sys.executable)
        sent = []
        with mock.patch.object(operator_commands, "sys", mac):
            self.sup.notify(sent.append)
        (command,) = self.commands(sent[0], "reconcile")
        self.assertTrue(command.endswith(" --acknowledge-native-descendants-stopped"), command)
        self.assertIn("also stop its native processes", sent[0])
        self.assertIn(run, command)

    def test_no_other_code_spells_the_command_out(self):
        """A string that prints ``python -m diaktoros.run_supervisor`` belongs in
        ``operator_commands``; docstrings are not printed."""
        found = []
        for path in sorted([*(ROOT / "diaktoros").rglob("*.py"), *(ROOT / "scripts").glob("*.py")]):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
            found += [f"{path.relative_to(ROOT)}:{node.lineno}" for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)
                      and id(node) not in docs
                      and re.search(r"diaktoros\.run_supervisor \w", node.value)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
