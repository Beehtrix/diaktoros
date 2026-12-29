"""One name, several check runs: which one speaks for it, and when the view is whole (#3525, #3526),
and whose annotations are read when they can't all be (#3533).

GitHub's check-run names are unique only within a workflow. ``ci.read`` kept the newest run of a
name, so a job that passed in one workflow hid the same-named job that failed in another.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import itertools
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import ci, gh  # noqa: E402

REPO, HEAD = "acme/widgets", "a" * 40
LOOP = {"repo": REPO, "read_token": "reader"}
SHUTDOWN = [{"message": "The runner has received a shutdown signal."}]


def run(id, conclusion="success", suite=1, name="test", status="completed", actions=True, app=1):
    where = f"https://github.com/{REPO}/actions/runs/{suite}00/job/{id}" if actions else "https://ci.example/9"
    return {"id": id, "name": name, "status": status, "conclusion": conclusion, "html_url": where,
            "check_suite": {"id": suite}, "app": {"id": app}}


class GitHub:
    """Pages of check runs, and which workflow each Actions run (``<suite>00``) belongs to."""

    def __init__(self, *pages, totals=None, workflows=None, notes=None):
        self.pages, self.workflows, self.notes = pages, workflows or {}, notes or {}
        self.totals = totals or [sum(map(len, pages))] * len(pages)
        self.workflow_reads, self.annotated = [], []

    def __call__(self, loop, path, method="GET", body=None, login=None):
        assert (method, login) == ("GET", "reader")
        if "/annotations" in path:
            self.annotated.append(int(path.split("/check-runs/")[1].split("/")[0]))
            return self.notes.get(self.annotated[-1], [])
        if "/check-runs" in path:
            page = int(path.split("&page=")[1]) - 1
            found = self.pages[page] if page < len(self.pages) else []
            total = self.totals[min(page, len(self.totals) - 1)]
            return {"check_runs": found, **({} if total is None else {"total_count": total})}
        if "/actions/runs/" in path:
            suite = int(path.rsplit("/", 1)[1]) // 100
            self.workflow_reads.append(suite)
            return {"workflow_id": self.workflows[suite]} if suite in self.workflows else None
        return {"state": "success", "statuses": []}


def read(*pages, loop=LOOP, **kw):
    github = GitHub(*pages, **kw)
    with mock.patch.object(gh, "api", github):
        return ci.read(loop, HEAD), github


def said(state) -> str:
    """The one check's state, in a word."""
    return next(kind for kind in ("failed", "cancelled", "pending", "passed") if getattr(state, kind))


