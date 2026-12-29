"""#3536: a restore writes only to files it made itself.

It staged each member at ``.<name>.restore-<pid>`` and moved each live file aside to
``.<name>.pre-restore-<pid>``. A symlink planted at the first was written through, a file left
there lent its permissions to the restored one, and a file at the second was replaced. Both names
are now unpredictable, and neither ever replaces a file.
Uses the ``test_backup`` fixture: a real temporary home, ledger, state files and route registry.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import errno
import io
import os
import stat
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, util  # noqa: E402
from diaktoros.state import backup  # noqa: E402

SAVED, LIVE = '{"owner/one#7": {"head": "abc"}}', '{"newer": true}'


class Staging(tb.Base):
    def setUp(self):
        super().setUp()
        self.archive = self.root / "b.tar.gz"
        backup.create(self.archive)
        self.queue = self.state / "queue.json"
        self.queue.write_text(LIVE)
        self.staged = self.state / f".queue.json.restore-{os.getpid()}"
        self.aside = self.state / f".queue.json.pre-restore-{os.getpid()}"
        self.victim = self.root / "victim.txt"
        self.victim.write_text("not the restore's to write")

    def restore(self) -> tuple[int, str]:
        return self.run_cmd(cli.cmd_restore, file=str(self.archive), dry_run=False, force=True)

    def swap_fails_on_the_queue(self):
        real, failed = os.replace, []

        def flaky(src, dst, *a, **k):
            if Path(dst) == self.queue and not failed:
                failed.append(dst)
                raise OSError(28, "No space left on device")
            return real(src, dst, *a, **k)
        return mock.patch.object(os, "replace", flaky)

    def assert_restored(self, code: int, text: str) -> None:
        self.assertEqual(code, 0, text)
        self.assertFalse(self.queue.is_symlink())
        self.assertEqual(self.queue.read_text(), SAVED)
        self.assertEqual(stat.S_IMODE(self.queue.stat().st_mode), 0o600)

    def litter(self) -> list[str]:
        return sorted(p.name for p in (self.root / "home").rglob("*") if "restore-" in p.name
                      and p.suffix != ".gz" and p not in (self.staged, self.aside))

    def test_a_symlink_planted_at_the_old_staging_name_is_not_followed(self):
        self.staged.symlink_to(self.victim)
        self.assert_restored(*self.restore())
        self.assertEqual(self.victim.read_text(), "not the restore's to write")
        self.assertTrue(self.staged.is_symlink())            # not the restore's to remove, either
        self.assertEqual(self.litter(), [])

    def test_a_file_left_at_the_old_staging_name_is_not_reused(self):
        self.staged.write_text("left by a crash")
        self.staged.chmod(0o666)
        self.assert_restored(*self.restore())
        self.assertEqual(self.staged.read_text(), "left by a crash")

    def test_staging_never_opens_a_file_that_is_already_there(self):
        """Whatever the name: the first one it picks is taken by a symlink, so it picks another."""
        planted, names = self.state / ".queue.json.restore-first", iter(("first", "second"))
        planted.symlink_to(self.victim)
        with mock.patch.object(tempfile, "_get_candidate_names", return_value=names):
            tmp = backup._stage(io.BytesIO(b"restored"), self.queue)
        self.assertEqual(tmp, self.state / ".queue.json.restore-second")
        self.assertEqual((tmp.read_text(), stat.S_IMODE(tmp.stat().st_mode)), ("restored", 0o600))
        self.assertEqual(self.victim.read_text(), "not the restore's to write")
        self.assertEqual(self.queue.read_text(), LIVE)

    def test_a_file_at_the_old_aside_name_survives_a_restore_and_a_rollback(self):
        """For example an original that an earlier restore could not put back, and named."""
        self.aside.write_text("an earlier original")
        with self.swap_fails_on_the_queue():
            code, text = self.restore()
        self.assertEqual(code, 2, text)
        self.assertEqual(self.queue.read_text(), LIVE)
        self.assertEqual(self.aside.read_text(), "an earlier original")
        self.assertEqual(self.litter(), [])
        self.assert_restored(*self.restore())
        self.assertEqual(self.aside.read_text(), "an earlier original")
        self.assertEqual(self.litter(), [])

    def no_such_rename(self, code=errno.EINVAL):
        """A system or filesystem without the rename that refuses a taken name."""
        return mock.patch.object(util, "rename_new", side_effect=OSError(code, os.strerror(code)))

    def test_a_file_that_takes_the_aside_name_is_never_replaced(self):
        """Review of #3807, F1: one there before, and one that appears as the move begins. The move
        is one step that refuses a taken name, so there is no moment in between."""
        first, second = (self.state / f".queue.json.pre-restore-{end}" for end in ("aa", "bb"))
        real = {"rename_new": util.rename_new, "link": os.link}

        def planted_first(name):
            def move(src, dst, **kw):
                if Path(dst) == first:
                    first.write_text("precious")          # after every look at the name
                return real[name](src, dst, **kw)
            return move
        for how, patches in (
                ("rename", [mock.patch.object(util, "rename_new", planted_first("rename_new"))]),
                ("link", [self.no_such_rename(),
                          mock.patch.object(os, "link", planted_first("link"))])):
            with self.subTest(how), contextlib.ExitStack() as stack:
                for patch in [*patches, mock.patch.object(util.secrets, "token_hex",
                                                          side_effect=["aa", "bb"])]:
                    stack.enter_context(patch)
                undo: list = []
                staged = backup._stage(io.BytesIO(b"restored"), self.queue)
                backup._swap_in([(staged, self.queue, False)], undo)
                self.assertEqual(undo, [(self.queue, second)])
                self.assertEqual((self.queue.read_text(), first.read_text()),
                                 ("restored", "precious"))
                self.assertEqual(backup._roll_back(undo), [])
                self.assertEqual((self.queue.read_text(), first.read_text()), (LIVE, "precious"))
                self.assertFalse(second.exists())
                first.unlink()

    def test_a_restore_works_where_there_is_no_such_rename(self):
        for code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            with self.subTest(errno.errorcode[code]), self.no_such_rename(code):
                self.queue.write_text(LIVE)
                with self.swap_fails_on_the_queue():
                    self.assertEqual(self.restore()[0], 2)
                self.assertEqual(self.queue.read_text(), LIVE)
                self.assert_restored(*self.restore())
                self.assertEqual(self.litter(), [])

    def test_a_link_whose_original_cannot_be_removed_is_taken_back(self):
        real, refused = os.unlink, []

        def unlink(path, *a, **kw):
            if Path(path) == self.queue:
                refused.append(path)
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *a, **kw)
        with self.no_such_rename(), mock.patch.object(os, "unlink", unlink), \
                self.assertRaises(OSError):
            util.set_aside(self.queue, "pre-restore")
        self.assertEqual(len(refused), 1)
        self.assertEqual((self.queue.read_text(), self.queue.stat().st_nlink), (LIVE, 1))
        self.assertEqual(self.litter(), [])

    def test_a_staged_file_whose_mode_cannot_be_set_is_closed_and_removed(self):
        given = []

        def fchmod(fd, _mode):
            given.append(fd)
            raise OSError(errno.EIO, "Input/output error")
        with mock.patch.object(os, "fchmod", fchmod), self.assertRaises(OSError):
            backup._stage(io.BytesIO(b"restored"), self.queue)
        with self.assertRaises(OSError):
            os.fstat(given[0])
        self.assertEqual(self.litter(), [])

    def test_a_name_as_long_as_the_filesystem_takes_is_restored_and_rolled_back(self):
        """The names made beside a file must not be longer than it can be itself."""
        longest = [self.state / ("a" * 255), self.state / ("\u00e9" * 127)]    # 254 bytes
        for path in longest:
            path.write_text("saved")
        self.archive.unlink()
        backup.create(self.archive)
        for path in longest:
            path.write_text("live")
        with self.swap_fails_on_the_queue():
            self.assertEqual(self.restore()[0], 2)
        self.assertEqual([path.read_text() for path in longest], ["live", "live"])
        code, text = self.restore()
        self.assertEqual(code, 0, text)
        self.assertEqual([path.read_text() for path in longest], ["saved", "saved"])
        self.assertEqual(self.litter(), [])

    def test_the_restored_mode_does_not_follow_the_umask(self):
        for mask in (0o777, 0o277, 0o000):
            with self.subTest(oct(mask)):
                before = os.umask(mask)
                try:
                    staged = backup._stage(io.BytesIO(b"restored"), self.queue)
                    backup._swap_in([(staged, self.queue, False)], [])
                finally:
                    os.umask(before)
                self.assertEqual(stat.S_IMODE(self.queue.stat().st_mode), 0o600)

    def test_a_path_set_aside_twice_rolls_back_to_the_original(self):
        """An archive can name one path twice (#3537). The second aside replaced the first, the
        only copy of the live file, and the rollback then put the archive's own copy back."""
        undo: list = []
        staged = [(backup._stage(io.BytesIO(data), self.queue), self.queue, False)
                  for data in (b"first", b"second")]
        backup._swap_in(staged, undo)
        self.assertEqual(self.queue.read_text(), "second")
        self.assertEqual(backup._roll_back(undo), [])
        self.assertEqual(self.queue.read_text(), LIVE)

    def test_a_write_that_fails_leaves_the_live_file_and_no_staged_one(self):
        staged = []

        class Broken(io.BytesIO):
            def read(_, *__):
                staged.extend(self.litter())
                raise OSError(5, "Input/output error")
        with self.assertRaises(OSError):
            backup._stage(Broken(), self.queue)
        self.assertEqual(len(staged), 1)                     # there was one to clean up
        self.assertEqual(self.queue.read_text(), LIVE)
        self.assertEqual(self.litter(), [])


if __name__ == "__main__":
    unittest.main()
