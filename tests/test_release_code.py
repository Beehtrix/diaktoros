#!/usr/bin/env python3
"""The lines of production code a release changed (#3488): counted by git between the archives of
the range's two ends, for the files ``release_code`` names."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import pathlib
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History, sha  # noqa: E402
from diaktoros import (release_notes, release_notes_code as rc, release_notes_numbers,  # noqa: E402
                       release_notes_public, release_notes_text, trusted_fetch)

LOOP = {"repo": REPO, "id": "w", "read_token": "reader-bot", "maintainers": ["boss"],
        "release_code": ["src/*"]}
OLD, NEW = sha(1), sha(2)


def lines(*numbers) -> str:
    return "".join(f"line {n}\n" for n in numbers)


def tarball(files: dict, *odd: tarfile.TarInfo) -> bytes:
    """An archive as GitHub makes one: every member under one directory."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, body in files.items():
            body = body.encode() if isinstance(body, str) else body
            info = tarfile.TarInfo(f"acme-widgets-abc/{path}")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        for info in odd:
            tar.addfile(info)
    return out.getvalue()


class Code(unittest.TestCase):
    def changed(self, old, new, patterns=("src/*",), ends=(OLD, NEW)):
        """What is counted between two archives (or a refusal), and that nothing is left behind."""
        self.asked = []

        def fetch(loop, repo, reader, commit, limit):
            self.asked.append((repo, reader, commit, limit))
            found = {OLD: old, NEW: new}[commit]
            if isinstance(found, Exception):
                raise found
            return tarball(found) if isinstance(found, dict) else found
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp), \
                mock.patch.object(trusted_fetch, "_fetch_tarball", fetch):
            try:
                return rc.changed(LOOP, *ends, list(patterns))
            finally:
                self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])

    def test_the_lines_git_counts_in_the_named_files_alone(self):
        got = self.changed({"src/a.py": lines(*range(10)), "src/gone.py": lines(1, 2),
                            "docs/x.md": lines(1), "tests/src/t.py": lines(1)},
                           {"src/a.py": lines(*range(9), 77, 78), "src/deep/new.py": lines(5, 6, 7),
                            "docs/x.md": lines(1, 2, 3), "tests/src/t.py": lines(4, 5)})
        self.assertEqual(got, {"added": 5, "removed": 3, "paths": ["src/*"]})
        self.assertEqual(self.asked, [(REPO, "reader-bot", commit, trusted_fetch._MAX_BYTES)
                                      for commit in (OLD, NEW)])

    def test_a_moved_file_counts_what_changed_in_it_and_a_binary_one_nothing(self):
        body = lines(*range(50))
        got = self.changed({"src/a.py": body, "src/logo.png": b"\0\1\2"},
                           {"src/b/a.py": body + "more\n", "src/logo.png": b"\0\3\4"})
        self.assertEqual((got["added"], got["removed"]), (1, 0))

    def test_several_patterns_and_no_difference(self):
        files = {"src/a.py": lines(1), "bin/run": lines(1)}
        self.assertEqual(self.changed(files, files, ("src/*", "bin/*")),
                         {"added": 0, "removed": 0, "paths": ["src/*", "bin/*"]})
        self.assertEqual(self.changed(files, {**files, "bin/run": lines(1, 2)}, ("src/*", "bin/*"))["added"], 1)

    def test_no_name_or_link_in_an_archive_reaches_the_disk(self):
        link = tarfile.TarInfo("acme-widgets-abc/src/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        evil = tarball({"src/../../../escape": lines(1, 2), "src/ok": lines(1)}, link)
        self.assertEqual(self.changed({"src/ok": lines(1)}, evil)["added"], 2)

    def test_what_cannot_be_counted_says_why(self):
        some = {"src/a.py": lines(1)}
        bomb = tarball({"src/a.py": lines(1), "assets/big": b"0" * 5000})
        for old, new, why in ((some, trusted_fetch.FetchDenied("GitHub response unavailable"),
                               "GitHub response unavailable"),
                              (some, b"not an archive", "ReadError"),
                              (some, tarball(some)[:40], "EOFError"),
                              ({"a": "x"}, {"b": "y"}, "no file matches release_code at either end")):
            with self.subTest(why), self.assertRaises(rc.Unread) as refused:
                self.changed(old, new)
            self.assertEqual(str(refused.exception), why)
        with mock.patch.object(trusted_fetch, "_MAX_BYTES", 4000), self.assertRaises(rc.Unread) as refused:
            self.changed(some, bomb)
        self.assertEqual(str(refused.exception), "the repository is larger than is read")
        with self.assertRaises(rc.Unread) as refused:
            self.changed(some, some, ends=(OLD, ""))
        self.assertEqual((str(refused.exception), self.asked),
                         ("a commit at an end of the range is not known", []))
        with mock.patch.object(rc, "_NUMSTAT", ("git", "diff", "--no-such-option")), \
                self.assertRaises(rc.Unread) as refused:
            self.changed(some, some)
        self.assertEqual(str(refused.exception), "git could not compare the two ends")

    def test_the_persons_own_git_settings_are_not_read(self):
        with tempfile.TemporaryDirectory() as home:
            conf = pathlib.Path(home) / ".gitconfig"
            conf.write_text("[diff]\n\talgorithm = nonsense\n")
            with mock.patch.dict("os.environ", {"HOME": home, "GIT_CONFIG_GLOBAL": str(conf),
                                                "GIT_EXTERNAL_DIFF": "/bin/false"}):
                self.assertEqual(self.changed({"src/a": lines(1)}, {"src/a": lines(1, 2)})["added"], 1)


class Section(unittest.TestCase):
    def facts(self, code, pulls=1, direct=0, fail=(), cut=False):
        """The facts of a range of ``pulls`` pull requests and ``direct`` commits with none, its
        reads failing at ``fail``. ``cut``: the listing leaves out the target's own commit."""
        h = History()
        h.tag_object = sha(4242)
        for number in range(1, pulls + 1):
            h.pull(number, "a", author="boss")
        for _ in range(direct):
            h.commit("a commit of its own")
        h.fail = dict.fromkeys(fail, "HTTP 502")
        if cut:
            h.order, h.total = h.commits[1:-1], len(h.commits) - 1
        data = release_notes.collect(LOOP, None, TAG, None, h.get)
        release_notes_numbers.add(None, data, h.query, code)
        return h, data, release_notes_public.release(data)

    def test_the_figure_names_the_globs_and_is_between_the_ranges_two_ends(self):
        asked = []

        def code(old, new):
            asked.append((old, new))
            return {"added": 38169, "removed": 6058, "paths": ["src/*", "bin/*"]}
        h, data, text = self.facts(code)
        self.assertEqual(asked, [(sha(1), h.commits[-1]["sha"])])
        self.assertIn("\n| Production code | **+38,169 / \u22126,058** lines in `src/*`, `bin/*` |\n", text)
        self.assertEqual(data["numbers"]["code"]["added"], 38169)

    def test_with_no_globs_there_is_no_line_and_no_gap(self):
        for none in (None, []):
            _h, data, text = self.facts(none)
            self.assertIsNone(data["numbers"]["code"])
            self.assertNotIn("roduction code", text)

    def test_a_count_that_failed_is_a_gap_and_an_empty_range_is_not_asked_about(self):
        code = mock.Mock(side_effect=rc.Unread("ReadError"))
        _h, data, text = self.facts(code)
        self.assertIn("the lines of production code were not counted: ReadError", data["gaps"])
        self.assertNotIn("| Production code", text)
        code.reset_mock()
        _h, data, text = self.facts(code, pulls=0)
        code.assert_not_called()
        self.assertEqual(data["numbers"]["pulls"]["merged"], 0)
        self.assertNotIn("By the numbers", text)
        self.assertFalse([gap for gap in data["gaps"] if "production code" in gap])

    FOUND = {"added": 3, "removed": 1, "paths": ["src/*"]}

    def test_a_release_of_direct_commits_alone_has_its_lines_in_every_format(self):     # #3803 F1
        _h, data, text = self.facts(mock.Mock(return_value=self.FOUND), pulls=0, direct=1)
        self.assertEqual((data["numbers"]["code"], data["numbers"]["pulls"]["merged"]), (self.FOUND, 0))
        for said in (text, release_notes_text.markdown(data)):
            self.assertIn("\n| Pull requests merged | **0** |\n| Issues resolved | **0** |\n"
                          "| Production code | **+3 / \u22121** lines in `src/*` |\n", said)
            self.assertNotIn("Who opened", said)

    def test_a_range_that_was_not_read_is_not_an_empty_one(self):                       # #3803 F2
        # No page of it, and the target's commit read or not: an end is unknown, so the lines are a
        # gap. Asked of the real count, which refuses before it downloads anything.
        for fail in (("/compare/",), ("/compare/", "/commits/")):
            with self.subTest(fail), mock.patch.object(trusted_fetch, "_fetch_tarball") as fetch:
                _h, data, text = self.facts(lambda old, new: rc.changed(LOOP, old, new, ["src/*"]), fail=fail)
                fetch.assert_not_called()
                self.assertIn("the lines of production code were not counted: a commit at an end of the "
                              "range is not known", data["gaps"])
                self.assertEqual((data["numbers"]["pulls"], data["numbers"]["code"]), (None, None))
                self.assertNotIn("By the numbers", text)
        # Both ends known, but not what lies between: the lines are counted, and the pull requests
        # are not said to be none.
        code = mock.Mock(return_value=self.FOUND)
        h, data, text = self.facts(code, pulls=2, cut=True)
        self.assertEqual(data["pulls"] + data["direct"], [])
        code.assert_called_once_with(sha(1), h.commits[-1]["sha"])
        self.assertIsNone(data["numbers"]["pulls"])
        self.assertIn("| Production code | **+3", text)
        self.assertNotIn("Pull requests merged", text)


if __name__ == "__main__":
    unittest.main()
