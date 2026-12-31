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
        real = os.scandir

        def scandir(path="."):
            if isinstance(path, (str, os.PathLike)) and Path(os.fspath(path)) == at:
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
        gone = FileNotFoundError(errno.ENOENT, "No such file or directory", str(self.inner))
        with self.scandir_failing(self.inner, gone):
            backup.create(self.out)
        archived = {entry["path"] for entry in backup.read_manifest(self.out)["files"]}
        self.assertIn(str(self.state / "queue.json"), archived)
        self.assertNotIn(str(self.inner / "detail.json"), archived)

    def test_a_file_that_cannot_be_examined_fails_and_one_that_is_gone_does_not(self):
        target, real = self.inner / "detail.json", Path.lstat

        def lstat(error):
            def answer(path):
                if path == target:
                    raise error
                return real(path)
            return mock.patch.object(Path, "lstat", autospec=True, side_effect=answer)
        with lstat(PermissionError(errno.EACCES, "Permission denied")), \
             self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertEqual(str(raised.exception), f"cannot read {target}: Permission denied")
        with lstat(FileNotFoundError(errno.ENOENT, "No such file or directory")):
            backup.create(self.out)
        self.assertEqual(backup.verify(self.out)[1], [])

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
        self.assertEqual(backup._regular_files(self.state / "link-dir"), [])
        self.assertEqual(backup._regular_files(self.state / "absent"), [])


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

    def test_the_filter_leaves_any_other_member_as_it_is(self):
        info = tarfile.TarInfo("files/0")
        info.size = 5
        kept = backup_walk.whole(self.state / "queue.json")(info)
        self.assertEqual((kept.type, kept.size, kept.linkname), (tarfile.REGTYPE, 5, ""))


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
