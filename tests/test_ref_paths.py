"""#3543: a branch, tag or ref name never goes raw into a GitHub request path.

Git allows ``#``, ``%`` and ``?`` in a name. Raw in a URL, ``release#2`` is a request for
``release``. Each reader is run with such a base and the path it sent is checked; a scan of the
source then holds every path to the same rule, so a new reader cannot bring the fault back.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import doctor, fix_hold, gh, issue_deps, merge_only, protection  # noqa: E402
from diaktoros.cli import update  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402

SHA = "a" * 40
NAMES = ("release#2", "a%2Fb", "what?", "feature/x")
SENT = {"release#2": "release%232", "a%2Fb": "a%252Fb", "what?": "what%3F", "feature/x": "feature/x"}

# A value named like a ref that is not one, by file and expression, with what it is.
NOT_A_NAME = {("diaktoros/release_notes.py", "base"): "a commit sha, compared with other shas"}
REF_NAMES = {"base", "branch", "base_ref", "ref", "tag", "target"}
QUOTERS = {"quote", "ref_path"}


def loop(base: str) -> dict:
    return {"id": "l", "repo": "owner/one", "base": base, "read_token": "reader"}


class Sent(unittest.TestCase):
    def paths(self, call) -> list[str]:
        """Every path ``call`` asked GitHub for; each answer is a failure, which a reader may raise on."""
        seen: list[str] = []

        def note(_loop, path, *args, **kwargs):
            seen.append(path)

        def api(*args, **kwargs):
            note(*args, **kwargs)

        def request(*args, **kwargs):
            note(*args, **kwargs)
            return gh.Response(None, "HTTP 500", 500, {})

        def fetch(*args, **kwargs):
            note(*args, **kwargs)
            return None, "HTTP 500"
        with mock.patch.object(gh, "api", side_effect=api), \
             mock.patch.object(gh, "request", side_effect=request), \
             mock.patch.object(gh, "fetch", side_effect=fetch), \
             mock.patch.object(gh, "_read_pages", side_effect=fetch):
            with contextlib.suppress(Exception):    # the read failed, as told: only the path matters
                call()
        return seen

    def test_every_reader_sends_the_name_encoded(self):
        readers = {
            "fix_hold._base_tip": lambda cfg: fix_hold._base_tip(cfg),
            "issue_deps._in_base": lambda cfg: issue_deps._in_base(cfg, SHA),
            "merge_only._on_base": lambda cfg: merge_only._on_base(cfg, SHA),
            "merge_only._files": lambda cfg: merge_only._files(cfg, cfg["base"], SHA),
            "gh.branch_rules_read": lambda cfg: gh.branch_rules_read(cfg, cfg["base"]),
            "protection.read": lambda cfg: protection.read(cfg),
            "doctor.base_requires_up_to_date": lambda cfg: doctor.base_requires_up_to_date(cfg),
            "pr_facts.unlisted_changes":
                lambda cfg: pr_facts.unlisted_changes(cfg, cfg["repo"], cfg["base"], SHA, set()),
            "doctor.compare_plugin": lambda cfg: doctor.compare_plugin(cfg, SHA, cfg["base"]),
            "update._target_sha": lambda cfg: update._target_sha(cfg, cfg["base"], None),
        }
        for name, reader in readers.items():
            for base in NAMES:
                with self.subTest(reader=name, base=base):
                    paths = self.paths(lambda reader=reader, base=base: reader(loop(base)))
                    self.assertTrue(paths, "the reader asked GitHub something")
                    self.assertIn(SENT[base], paths[-1])
                    for path in paths:
                        self.assertNotIn("#", path)
                        if base != "feature/x":
                            self.assertNotIn(base, path)

    def test_an_ordinary_name_is_sent_as_written(self):
        for name in ("main", "release-1.2", "feature/x_y", "v0.8.0"):
            self.assertEqual(gh.ref_path(name), name)


class Source(unittest.TestCase):
    def raw(self, source: str, where: str = "x.py") -> list[str]:
        found = []
        for joined in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.JoinedStr)):
            text = "".join(v.value for v in joined.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if "/repos/" not in text:
                continue
            for value in joined.values:
                if not isinstance(value, ast.FormattedValue):
                    continue
                inner = value.value
                call = getattr(inner, "func", None)
                if isinstance(inner, ast.Call) and getattr(call, "attr", getattr(call, "id", "")) in QUOTERS:
                    continue
                named = any((isinstance(n, ast.Name) and n.id in REF_NAMES)
                            or (isinstance(n, ast.Constant) and n.value in ("base", "branch"))
                            for n in ast.walk(inner))
                if named and (where, ast.unparse(inner)) not in NOT_A_NAME:
                    found.append(f"{where}:{joined.lineno} {{{ast.unparse(inner)}}}")
        return found

    def test_no_request_path_is_built_from_a_raw_name(self):
        found = []
        for path in sorted((ROOT / "diaktoros").rglob("*.py")):
            found += self.raw(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [], "a ref name in a GitHub path goes through gh.ref_path (or quote)")

    def test_the_scan_sees_a_raw_name_and_passes_an_encoded_one(self):
        raw = 'p = f"/repos/{repo}/git/ref/heads/{loop[\'base\']}"\n'
        self.assertEqual(self.raw(raw), ["x.py:1 {loop['base']}"])
        self.assertEqual(self.raw('p = f"/repos/{repo}/compare/{sha}...{branch}?per_page=1"\n'),
                         ["x.py:1 {branch}"])
        self.assertEqual(self.raw('p = f"/repos/{repo}/branches/{gh.ref_path(base)}/protection"\n'), [])
        self.assertEqual(self.raw('p = f"/repos/{repo}/commits/{quote(tag)}"\n'), [])
        self.assertEqual(self.raw('p = f"the branch {branch} is gone"\n'), [])

    def test_every_exception_still_names_code_that_is_there(self):
        for (where, expression), _why in NOT_A_NAME.items():
            self.assertIn("{" + expression + "}", (ROOT / where).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
