"""A diff push reproduces /work whatever characters its lines hold.

The client cut a file into lines with ``str.splitlines``, which also ends one at a form feed, a
lone carriage return, a vertical tab, NEL and U+2028, where Git ends a line at a newline alone.
The hunks then counted lines Git does not have and said "No newline at end of file" in the middle
of one: the host's ``git apply`` refused the push after the turn's one write was spent, or, in a
file with repeated blocks, put the change in the wrong block.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_patch_push as patch_push  # noqa: E402
from diaktoros import broker  # noqa: E402

BREAKS = {"form feed": "\x0c", "vertical tab": "\x0b", "lone CR": "\r", "NEL": "\x85",
          "U+2028": "\u2028", "U+2029": "\u2029"}


class LineEnds(patch_push.RoundTrip):
    # Only the fixture: its own tests run in their module.
    locals().update({name: None for name in dir(patch_push.RoundTrip) if name.startswith("test")})

    def published(self, base, edited):
        """``src/big.py`` (its base text pushed first) edited, then published as a diff."""
        for root in (self.export, self.work):
            (root / "src/big.py").write_bytes(base.encode())
        src = self.root / "src"
        (src / "src/big.py").write_bytes(base.encode())
        patch_push.git("-C", str(src), "-c", "user.name=F", "-c", "user.email=f@example.org",
                       "commit", "-qam", "text")
        self.base = patch_push.git("-C", str(src), "rev-parse", "HEAD")
        patch_push.git("-C", str(src), "push", "-qf", self.remote, "HEAD:refs/heads/fix-7")
        (self.work / "src/big.py").write_bytes(edited.encode())
        (self.work / "old/gone.txt").unlink(missing_ok=True)     # a deletion, so a diff is sent
        manifest = self.manifest(["src/big.py", "old/gone.txt"])
        self.assertIn("patch_b64", manifest)
        new, _ = self.publish(manifest)
        return self.show(new, "src/big.py").decode()

    def test_an_edit_beside_any_such_character_applies(self):
        for name, char in BREAKS.items():
            with self.subTest(name):
                base = f"one\ntwo {char} two\nthree\nfour\n"
                edited = base.replace("three", "3")
                try:
                    self.assertEqual(self.published(base, edited), edited)
                except broker.BrokerDenied as exc:
                    self.fail(f"refused: {exc}")

    def test_an_edit_in_repeated_blocks_lands_where_it_was_made(self):
        block = "[item]\nname = x\nkind = y\nsize = 1\nweight = 2\ncolor = red\nshape = round\nend\n"
        base = "\x0c\n" * 8 + block * 6
        at = len("\x0c\n" * 8 + block * 2)
        edited = base[:at] + base[at:].replace("size = 1", "size = 9", 1)
        self.assertEqual(self.published(base, edited), edited)

    def test_a_file_with_no_last_newline_after_one_still_says_so(self):
        self.assertEqual(self.published("a\x0cb\nc", "a\x0cb\nc\x0cd"), "a\x0cb\nc\x0cd")


if __name__ == "__main__":
    unittest.main()
