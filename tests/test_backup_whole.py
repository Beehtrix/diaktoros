"""A backup holds everything it says it holds (#3538, #3539, #3540).

* A state directory or file that is there and cannot be read fails the backup. It used to be
  left out without a word, and the archive verified.
* Two names of one file (a hard link) are each stored with their bytes. The second used to be a
  link member, which the same release's verify and restore refuse.
* The host notice destination and its state are archived and come back on restore.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import errno
import os
import shutil
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config  # noqa: E402
from diaktoros.state import backup, backup_walk  # noqa: E402

# Every key of ``config.HOST_FILES`` is archived, or is here with how it is covered or why it is
# left out. A new host file fails ``test_every_host_file_is_archived_or_named`` until it is decided.
ELSEWHERE = {
    "config_dir": "the loop files, read under the install lock (backup._loop_files)",
    "ledger": "a snapshot taken through SQLite (backup._snapshot_ledger)",
    "state_root": "each loop's own state directory, wherever its config puts it",
    "seat_locks": "left out: lock files, made again on first use",
    "watchdog_shim": "left out: the installed script; the manifest carries the cron job",
    "config_refused": "left out before #3540 and not decided there",
}


class Unreadable(tb.Base):
    """#3538."""

    def setUp(self):
        super().setUp()
        self.inner = self.state / "artifacts" / "7"
        self.inner.mkdir(parents=True)
        (self.inner / "detail.json").write_text('{"kept": true}')
        self.out = self.root / "b.tar.gz"

    def scandir_failing(self, at: Path, error: OSError):
        """Listing directory ``at`` fails with ``error``. The walk lists an open handle, so the
        directory is known by what the handle is, not by a name."""
        real, where = os.scandir, os.stat(at)

        def scandir(path="."):
            if isinstance(path, int) and os.path.samestat(os.fstat(path), where):
                raise error
            return real(path)
        return mock.patch.object(os, "scandir", side_effect=scandir)

    def test_a_directory_that_cannot_be_listed_fails_the_backup_and_writes_nothing(self):
        denied = PermissionError(errno.EACCES, "Permission denied", str(self.inner))
        with self.scandir_failing(self.inner, denied), self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertEqual(str(raised.exception), f"cannot read {self.inner}: Permission denied")
        self.assertFalse(self.out.exists(), "no archive is left behind")

    def test_a_failed_default_backup_prunes_no_earlier_archive(self):
        kept = [backup.create(keep=0) for _ in range(2)]
        broken = OSError(errno.EIO, "Input/output error", str(self.inner))
        with self.scandir_failing(self.inner, broken), self.assertRaises(backup.BackupError):
            backup.create(keep=1)
        self.assertTrue(all(path.exists() for path in kept), "a backup that failed pruned nothing")

    def test_a_directory_cleaned_up_meanwhile_is_passed_over(self):
        real = os.open

        def opening(path, flags, mode=0o777, *, dir_fd=None):
            if path == self.inner.name and dir_fd is not None and self.inner.exists():
                shutil.rmtree(self.inner)           # examined a moment ago; gone as it is entered
            return real(path, flags, mode, dir_fd=dir_fd)
        with mock.patch.object(os, "open", side_effect=opening):
            backup.create(self.out)
        self.assertFalse(self.inner.exists())
        archived = {entry["path"] for entry in backup.read_manifest(self.out)["files"]}
        self.assertIn(str(self.state / "queue.json"), archived)
        self.assertNotIn(str(self.inner / "detail.json"), archived)

    def test_a_file_removed_as_the_walk_reaches_it_is_passed_over(self):
        target, real = self.inner / "detail.json", os.lstat

        def lstat(path, *, dir_fd=None):
            if path == target.name and dir_fd is not None:
                target.unlink(missing_ok=True)      # listed a moment ago; gone as it is examined
            return real(path, dir_fd=dir_fd)
        with mock.patch.object(os, "lstat", side_effect=lstat):
            backup.create(self.out)
        archived = {entry["path"] for entry in backup.read_manifest(self.out)["files"]}
        self.assertIn(str(self.state / "queue.json"), archived)
        self.assertNotIn(str(target), archived)

    def test_a_file_that_cannot_be_examined_fails_the_backup(self):
        target, real = self.inner / "detail.json", os.lstat

        def lstat(path, *, dir_fd=None):
            if path == target.name and dir_fd is not None:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path, dir_fd=dir_fd)
        with mock.patch.object(os, "lstat", side_effect=lstat), \
             self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertEqual(str(raised.exception), f"cannot read {target}: Permission denied")
        self.assertFalse(self.out.exists())

    def test_a_directory_is_told_by_its_own_stat_not_by_the_listing(self):
        """Review of #3931, F2: ``os.walk`` took an error from ``DirEntry.is_dir()`` for "a file",
        and the directory's subtree was left out with nothing said."""
        real = os.scandir

        class Entry:
            def __init__(self, entry):
                self.name, self.path = entry.name, entry.path

            def is_dir(self, **_kwargs):
                raise OSError(errno.EIO, "Input/output error")
            is_file = is_symlink = is_dir

        class Listing:
            def __init__(self, path):
                self.listing = real(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.listing.close()

            def __iter__(self):
                return (Entry(entry) for entry in self.listing)

            def close(self):
                self.listing.close()

        wrapped = []

        def scandir(path="."):
            if not isinstance(path, int):
                return real(path)
            wrapped.append(path)
            return Listing(path)
        with mock.patch.object(os, "scandir", side_effect=scandir):
            found = backup._regular_files(self.state)
        self.assertIn(self.inner / "detail.json", found)
        self.assertGreaterEqual(len(wrapped), 3, "the state directory, artifacts and 7")

    def test_a_directory_that_cannot_be_examined_fails_the_backup(self):
        real = os.lstat

        def lstat(path, *, dir_fd=None):
            if path == self.inner.name and dir_fd is not None:
                raise OSError(errno.EIO, "Input/output error")
            return real(path, dir_fd=dir_fd)
        with mock.patch.object(os, "lstat", side_effect=lstat), \
             self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertEqual(str(raised.exception), f"cannot read {self.inner}: Input/output error")
        self.assertFalse(self.out.exists())

    def swapped_for_a_symlink(self, when: str):
        """The backup's error when ``artifacts`` is replaced by a symlink to a directory outside
        the state that holds a file of the same name, at the moment ``when``."""
        artifacts, outside = self.state / "artifacts", self.root / "outside"
        (outside / "7").mkdir(parents=True)
        (outside / "7" / "detail.json").write_text("SECRET")
        done = []

        def swap():
            if not done:
                done.append(artifacts.rename(self.root / "moved-away"))
                artifacts.symlink_to(outside, target_is_directory=True)
        real_open, real_add = os.open, backup_walk.add

        def opening(path, flags, mode=0o777, *, dir_fd=None):
            if when == "as the walk enters it" and path == "artifacts" and dir_fd is not None:
                swap()
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def add(tar, source, member):
            if when == "between the listing and the read" and "detail.json" in str(source):
                swap()
            return real_add(tar, source, member)
        with mock.patch.object(os, "open", side_effect=opening), \
             mock.patch.object(backup_walk, "add", add), \
             self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertTrue(done, "the swap happened")
        self.assertFalse(self.out.exists(), "no archive holds the other directory's file")
        return str(raised.exception)

    def test_a_directory_replaced_by_a_symlink_is_never_entered(self):
        """Review of #3931, F4: the directory was examined and then listed by name, and a file
        was opened by its full name, so a symlink put in place of a directory was followed."""
        self.assertIn(str(self.state / "artifacts"),
                      self.swapped_for_a_symlink("as the walk enters it"))

    def test_a_file_is_read_below_the_directory_that_was_walked(self):
        self.assertIn(str(self.inner / "detail.json"),
                      self.swapped_for_a_symlink("between the listing and the read"))

    def test_a_directory_replaced_after_the_walk_does_not_drop_what_the_walk_found(self):
        """Review of #3931, F4 again: after the walk, each file was asked about by name once
        more. With ``artifacts`` now a symlink to an empty directory the answer was "not there",
        and the file left the listing with nothing said: the backup verified, and could prune.
        Pointed at the shared App-token directory instead, the file "was a live token"."""
        from diaktoros import app_tokens
        empty = self.root / "empty"
        empty.mkdir()
        tokens = app_tokens.directory()
        (tokens / "7").mkdir(parents=True)
        (tokens / "7" / "detail.json").write_text("{}")
        artifacts, real = self.state / "artifacts", backup_walk.entries
        kept = [backup.create(keep=0) for _ in range(2)]
        for name, elsewhere in (("an empty directory", empty), ("the App tokens", tokens)):
            with self.subTest(replaced_by=name):
                def entries(root, error, *more, elsewhere=elsewhere):
                    found = real(root, error, *more)
                    if root == self.state:
                        artifacts.rename(self.root / f"moved-{elsewhere.name}")
                        artifacts.symlink_to(elsewhere, target_is_directory=True)
                    return found
                with mock.patch.object(backup_walk, "entries", entries), \
                     self.assertRaises(backup.BackupError) as raised:
                    backup.create(keep=1)
                self.assertIn(str(self.inner / "detail.json"), str(raised.exception))
                self.assertTrue(all(path.exists() for path in kept), "nothing was pruned")
                artifacts.unlink()
                (self.root / f"moved-{elsewhere.name}").rename(artifacts)

    def test_only_regular_files_are_listed(self):
        os.mkfifo(self.inner / "pipe")
        (self.inner / "link").symlink_to(self.inner / "detail.json")
        self.assertEqual(backup_walk.entries(self.inner, backup.BackupError),
                         [self.inner / "detail.json"])

    def test_a_host_file_that_cannot_be_examined_fails_the_backup_and_prunes_nothing(self):
        """Review of #3931, F5: the host files were asked ``is_file()``, which answers no for
        a file it could not examine."""
        notice = config.host_path("host_notice")
        notice.write_text("{}")
        kept = [backup.create(keep=0) for _ in range(2)]
        real = Path.lstat

        def lstat(path):
            if path == notice:
                raise OSError(errno.EIO, "Input/output error")
            return real(path)
        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat), \
             self.assertRaises(backup.BackupError) as raised:
            backup.create(keep=1)
        self.assertEqual(str(raised.exception), f"cannot read {notice}: Input/output error")
        self.assertTrue(all(path.exists() for path in kept))

    @unittest.skipIf(os.geteuid() == 0, "root reads a directory whatever its mode")
    def test_a_directory_without_permission_fails_the_backup(self):
        self.inner.chmod(0)
        self.addCleanup(self.inner.chmod, 0o700)
        with self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertIn(str(self.inner), str(raised.exception))
        self.assertFalse(self.out.exists())

    def test_a_symlinked_directory_is_not_entered_and_a_symlink_is_no_file(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("not ours")
        (self.state / "link-dir").symlink_to(outside, target_is_directory=True)
        (self.state / "link-file").symlink_to(outside / "secret.txt")
        found = backup._regular_files(self.state)
        self.assertIn(self.inner / "detail.json", found)
        self.assertFalse([path for path in found if "link-" in str(path) or "secret" in str(path)])
        # Asked for by name, a symlink to a directory is that directory (#3961).
        self.assertEqual(backup._regular_files(self.state / "link-dir"),
                         [self.state / "link-dir" / "secret.txt"])
        self.assertEqual(backup._regular_files(self.state / "absent"), [])


class MustHold(tb.Base):
    """Review of #3931, F6: the loop files and the run ledger, which every backup must hold, were
    still asked about with calls that answer "nothing there" on an error. A backup with no loops
    in it verified, and a default one pruned the good archives."""

    def refused(self, saying: str, broken, error=backup.BackupError):
        """Two default backups, then one made while ``broken`` (a patch) is in force, which must
        fail: nothing new is left, nothing pruned."""
        kept = [backup.create(keep=0) for _ in range(2)]
        folder = kept[0].parent
        before = sorted(folder.iterdir())
        with broken, self.assertRaises(error) as raised:
            backup.create(keep=1)
        self.assertIn(saying, str(raised.exception))
        self.assertEqual(sorted(folder.iterdir()), before, "no new archive, and none pruned")

    def test_a_loop_file_directory_that_cannot_be_listed_fails_the_backup(self):
        cfg, real = config.config_dir(), os.scandir

        def scandir(path="."):
            if not isinstance(path, int) and Path(os.fspath(path)) == cfg:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)
        self.refused(f"cannot read {cfg}: Permission denied",
                     mock.patch.object(os, "scandir", side_effect=scandir))

    @unittest.skipIf(os.geteuid() == 0, "root lists a directory whatever its mode")
    def test_a_loop_file_directory_without_read_permission_fails_the_backup(self):
        cfg = config.config_dir()
        kept = [backup.create(keep=0) for _ in range(2)]
        cfg.chmod(0o300)                            # may be entered and written, not listed
        self.addCleanup(cfg.chmod, 0o700)
        with self.assertRaises(backup.BackupError):
            backup.create(keep=1)
        self.assertTrue(all(path.exists() for path in kept))

    def test_a_loop_file_that_cannot_be_examined_fails_the_backup(self):
        target, real = config.config_dir() / "one.json", Path.lstat

        def lstat(path):
            if path == target:
                raise OSError(errno.EIO, "Input/output error")
            return real(path)
        # Reading the loops comes first. ``is_symlink`` asks ``lstat`` there on Python 3.11 and raises
        # the error as it is; on 3.14 it doesn't, and the backup's own look at the file
        # (``_loop_files``, checked on its own below) refuses.
        self.refused("Input/output error", error=(OSError, backup.BackupError),
                     broken=mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat))
        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat), \
             self.assertRaises(backup.BackupError) as raised:
            backup._loop_files()
        self.assertEqual(str(raised.exception), f"cannot read {target}: Input/output error")

    def test_a_ledger_that_cannot_be_examined_fails_the_backup(self):
        ledger, real = config.host_path("ledger"), Path.stat

        def stat(path, **kwargs):
            if path == ledger:
                raise OSError(errno.EIO, "Input/output error")
            return real(path, **kwargs)
        self.refused(f"cannot read {ledger}: Input/output error",
                     mock.patch.object(Path, "stat", autospec=True, side_effect=stat))

    def test_symlinks_that_worked_still_work(self):
        """A loop-file directory reached through a symlink, and a ledger that is one."""
        cfg, ledger = config.config_dir(), config.host_path("ledger")
        moved = self.root / "cfg-elsewhere"
        cfg.rename(moved)
        cfg.symlink_to(moved, target_is_directory=True)
        real = self.root / "ledger-elsewhere.sqlite"
        ledger.rename(real)
        ledger.symlink_to(real)
        out = self.root / "b.tar.gz"
        backup.create(out)
        manifest = backup.read_manifest(out)
        self.assertEqual(manifest["loops"], ["one"])
        archived = {entry["path"] for entry in manifest["files"]}
        self.assertLessEqual({str(cfg / "one.json"), str(ledger)}, archived)
        self.assertEqual(backup.verify(out)[1], [])

    def test_a_host_with_no_loop_files_and_no_ledger_still_backs_up(self):
        shutil.rmtree(config.config_dir())
        config.host_path("ledger").unlink()
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertEqual(backup.read_manifest(out)["loops"], [])