class SameName(unittest.TestCase):
    def test_a_job_that_passed_in_another_workflow_never_hides_a_worse_one(self):
        for conclusion, status, want in (("failure", "completed", "failed"),
                                         ("timed_out", "completed", "failed"),
                                         ("cancelled", "completed", "cancelled"),
                                         (None, "in_progress", "pending")):
            for ids in ((100, 101), (101, 100)):
                for swap in (False, True):
                    with self.subTest(want=want, ids=ids, swap=swap):
                        runs = [run(ids[0], conclusion, 1, status=status), run(ids[1], suite=2)]
                        state, _github = read(runs[::-1] if swap else runs, workflows={1: 7, 2: 8})
                        self.assertEqual(said(state), want)
                        self.assertFalse(state.green)
                        # The job an operator, a log read or a re-run is pointed at is that one.
                        self.assertEqual(state.ids, {"test": ids[0]})
                        self.assertIn(f"/job/{ids[0]}", state.urls["test"])

    def test_a_failure_stands_before_a_cancelled_job_of_its_name(self):
        for ids in ((100, 101), (101, 100)):
            state, _github = read([run(ids[0], "failure", 1), run(ids[1], "cancelled", 2)],
                                  workflows={1: 7, 2: 8})
            self.assertEqual((said(state), state.ids), ("failed", {"test": ids[0]}))

    def test_a_failure_hidden_that_way_refuses_the_approval_with_or_without_required_checks(self):
        state, _github = read([run(100, "failure", 1), run(101, suite=2)], workflows={1: 7, 2: 8})
        for required in ([], ["test"]):
            self.assertIn("CI has failed", ci.approval_refusal(ci.gating(state, required)))

    def test_the_same_workflow_run_again_replaces_its_own_result(self):
        # A scheduled run on main, or a second event at one head: another suite, the same workflow.
        for first in ("failure", "cancelled"):
            state, github = read([run(100, first, 1), run(101, suite=2)], workflows={1: 7, 2: 7})
            self.assertEqual((said(state), state.ids), ("passed", {"test": 101}))
            self.assertEqual(sorted(github.workflow_reads), [1, 2])
        state, _github = read([run(100, "failure", 1), run(101, None, 2, status="queued")],
                              workflows={1: 7, 2: 7})
        self.assertEqual(said(state), "pending")

    def test_one_workflow_passing_again_does_not_clear_anothers_failure(self):
        # Compared two at a time, the first failure stood for both and its own re-run cleared it.
        runs = [run(100, "failure", 1), run(101, "failure", 2), run(102, suite=3)]
        for order in itertools.permutations(runs):
            state, _github = read(list(order), workflows={1: 7, 2: 8, 3: 7})
            self.assertEqual((said(state), state.ids), ("failed", {"test": 101}))
            state, _github = read(list(order), workflows={1: 7, 2: 7, 3: 7})
            self.assertEqual(said(state), "passed")

    def test_a_job_run_again_in_its_first_suite_is_the_newest_of_its_workflow(self):
        # Review of #3620, F1: the suite was first seen before the other's failure, and its new
        # result kept that place, so the older failure stood for the workflow.
        runs = [run(100, "failure", 1), run(101, "failure", 2), run(102, suite=1)]
        for order in itertools.permutations(runs):
            state, _github = read(list(order), workflows={1: 7, 2: 7})
            self.assertEqual((said(state), state.ids), ("passed", {"test": 102}))
            state, _github = read(list(order), workflows={1: 7, 2: 8})
            self.assertEqual((said(state), state.ids), ("failed", {"test": 101}))

    def test_a_run_with_no_suite_is_told_by_its_workflow_and_is_else_no_ones_re_run(self):
        # F3: two runs with no suite were one suite's, so the later one replaced the failure.
        def bare(*args, **kw):
            return {**run(*args, **kw), "check_suite": None}
        for workflows, want in (({1: 7, 2: 8}, "failed"), ({}, "failed"), ({1: 7, 2: 7}, "passed")):
            with self.subTest(workflows):
                state, _github = read([bare(100, "failure", 1), bare(101, suite=2)], workflows=workflows)
                self.assertEqual(said(state), want)
        for app in ({}, {"app": None}):                     # no workflow, and no App either
            runs = [{**bare(100, "failure", actions=False), **app}, {**bare(101, actions=False), **app}]
            self.assertEqual(said(read(runs)[0]), "failed" if app else "passed")

    def test_a_skipped_job_is_not_covered_by_another_workflows_success(self):
        # F4: green either way, but the reviewer was told the skipped tests ran.
        for conclusion in ("skipped", "neutral"):
            for ids in ((100, 101), (101, 100)):
                state, _github = read([run(ids[0], conclusion, 1), run(ids[1], suite=2)],
                                      workflows={1: 7, 2: 8})
                self.assertTrue(state.green)
                green, other = ci.coverage_view(state, [], {"test": "the suite"})
                self.assertEqual((green, other), ({}, {"test": f"{conclusion}, so it proves nothing"}))
            state, _github = read([run(100, conclusion, 1), run(101, suite=2)], workflows={1: 7, 2: 7})
            self.assertEqual(ci.coverage_view(state, [], {"test": "the suite"})[0], {"test": "the suite"})

    def test_a_workflow_that_cannot_be_read_keeps_its_failure(self):
        for workflows in ({}, {1: 7}, {2: 7}, {1: None, 2: None}):
            with self.subTest(workflows):
                state, _github = read([run(100, "failure", 1), run(101, suite=2)], workflows=workflows)
                self.assertEqual(said(state), "failed")

    def test_a_check_that_is_no_actions_job_is_told_by_its_app(self):
        failed, passed = run(100, "failure", 1, actions=False), run(101, suite=2, actions=False)
        state, github = read([failed, passed])
        self.assertEqual(said(state), "passed")                      # the same App, again
        state, github = read([failed, {**passed, "app": {"id": 2}}])
        self.assertEqual((said(state), github.workflow_reads), ("failed", []))
        state, github = read([run(100, "failure", 1), {**passed, "app": {"id": 1}}], workflows={1: 7})
        self.assertEqual(said(state), "failed")                       # an Actions job, and not

    def test_nothing_more_is_read_when_the_newest_is_no_better(self):
        for runs in ([run(100, "failure", 1), run(101)],              # re-run in its own suite
                     [run(100, suite=1), run(101, "failure", 2)], [run(100, suite=1), run(101, suite=2)],
                     [run(100, "failure", 1), run(101, "failure", 2)]):
            state, github = read(runs)
            self.assertEqual((github.workflow_reads, state.ids), ([], {"test": 101}))

    def test_each_workflow_is_read_once_however_many_names_share_it(self):
        names = [f"job {n}" for n in range(20)]
        runs = [run(100 + n, "failure", 1, name) for n, name in enumerate(names)]
        runs += [run(200 + n, "success", 2, name) for n, name in enumerate(names)]
        state, github = read(runs, workflows={1: 7, 2: 7})
        self.assertEqual((sorted(state.passed), sorted(github.workflow_reads)), (sorted(names), [1, 2]))