class HardLinks(tb.Base):
    """#3539."""

    def test_two_names_of_one_file_are_each_stored_whole_and_restore(self):
        first, second = self.state / "queue.json", self.state / "copy.json"
        os.link(first, second)
        text = first.read_text()
        out = self.root / "b.tar.gz"
        backup.create(out)
        manifest = backup.read_manifest(out)
        members = {entry["path"]: entry["member"] for entry in manifest["files"]}
        with tarfile.open(out, "r:gz") as tar:
            for path in (first, second):
                member = tar.getmember(members[str(path)])
                self.assertTrue(member.isreg(), f"{path.name} is a regular member")
                self.assertEqual(tar.extractfile(member).read().decode(), text)
        self.assertEqual(backup.verify(out)[1], [])
        first.unlink()
        second.unlink()
        self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual((first.read_text(), second.read_text()), (text, text))

    def swapped(self, when: str):
        """Two names of one file, the second replaced by a symlink to a file outside the state:
        ``before`` it is opened, or ``after`` (once its header is made). Returns the archive's
        members by name, or the error adding the second raised."""
        first, second = self.state / "queue.json", self.state / "copy.json"
        second.unlink(missing_ok=True)
        os.link(first, second)
        secret = self.root / "secret.txt"
        secret.write_text("SECRET" * 20)

        def swap():
            second.unlink()
            second.symlink_to(secret)
        out = self.root / f"{when}.tar"
        with tarfile.open(out, "w") as tar:
            backup_walk.add(tar, first, "files/0")
            real = tar.gettarinfo

            def header(*args, **kwargs):
                info = real(*args, **kwargs)
                swap()
                return info
            if when == "before":
                swap()
            try:
                with mock.patch.object(tar, "gettarinfo", header if when == "after" else real):
                    backup_walk.add(tar, second, "files/1")
            except OSError as exc:
                return exc
        with tarfile.open(out) as tar:
            return {member.name: (member.type, tar.extractfile(member).read())
                    for member in tar.getmembers()}

    def test_a_name_replaced_by_a_symlink_is_never_followed(self):
        """Review of #3931, F1: the size came from the name and the bytes from whatever the name
        led to, so a symlink put there in between was read through."""
        refused = self.swapped("before")
        self.assertIsInstance(refused, OSError, "a symlink is not opened")
        text = (self.state / "queue.json").read_bytes()
        self.assertEqual(self.swapped("after"), {"files/0": (tarfile.REGTYPE, text),
                                                 "files/1": (tarfile.REGTYPE, text)},
                         "the bytes are the opened file's, whatever the name leads to by then")

    def test_a_listed_file_that_became_a_symlink_fails_the_backup(self):
        target, secret = self.state / "queue.json", self.root / "secret.txt"
        secret.write_text("SECRET")
        real = backup_walk.add

        def add(tar, source, member):
            if Path(source) == target:
                target.unlink()
                target.symlink_to(secret)
            return real(tar, source, member)
        out = self.root / "b.tar.gz"
        with mock.patch.object(backup_walk, "add", add), self.assertRaises(backup.BackupError):
            backup.create(out)
        self.assertFalse(out.exists())

    def test_what_is_not_a_regular_file_is_not_added(self):
        os.mkfifo(self.state / "pipe")
        with tarfile.open(self.root / "x.tar", "w") as tar, self.assertRaises(OSError):
            backup_walk.add(tar, self.state / "pipe", "files/0")


class HostNotice(tb.Base):
    """#3540."""

    def test_the_host_notice_and_its_state_come_back_on_restore(self):
        notice, state = config.host_path("host_notice"), config.host_path("host_notice_state")
        state.mkdir(parents=True, exist_ok=True)
        files = {notice: '{"observer": {"route": "ops", "deliver": "telegram"}}\n',
                 state / "outbox.json": '{"sent": 3}'}
        for path, text in files.items():
            path.write_text(text)
        out = self.root / "b.tar.gz"
        backup.create(out)
        for path in files:
            path.unlink()
        self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        for path, text in files.items():
            self.assertEqual(path.read_text(), text, str(path))

    def test_every_host_file_is_archived_or_named(self):
        archived = set(backup_walk.HOST_FILES) | set(backup_walk.HOST_DIRS)
        self.assertEqual(archived & set(ELSEWHERE), set(), "listed once")
        self.assertEqual(archived | set(ELSEWHERE), set(config.HOST_FILES),
                         "a host file is archived, or named in ELSEWHERE with why not")
        self.assertTrue(all(ELSEWHERE.values()))


if __name__ == "__main__":
    unittest.main()