class WholeView(unittest.TestCase):
    def jobs(self, first, count):
        return [run(n, name=f"job {n}") for n in range(first, first + count)]

    def test_fewer_runs_than_github_counts_is_unreadable_not_green(self):
        full = self.jobs(1, 100)
        for pages, totals, why in (((self.jobs(1, 1),), [2], "a short page"),
                                   ((full, full[-1:]), [101, 101], "a repeated run"),
                                   ((full, self.jobs(101, 1)), [102, 101], "a total that fell"),
                                   ((full, self.jobs(101, 1)), [101, 102], "a total that grew"),
                                   ((full, self.jobs(101, 2)), [102, 101], "one that fell, all in hand"),
                                   ((full, self.jobs(101, 1)), [101, None], "a page with no total"),
                                   (([run(1, name="one"), run(1, name="two")],), [2], "an id twice"),
                                   ((full, []), [101, 101], "an empty page")):
            with self.subTest(why):
                state, _github = read(*pages, totals=totals)
                self.assertIsNone(state)
                self.assertIn("could not read CI", ci.approval_refusal(state))

    def test_a_whole_view_is_read_as_before(self):
        full = self.jobs(1, 100)
        self.assertEqual(len(read(full, self.jobs(101, 1))[0].passed), 101)
        self.assertEqual(len(read(full, self.jobs(101, 1), totals=[None, None])[0].passed), 101)
        # A re-run and the loop's own check are runs GitHub counts, though neither is a name here.
        own = run(9, name=ci.MERGE_CHECK, conclusion="failure")
        state, _github = read([own, run(100, "failure"), run(101)])
        self.assertEqual((state.passed, state.green), (["test"], True))
        self.assertTrue(read([], totals=[0])[0].green)

    def test_a_run_that_is_not_one_or_has_no_id_is_unreadable(self):
        for odd in (None, "x", {**run(2), "id": None}, {**run(2), "id": "2"}, {**run(2), "id": True}):
            self.assertIsNone(read([run(1), odd])[0])

    def test_the_loops_own_check_counts_towards_the_total_and_nothing_else(self):
        own = run(9, name=ci.MERGE_CHECK, conclusion="failure")
        self.assertTrue(read([own, run(1)], totals=[2])[0].green)
        self.assertIsNone(read([own, run(1)], totals=[3])[0])


class Annotations(unittest.TestCase):
    def test_a_required_checks_shutdown_is_read_before_the_optional_failures(self):
        optional = [run(n, "failure", name=f"a{n}") for n in range(1, 6)]
        runs = [*optional, run(50, "failure", name="z required")]
        state, github = read(runs, notes={50: SHUTDOWN}, loop={**LOOP, "required_checks": ["z required"]})
        self.assertEqual((state.cancelled, len(state.failed)), (["z required"], 5))
        self.assertEqual(sorted(github.annotated), [1, 2, 3, 50])     # four a head, still
        state, github = read(runs, notes={50: SHUTDOWN})              # none named: by name, as before
        self.assertEqual((state.cancelled, sorted(github.annotated)), ([], [1, 2, 3, 4]))

    def test_the_limit_holds_among_the_required_ones(self):
        names = [f"r{n}" for n in range(1, 7)]
        runs = [run(n, "failure", name=name) for n, name in enumerate(names, 1)]
        _state, github = read(runs, loop={**LOOP, "required_checks": names})
        self.assertEqual(sorted(github.annotated), [1, 2, 3, 4])

    def test_a_shutdown_in_one_workflow_does_not_hide_a_failure_in_another(self):
        # Review of #3620, F6: both say `failure`, so the newest stood for both, and the head read
        # as cancelled: "re-run it", which would not mend the job that failed by itself.
        for ids in ((100, 101), (101, 100)):
            for swap in (False, True):
                runs = [run(ids[0], "failure", 1), run(ids[1], "failure", 2)]
                state, _github = read(runs[::-1] if swap else runs, workflows={1: 7, 2: 8},
                                      notes={ids[1]: SHUTDOWN})
                self.assertEqual((state.failed, state.cancelled, state.ids), (["test"], [], {"test": ids[0]}))
                self.assertIn("naming the failed checks", ci.approval_refusal(state))
        both = [run(100, "failure", 1), run(101, "failure", 2)]
        for kw, want in (({"workflows": {1: 7, 2: 7}, "notes": {101: SHUTDOWN}}, "cancelled"),    # its re-run
                         ({"workflows": {1: 7, 2: 8}, "notes": {100: SHUTDOWN, 101: SHUTDOWN}}, "cancelled"),
                         ({"workflows": {}, "notes": {101: SHUTDOWN}}, "failed"),
                         ({"workflows": {1: 7, 2: 8}}, "failed")):
            self.assertEqual(said(read(both, **kw)[0]), want, kw)
        state, github = read([run(100, "failure"), run(101, "failure")], notes={101: SHUTDOWN})
        self.assertEqual((said(state), github.workflow_reads), ("cancelled", []))    # one suite: no read
        timed_out = [run(100, "timed_out", 1), run(101, "failure", 2)]
        state, github = read(timed_out, workflows={1: 7, 2: 8}, notes={101: SHUTDOWN})
        self.assertEqual((said(state), github.annotated), ("failed", [101]))
        for other in ("cancelled", "success", "skipped"):        # nor does a better one stand for it
            state, _github = read([run(100, other, 1), run(101, "failure", 2)], workflows={1: 7, 2: 8},
                                  notes={101: SHUTDOWN})
            self.assertEqual((said(state), state.ids), ("cancelled", {"test": 101}))

    def test_a_third_workflows_failure_is_found_and_four_reads_is_still_the_most(self):
        runs = [run(100, "failure", 1), run(101, "failure", 2), run(102, "failure", 3)]
        three = {"workflows": {1: 7, 2: 8, 3: 9}, "notes": {101: SHUTDOWN, 102: SHUTDOWN}}
        state, github = read(runs, **three)
        self.assertEqual((state.failed, state.ids, github.annotated),
                         (["test"], {"test": 100}, [102, 101, 100]))
        # Every name asked about has its read first. A failure with none left stays one, and what
        # is spare goes to the required check, not to the first by name.
        more = [run(n, "failure", 3, name=f"a{n}") for n in range(1, 4)]
        state, github = read([*more, *runs], **three)
        self.assertEqual((state.ids["test"], sorted(github.annotated)), (101, [1, 2, 3, 102]))
        pair = lambda n, name: [run(n, "failure", 1, name), run(n + 1, "failure", 2, name)]  # noqa: E731
        state, github = read([*pair(1, "a"), *pair(3, "b"), run(9, "failure", 1, "c")],
                             workflows={1: 7, 2: 8}, notes={n: SHUTDOWN for n in range(1, 5)},
                             loop={**LOOP, "required_checks": ["b"]})
        self.assertEqual((state.cancelled, state.failed), (["b"], ["a", "c"]))
        self.assertEqual(len(github.annotated), 4)

    def test_a_run_that_is_not_finished_takes_no_read_from_one_that_is(self):
        # F5: four running ones were given the four reads, and none was used.
        running = [run(n, "failure", name=f"a{n}", status="in_progress") for n in range(1, 5)]
        names = [r["name"] for r in running] + ["z required"]
        state, github = read([*running, run(50, "failure", name="z required")], notes={50: SHUTDOWN},
                             loop={**LOOP, "required_checks": names})
        self.assertEqual((state.cancelled, state.failed, github.annotated), (["z required"], [], [50]))

    def test_only_a_finished_failure_is_asked_about(self):
        runs = [run(1, "timed_out", name="a"), run(2, "failure", name="b", status="in_progress"), run(3, name="c")]
        self.assertEqual(read(runs)[1].annotated, [])


if __name__ == "__main__":
    unittest.main()
